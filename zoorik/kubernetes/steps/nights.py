"""The customer's own step on what isn't production: it is off at nights and weekends, 108 of the week's 168 hours.

An app is production or not as its namespace's labels and name say, and then as its cluster does. One that isn't goes
off when a schedule can set its copies to 0 and no volume of it is on its machine, where it would be lost. The pods left
are then packed onto as few of the machines as hold them.

A whole cluster goes off when it isn't production and neither is any app or CronJob on it, all its apps were on last
night, and a controller makes each pod again. What is charged for while it doesn't run stays: the own disks of stopped
machines, reserved capacity, dedicated hosts, and the machines that a scheduled job has for hours of its own. The
cluster's own fees aren't counted.

What no pod shows to have run for a day may be off at nights already, so it isn't counted.
"""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Callable, Dict, FrozenSet, Iterator, List, Mapping, Sequence, Tuple

from zoorik.cloud.keys import PLATFORM_NAMESPACES
from zoorik.environment import (
    OFF_ASSUMPTION,
    OFF_ROW,
    OFF_TODO,
    ON_HOURS,
    Labels,
    may_not_be_production,
    non_production,
    tag_texts,
)
from zoorik.kubectl.api import Snapshot
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.kubectl.quantity import CPU
from zoorik.kubernetes.collect import LOCAL_VOLUME, LONE_NODE, VOLUME_UNKNOWN, owners_of, stays, volumes_of, workload_of
from zoorik.kubernetes.facts import Facts, Off
from zoorik.kubernetes.manual import Changed
from zoorik.kubernetes.model import DAEMON_SET, JOBS_POOL, MEMORY, WEEK, ClusterState, Hold, Machine, Phase, Workload
from zoorik.kubernetes.shares import Freed, asked
from zoorik.kubernetes.steps import without
from zoorik.kubernetes.steps.broken_apps import customers
from zoorik.kubernetes.steps.packed import phase
from zoorik.pricing.machines import Capacity
from zoorik.savings import Kind

OFF_HOURS = WEEK - ON_HOURS
# The kinds whose number of copies a schedule sets to 0.
SCALED = ("Deployment", "StatefulSet", "ReplicaSet", "ReplicationController", "Rollout")
# Why a pod's volume would be lost with its machine, or may be.
LOST = (LOCAL_VOLUME, VOLUME_UNKNOWN)
# What has run this long ran last night.
A_DAY = timedelta(days=1)
TOO_NEW = "what has run for less than a day isn't counted: it may be off at nights already"
MAY_BE_HELD = "some machines stay on, since they may be on reserved capacity or a dedicated host"


@dataclass(frozen=True)
class Plan:
    """What goes off on a cluster: all of it, or else some of its apps; and what couldn't be read to tell."""

    whole: bool
    apps: FrozenSet[Workload]
    unread: Tuple[str, ...]


@dataclass(frozen=True)
class Customers:
    """What the customer runs on a cluster."""

    # Each app's pods; a DaemonSet's come and go with the machines.
    apps: Mapping[Workload, Sequence[ApiPod]]
    # The apps with a volume that would be lost with its machine, or may be.
    bound: FrozenSet[Workload]
    # The namespaces of the CronJobs that aren't suspended; all namespaces when the CronJobs weren't read.
    jobs: FrozenSet[str]


def customers_of(snapshot: Snapshot) -> Customers:
    """Give what the customer runs on a cluster."""
    owners, bound_to = owners_of(snapshot), volumes_of(snapshot.storage)
    apps: Dict[Workload, List[ApiPod]] = {}
    for pod in snapshot.pods:
        app = workload_of(pod, owners)
        if customers(pod) and app.kind != DAEMON_SET:
            apps.setdefault(app, []).append(pod)
    jobs = {job.namespace for job in snapshot.schedules.cron_jobs if not job.suspended}
    if snapshot.schedules.reason is not None:
        jobs = {each.name for each in snapshot.namespaces.items}
    return Customers(
        apps=apps,
        bound=frozenset(app for app, pods in apps.items() if any(stays(pod, bound_to(pod)) in LOST for pod in pods)),
        jobs=frozenset(jobs - PLATFORM_NAMESPACES),
    )


def spaces(snapshot: Snapshot, cluster: Labels, test: Callable[[Labels], bool]) -> FrozenSet[str]:
    """Name the namespaces that pass a test by what they say themselves, and then what their cluster says."""
    return frozenset(
        each.name
        for each in snapshot.namespaces.items
        if test(replace(cluster, levels=(tag_texts(each.labels), (each.name,), *cluster.levels)))
    )


def ran(pods: Sequence[ApiPod], read_at: datetime) -> bool:
    """Tell whether one of some pods has run for a day."""
    return any(pod.started is not None and read_at - pod.started >= A_DAY for pod in pods)


def may_stop(snapshot: Snapshot, facts: Facts, found: Customers, off: FrozenSet[str]) -> bool:
    """Tell whether a cluster may go off whole, unless a CronJob on it is production's."""
    return (
        facts.off is not Off.APPS
        and snapshot.namespaces.reason is None
        and facts.unheard is None
        and may_not_be_production(facts.labels)
        and (bool(found.apps) or non_production(facts.labels))
        and not found.bound
        and all(app.namespace in off for app in found.apps)
        and all(pod.controller is not None for pods in found.apps.values() for pod in pods)
    )


