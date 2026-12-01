"""What a machine costs besides its price: its own disk and its fees, which go when the machine goes.

And which system its price holds: a Windows machine pays for Windows too, or only what a Linux one does. Each cloud
reads it its own way. A removal counts what is known to go, and a new machine the most it can cost, so both can only
understate. What exists and has no price here is uncounted, and no step leaves a cluster with more of it.
"""

from dataclasses import dataclass
from typing import Dict, Mapping, Optional, Protocol, Sequence, Tuple, Union

from zoorik.errors import AssessmentError
from zoorik.format import count
from zoorik.kubectl.quantity import CPU
from zoorik.kubernetes.catalogue import MachineType
from zoorik.kubernetes.collect import WINDOWS
from zoorik.kubernetes.kubelet import MILLICORES
from zoorik.kubernetes.model import ClusterId, ClusterRead, ClusterState, Hold, Machine
from zoorik.kubernetes.placement import OS_LABEL
from zoorik.pricing.machines import System

# What a machine has uncounted when the run doesn't know its disk.
UNKNOWN_DISK = (1, 0)
# Why a Windows machine has no price when what is charged for it isn't Windows alone.
NO_LICENCE = "its licence isn't priced"


@dataclass(frozen=True)
class Extra:
    """What one machine costs besides its price: its own disk a month, its fees an hour, and what has no price here."""

    disk: float = 0.0
    fee: float = 0.0
    uncounted: Tuple[int, int] = (0, 0)
    # What its own disk costs a month on gp3; None when that isn't less.
    cheaper_disk: Optional[float] = None


class Extras(Protocol):
    """What the machines of one cluster cost besides their price."""

    @property
    def notes(self) -> Tuple[str, ...]:
        """Name what couldn't be read, each once."""

    def machine(self, machine: Machine) -> Extra:
        """Give what goes when a machine goes, as far as the run knows it."""

    def new(self, pool: str, kind: MachineType) -> Optional[Extra]:
        """Give what a new machine of a type would cost in a pool at most; None when the run can't tell."""

    def system(self, machine: Machine) -> Union[System, str]:
        """Give the system that a machine's list price holds, or why that isn't known."""

    def hold(self, machine: Machine) -> Optional[Hold]:
        """Give what keeps a machine charged for while it doesn't run; None when nothing does."""


class ExtraReader(Protocol):
    """Reads what a cloud's machines cost besides their price."""

    def read(
        self, cluster: ClusterId, source: ClusterRead, state: ClusterState, types: Mapping[str, MachineType]
    ) -> Extras:
        """Read it for one cluster, whose region has types; what can't be read is in its notes, and raises nothing."""


def not_readable(error: AssessmentError) -> str:
    """Name disks that a failed read leaves unknown."""
    return f"machine disks not readable: {error}"


def not_known(machines: int) -> str:
    """Name the machines whose disks no answer describes."""
    return f"machine disks not known for {count(machines, 'machine')}"


def not_priced(error: AssessmentError) -> str:
    """Name disks that have no list price."""
    return f"machine disks not priced: {error}"


def runs_windows(machine: Machine) -> bool:
    """Tell whether a machine runs Windows."""
    return machine.labels.get(OS_LABEL) == WINDOWS


def vcpus_of(source: ClusterRead) -> Dict[str, int]:
    """Give how many vCPUs each of a cluster's nodes has."""
    return {node.name: node.capacity.get(CPU, 0) // MILLICORES for node in source.snapshot.nodes}


def together(disk: Extra, fee: Extra) -> Extra:
    """Give what a machine costs with a disk and a fee."""
    (disks, _), (_, vcpus) = disk.uncounted, fee.uncounted
    return Extra(disk.disk, fee.fee, (disks, vcpus), disk.cheaper_disk)


def dearest(each: Sequence[Optional[Extra]]) -> Optional[Extra]:
    """Give the most a new machine costs in any of a part's pools; None when one of them doesn't tell.

    It has uncounted what it has in each of them: it can be a machine of the pool that has the least. On gp3 its disk
    costs what the dearest of them all does then, which may be one that stays as it is.
    """
    known = [extra for extra in each if extra is not None]
    if not known or len(known) < len(each):
        return None
    disks, vcpus = zip(*(extra.uncounted for extra in known))
    disk, fee = max(extra.disk for extra in known), max(extra.fee for extra in known)
    on_gp3 = max(extra.disk if extra.cheaper_disk is None else extra.cheaper_disk for extra in known)
    return Extra(disk, fee, (min(disks), min(vcpus)), on_gp3 if on_gp3 < disk else None)
