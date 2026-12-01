"""What a VM and its disks did in the metric window: the values both clouds' metrics give, and how they are read."""

from dataclasses import dataclass
from datetime import timedelta
from typing import Dict, List, Mapping, Optional, Protocol, Sequence, Tuple

from zoorik.cloud.cli import Window
from zoorik.cloud.keys import AWS, AZURE
from zoorik.errors import AssessmentError
from zoorik.system.clock import Clock

METRIC_DAYS = 14
# What the busiest minute is multiplied by, so that what replaces a disk has room to spare.
DEMAND_FACTOR = 1.3
# MB/s: 10^6 bytes per second on Azure; on AWS MiB/s, the unit gp3 throughput is set in.
MEGABYTE = {AZURE: 1e6, AWS: float(2**20)}
# The OS disk's place among a VM's disks, whose data disks are at LUN 0 and up.
OS_DISK = -1


@dataclass(frozen=True)
class Load:
    """Disk activity: IOPS and throughput, in all and of writes alone; throughput's unit is said where it is used."""

    iops: float
    throughput: float
    write_iops: float
    write_throughput: float

    def plus(self, other: "Load") -> "Load":
        """Add another load to this one, figure by figure."""
        return Load(
            self.iops + other.iops,
            self.throughput + other.throughput,
            self.write_iops + other.write_iops,
            self.write_throughput + other.write_throughput,
        )


# An hour before its first metric is added.
QUIET = Load(0.0, 0.0, 0.0, 0.0)
# The busiest minute of each hour of the metric window, by the hour's time stamp, with throughput in bytes per second.
Hourly = Mapping[str, Load]


@dataclass(frozen=True)
class Average:
    """A disk's average a second over the hours it has data for: its operations, and its bytes."""

    operations: float
    bytes: float


@dataclass(frozen=True)
class MachineUse:
    """What a VM did in the metric window, its disks apart; a figure is None where the metrics give none."""

    # The hours it ran, or a little less where it was started and stopped.
    hours: float
    # Its busiest minute, in % of all its vCPUs (on AWS without detailed monitoring, its busiest 5 minutes).
    cpu: Optional[float]
    # The bytes of memory it had left in its tightest minute.
    memory_left: Optional[float]
    # Why its memory isn't known where it could be; empty otherwise.
    memory_note: str
    # The bytes it sent a second in its busiest minute (on AWS, the larger of what it sent and what it got).
    sent: Optional[float]
    # The operations a second of its temporary disk in its busiest minute.
    local_operations: Optional[float]
    # Each disk's busiest minutes, the data disks by LUN; AWS has them by volume, so here there are none.
    os_disk: Hourly
    data: Mapping[int, Hourly]
    # Each disk's averages by LUN, the OS disk's at OS_DISK.
    average: Mapping[int, Average]


@dataclass(frozen=True)
class MetricKey:
    """The VM whose metrics are read, and its subscription or account and its region."""

    id: str
    account: str
    region: str


class UseMetrics(Protocol):
    """A cloud's metrics of VMs and their disks, read in batches and each batch once."""

    def machine(self, vm: MetricKey, window: Window) -> MachineUse:
        """Give what a VM did in window."""

    def disk(self, disk: str, vm: MetricKey, lun: int, window: Window) -> Hourly:
        """Give the busiest minute of each hour of window of the disk at lun of a VM, reads and writes added."""


def metric_window(clock: Clock) -> Window:
    """Give the last 14 whole days, ending at the start of this hour."""
    end = clock.now().replace(minute=0, second=0, microsecond=0)
    return Window(end - timedelta(days=METRIC_DAYS), end)


def memory_unread(error: AssessmentError) -> str:
    """Say why a VM's memory isn't known."""
    return f"memory use not readable: {error}"


def peak_of(hourlies: Sequence[Hourly], megabyte: float) -> Load:
    """Give the peak of disks together: their load added per hour, then each figure's busiest hour (MB/s)."""
    hours: Dict[str, Load] = {}
    for hourly in hourlies:
        for stamp, load in hourly.items():
            hours[stamp] = hours[stamp].plus(load) if stamp in hours else load
    return Load(
        max(hour.iops for hour in hours.values()),
        max(hour.throughput for hour in hours.values()) / megabyte,
        max(hour.write_iops for hour in hours.values()),
        max(hour.write_throughput for hour in hours.values()) / megabyte,
    )


def add_hour(hours: Dict[str, Load], stamp: str, ops: bool, write: bool, value: float) -> None:
    """Add one metric's figure to its hour: to the IOPS or the throughput, and for writes to its write figure too."""
    hour = hours.get(stamp, QUIET)
    written = value if write else 0.0
    if ops:
        hours[stamp] = Load(hour.iops + value, hour.throughput, hour.write_iops + written, hour.write_throughput)
    else:
        hours[stamp] = Load(hour.iops, hour.throughput + value, hour.write_iops, hour.write_throughput + written)


def parts(items: Sequence[str], size: int) -> List[Tuple[str, ...]]:
    """Cut items into parts of at most size, in their order."""
    return [tuple(items[start : start + size]) for start in range(0, len(items), size)]