def unread(snapshot: Snapshot, facts: Facts, found: Customers, off: FrozenSet[str]) -> Iterator[str]:
    """Say what couldn't be read that may turn more of a cluster off, whose namespaces that aren't production are off.

    Found is what the customer runs on it.
    """
    if snapshot.namespaces.reason is not None:
        yield f"namespaces not readable: their apps are counted as production ({snapshot.namespaces.reason})"
    may_be_off = spaces(snapshot, facts.labels, may_not_be_production)
    if facts.unheard is not None and (not found.apps or any(app.namespace in may_be_off for app in found.apps)):
        yield facts.unheard
    if snapshot.storage.reason is not None and any(app.namespace in off for app in found.bound):
        yield f"apps with a volume stay on: {snapshot.storage.reason}"
    if snapshot.schedules.reason is not None and not found.jobs <= off and may_stop(snapshot, facts, found, off):
        yield f"the cluster stays on for its scheduled jobs: {snapshot.schedules.reason}"


def plan(snapshot: Snapshot, facts: Facts, machines: Sequence[Machine]) -> Plan:
    """Plan what goes off on a cluster with machines."""
    found = customers_of(snapshot)
    off = spaces(snapshot, facts.labels, non_production)
    scaled = {app for app in found.apps if app.namespace in off and app.kind in SCALED and app not in found.bound}
    old = {app.namespace for app in scaled if ran(found.apps[app], snapshot.read_at)}
    apps = frozenset(app for app in scaled if app.namespace in old)
    # The platform's own pods show that a cluster ran on which no app does.
    pods = [pod for each in found.apps.values() for pod in each] or [pod for pod in snapshot.pods if not pod.static]
    stoppable = found.jobs <= off and may_stop(snapshot, facts, found, off)
    whole = stoppable and len(apps) == len(scaled) and ran(pods, snapshot.read_at)
    reasons = [*unread(snapshot, facts, found, off)]
    if (stoppable and not whole) or len(apps) < len(scaled):
        reasons.append(TOO_NEW)
    if (whole or apps) and any(machine.hold is Hold.UNKNOWN for machine in machines):
        reasons.append(MAY_BE_HELD)
    return Plan(whole, apps, tuple(reasons))


def asleep(machine: Machine) -> Machine:
    """Give a machine that is stopped: its own disk stays."""
    rate = machine.rate
    return machine if rate is None else replace(machine, rate=replace(rate, hourly=0.0, fee=0.0, spot=None))


def billed(machine: Machine) -> bool:
    """Tell whether a machine is charged for while its cluster is off, or has its hours from its scheduled job."""
    return machine.charged_anyway or machine.hold is Hold.UNKNOWN or machine.pool == JOBS_POOL


def stopped(state: ClusterState) -> Tuple[Machine, ...]:
    """Give the machines of a cluster that is stopped."""
    return tuple(machine if billed(machine) else asleep(machine) for machine in state.machines)


def emptied(state: ClusterState) -> Tuple[Machine, ...]:
    """Give the machines of a cluster whose pools have none: one in no pool is stopped, but for one on spot."""
    alone = {pool.id for pool in state.pools if pool.kind == LONE_NODE}
    left = (machine for machine in state.machines if billed(machine) or machine.pool in alone)
    return tuple(each if billed(each) or each.capacity is Capacity.SPOT else asleep(each) for each in left)


class Nights:
    """Turns off at nights and weekends a cluster that isn't production, or the apps on it that aren't."""

    name = "Nights and weekends"
    row = OFF_ROW
    assumption = OFF_ASSUMPTION
    todo = OFF_TODO

    def __init__(self, cluster: str, off: Off, plan: Plan) -> None:
        """Turn off what plan says of the cluster of a name, in the way off says."""
        self._cluster = Workload("Cluster", "", cluster)
        self._off = off if plan.whole else Off.APPS
        self._apps = plan.apps
        self.unread = plan.unread

    def apply(self, state: ClusterState) -> ClusterState:
        """Give the state with the hours in which what isn't production is off; as it was when nothing goes off."""
        if self._off is Off.STOPPED:
            return replace(state, phases=(Phase(OFF_HOURS, stopped(state), ()),))
        if self._off is Off.EMPTIED:
            return replace(state, phases=(Phase(OFF_HOURS, emptied(state), ()),))
        keys = {pod.key for pod in state.pods if pod.workload in self._apps}
        if not keys:
            return state
        left = phase(without(state, keys), OFF_HOURS)
        names = {machine.name for machine in left.machines}
        # A machine that may be charged for all the same stays, and takes no pods.
        kept = (machine for machine in state.machines if billed(machine) and machine.name not in names)
        machines = (*left.machines, *(replace(machine, open=False) for machine in kept))
        return replace(state, phases=(replace(left, machines=machines),))

    def changed(self, before: ClusterState, left: ClusterState) -> Mapping[Workload, Changed]:
        """Give the cluster that goes off, or the namespaces whose apps do, and what each frees."""
        text = f"{self._off.value} {OFF_HOURS} of {WEEK} hours"
        if self._off is not Off.APPS:
            rooms = [machine.allocatable for machine in before.machines]
            freed = Freed(sum(each.get(CPU, 0) for each in rooms), sum(each.get(MEMORY, 0) for each in rooms))
            return {self._cluster: Changed(Kind.CLUSTER, text, freed)}
        kept = {machine.name for machine in left.times()[-1].machines}
        gone = {machine.name for machine in before.machines if machine.open or machine.name not in kept}
        found: Dict[str, Freed] = {}
        for app, freed in asked(pod for pod in before.pods if pod.workload in self._apps and pod.node in gone).items():
            each = found.get(app.namespace, Freed(0, 0))
            found[app.namespace] = Freed(each.cpu + freed.cpu, each.memory + freed.memory)
        return {Workload("Namespace", name, name): Changed(Kind.NAMESPACE, text, found[name]) for name in found}
