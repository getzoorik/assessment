"""The machines that run every hour of the week at their regular price, which a 1-year commitment makes cheaper.

They are those of the cluster as the steps leave it, the customer's own steps too. Of a type and system, as many run all
day as run in the hours that have the fewest of them. A machine on spot has no such price, one for a scheduled job isn't
there all week, one on a dedicated host is paid for by its host, and one on dedicated hardware has a price of its own.
"""

from collections import Counter
from typing import Iterable, List, Tuple

from zoorik.format import count
from zoorik.kubernetes.collect import LINUX
from zoorik.kubernetes.model import JOBS_POOL, ClusterId, ClusterState, Hold, Machine
from zoorik.kubernetes.placement import OS_LABEL
from zoorik.pricing.machines import AllDay, Capacity, System


def at_regular_price(machine: Machine) -> bool:
    """Tell whether a machine is charged for at its regular price, and isn't there for a job alone."""
    priced = machine.rate is not None and machine.rate.hourly > 0
    return priced and machine.capacity is Capacity.REGULAR and machine.pool != JOBS_POOL


def kinds(machines: Iterable[Machine]) -> List[Tuple[str, System]]:
    """Give the type and system of each machine at its type's regular price, without those that may have another."""
    return [
        (machine.machine_type or "", System.LINUX if machine.labels.get(OS_LABEL) == LINUX else System.WINDOWS)
        for machine in machines
        if at_regular_price(machine) and machine.hold in (None, Hold.RESERVATION)
    ]


def all_day(cluster: ClusterId, state: ClusterState) -> Tuple[AllDay, ...]:
    """Give a cluster's machines that run every hour of the week at their regular price, by type and system."""
    hours = [Counter(kinds(phase.machines)) for phase in state.times()]
    least = {kind: min(each[kind] for each in hours) for kind in hours[0]}
    return tuple(
        AllDay(cluster.cloud, cluster.region, name, least[name, system], system)
        for name, system in sorted(least, key=lambda kind: (kind[0], kind[1].value))
        if least[name, system]
    )


def may_be_on_host(state: ClusterState) -> Tuple[str, ...]:
    """Say how many machines aren't among those that run all day because they may be on a dedicated host."""
    unsure = sum(1 for each in state.machines if at_regular_price(each) and each.hold is Hold.UNKNOWN)
    return (f"{count(unsure, 'machine')} not in the 1-year commitment: may be on a dedicated host",) if unsure else ()
