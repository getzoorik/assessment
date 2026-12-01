"""What a cluster pays for that nobody uses: machines of its own pools that never joined it, and a cluster with no apps.

A machine that never joined has run for an hour or more and has no node. It costs its own list price; its disk and any
fee on it aren't counted. A cluster with no apps costs what its machines would cost a month, and its own fees, less what
is charged without them: reserved capacity, and dedicated hosts. It runs only the platform's own pods, DaemonSets' pods
and static ones, and keeps nothing an app would leave: no ReplicaSet or Job of a controller's, no autoscaler, no CronJob
and no volume claim.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Protocol, Sequence, Tuple, Union

from zoorik.cloud.cli import by_then
from zoorik.cloud.keys import PLATFORM_NAMESPACES
from zoorik.errors import AssessmentError, PriceNotFound
from zoorik.format import count
from zoorik.kubectl.api import Snapshot
from zoorik.kubectl.objects import Node, Pod
from zoorik.kubernetes.collect import NOT_MACHINES
from zoorik.kubernetes.facts import Facts
from zoorik.kubernetes.fees import cluster_item
from zoorik.kubernetes.model import DAEMON_SET, ClusterId
from zoorik.pricing.machines import HOURS_PER_MONTH, Capacity, MachinePrices, System
from zoorik.savings import Item, Kind, Place, Saving, counted

UNUSED = "Machines that never joined, clusters with no apps"
NO_PLANS = "nobody plans to use these clusters"
DELETE = "Delete them."
# What the reasons open with, by what they are about.
MACHINES = "machines with no node"
CLUSTERS = "clusters with no apps"
CHANGING = "a change is running on the cluster"
NO_PROVIDER_ID = "a node doesn't say which machine it is"
# A machine may take this long to join its cluster.
JOINING = timedelta(hours=1)


@dataclass(frozen=True)
class PoolMachine:
    """A running machine of one of a cluster's own pools."""

    # What its node's provider id ends with, in lowercase.
    id: str
    pool: str
    machine_type: str
    # None when it can't be counted, with the reason in note.
    capacity: Optional[Capacity]
    note: str


class PoolMachines(Protocol):
    """The machines of one cluster's own pools, as its cloud lists them."""

    def unjoined(self, nodes: Sequence[Node]) -> Union[List[PoolMachine], str]:
        """Read those that have run for an hour or more and have none of nodes, or say why they can't be read.

        The nodes were read first, so a machine that is deleted meanwhile isn't taken for one that never joined.
        """


@dataclass(frozen=True)
class Unused:
    """What one cluster pays for that nobody uses, and why the rest of it isn't known."""

    items: Tuple[Item, ...]
    unread: Tuple[str, ...]


def had_time(started: str, now: datetime) -> bool:
    """Tell whether a machine has had the time to join its cluster, by when it started."""
    return bool(started) and by_then(started, now - JOINING)


def without_node(machines: Sequence[PoolMachine], nodes: Sequence[Node]) -> List[PoolMachine]:
    """Give the machines none of the nodes is on; a node's provider id may be written in any case."""
    ids = [(node.provider_id or "").lower() for node in nodes]
    return [machine for machine in machines if not any(each.endswith(machine.id) for each in ids)]


def says_no_machine(node: Node) -> bool:
    """Tell whether a node may be on a machine and doesn't say which."""
    elsewhere = any(node.labels.get(key) == value for key, value in NOT_MACHINES)
    return not node.provider_id and not elsewhere


def hourly(machine: PoolMachine, region: str, prices: MachinePrices) -> Union[float, str]:
    """Give a machine's list price, or why it can't be counted."""
    if machine.capacity is None:
        return machine.note
    try:
        return prices.hourly(region, machine.machine_type, machine.capacity, System.LINUX)
    except PriceNotFound as error:
        return str(error)
    except AssessmentError as error:
        return f"machine prices not readable for {region}: {error}"


def machines_with_no_node(
    cluster: ClusterId, nodes: Sequence[Node], facts: Facts, machines: PoolMachines, prices: MachinePrices
) -> Unused:
    """Count a cluster's machines that never joined it, by pool.

    While a change runs on the cluster, or with a node that doesn't say which machine it is, they can't be told from
    machines that are joining or that have joined.
    """
    if not facts.settled:
        return Unused((), (f"{MACHINES}: {CHANGING}",))
    if any(says_no_machine(node) for node in nodes):
        return Unused((), (f"{MACHINES}: {NO_PROVIDER_ID}",))
    found = machines.unjoined(nodes)
    if isinstance(found, str):
        return Unused((), (f"{MACHINES}: {found}",))
    pools: Dict[str, List[float]] = {}
    unread: List[str] = []
    for machine in found:
        price = hourly(machine, cluster.region, prices)
        if isinstance(price, str):
            unread.append(f"{MACHINES}: {price}")
        else:
            pools.setdefault(machine.pool, []).append(price * HOURS_PER_MONTH)
    place = Place(cluster.cloud, cluster.account, cluster.region, cluster.name)
    items = [
        Item(Kind.POOL, pool, place, f"{count(len(dollars), 'machine')} with no node", sum(dollars))
        for pool, dollars in pools.items()
    ]
    return Unused(tuple(items), tuple(unread))


def machine_overhead(pod: Pod) -> bool:
    """Tell whether a pod is there because its machine is: a DaemonSet's pod or a static pod."""
    return pod.static or (pod.controller is not None and pod.controller.kind == DAEMON_SET)


def no_apps(snapshot: Snapshot) -> Union[bool, str]:
    """Tell whether a cluster has no apps, or why that can't be known."""
    namespaces = (
        *(pod.namespace for pod in snapshot.pods if not machine_overhead(pod)),
        *(owned.namespace for owned in snapshot.owners),
        *(claim.namespace for claim in snapshot.storage.claims),
        *(autoscaler.namespace for autoscaler in snapshot.scaling.autoscalers),
        *(job.namespace for job in snapshot.schedules.cron_jobs),
    )
    if any(namespace not in PLATFORM_NAMESPACES for namespace in namespaces):
        return False
    return snapshot.storage.reason or snapshot.scaling.reason or snapshot.schedules.reason or True


def cluster_with_no_apps(cluster: ClusterId, snapshot: Snapshot, facts: Facts, month: float) -> Unused:
    """Count a whole cluster that has no apps: what its machines would cost a month, and what it pays for itself.

    Month is what of its machines' cost ends with them.
    """
    empty = no_apps(snapshot)
    if isinstance(empty, str):
        return Unused((), (f"{CLUSTERS}: {empty}",))
    if not empty:
        return Unused((), ())
    fees = 0.0 if isinstance(facts.hourly, str) else facts.hourly * HOURS_PER_MONTH
    unread = tuple(f"{CLUSTERS}: {fee}" for fee in (facts.hourly, facts.support) if isinstance(fee, str))
    return Unused((cluster_item(cluster, "no apps", month + fees),), unread)


def unused(found: Sequence[Unused]) -> Saving:
    """Give the saving of every cluster's machines that never joined, and of every cluster with no apps."""
    items = (item for each in found for item in each.items)
    unread = dict.fromkeys(reason for each in found for reason in each.unread)
    return Saving(UNUSED, NO_PLANS, DELETE, counted(items), tuple(unread))
