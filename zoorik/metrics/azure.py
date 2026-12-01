"""Azure's metrics of VMs and their disks, from Azure Monitor, VMS_A_CALL VMs at a time.

A disk's busiest minute is its VM's metric at the disk's LUN, since the disk's own metrics are averages of whole hours.
It counts the reads that the host's cache answers too, so it is never below what the disk does.
"""

import math
from dataclasses import dataclass, replace
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple, TypeVar, Union

from zoorik.cloud.azure import (
    AzureCli,
    AzureScope,
    MetricBatch,
    MetricPoint,
    MetricSeries,
    ResourceMetrics,
    in_uniform_set,
)
from zoorik.cloud.cli import Window
from zoorik.errors import AssessmentError, CommandFailed, NotMeasured
from zoorik.format import SECONDS_PER_MINUTE
from zoorik.metrics.model import (
    METRIC_DAYS,
    OS_DISK,
    Average,
    Hourly,
    Load,
    MachineUse,
    MetricKey,
    add_hour,
    memory_unread,
    parts,
)
from zoorik.system.memo import Memo

# An answer of 14 days is about 450 KB a VM, and minute by minute the memory alone is more than 1 MB a VM.
VMS_A_CALL = 20
VMS_A_MINUTES_CALL = 10
HOUR = "PT1H"
MINUTE = "PT1M"
MINUTES_PER_HOUR = 60
# Azure Monitor takes two samples of a VM's CPU a minute, so an hour with fewer is one the VM ran in part.
CPU_SAMPLES = 120
VIRTUAL_MACHINES = "Microsoft.Compute/virtualMachines"
SET_VIRTUAL_MACHINES = "Microsoft.Compute/virtualMachineScaleSets/virtualMachines"
CPU = "Percentage CPU"
MEMORY = "Available Memory Bytes"
SENT = "Network Out Total"
OS_DISK_METRICS = (
    "OS Disk Read Operations/Sec",
    "OS Disk Write Operations/Sec",
    "OS Disk Read Bytes/sec",
    "OS Disk Write Bytes/sec",
)
LOCAL_METRICS = ("Temp Disk Read Operations/Sec", "Temp Disk Write Operations/Sec")
MACHINE_METRICS = (CPU, MEMORY, SENT, *OS_DISK_METRICS, *LOCAL_METRICS)
DATA_METRICS = (
    "Data Disk Read Operations/Sec",
    "Data Disk Write Operations/Sec",
    "Data Disk Read Bytes/sec",
    "Data Disk Write Bytes/sec",
)
MACHINE_FIGURES = ("Maximum", "Minimum", "Average", "Count")
DATA_FIGURES = ("Maximum", "Average")
LUN = "LUN"
DETACHED = f"its disk was detached in the last {METRIC_DAYS} days, so its activity is not known"
NO_METRICS = "Azure Monitor gave no metrics"

Use = TypeVar("Use")


@dataclass(frozen=True)
class Batch:
    """The VMs one call reads: of one subscription, region and resource type, by their ids in lowercase."""

    subscription: str
    region: str
    namespace: str
    vms: Tuple[str, ...]


@dataclass(frozen=True)
class DiskUse:
    """What a VM's data disks did in the metric window, by LUN."""

    hourly: Mapping[int, Hourly]
    average: Mapping[int, Average]


# What one call gave each of its VMs, or why it gave that VM nothing.
Answers = Dict[str, Union[Use, AssessmentError]]
Reads = Memo[Tuple[Batch, Window], Answers[Use]]
Series = Sequence[MetricSeries]


class AzureUse:
    """Azure's metrics of VMs and their disks."""

    def __init__(self, cli: AzureCli, scope: AzureScope) -> None:
        """Read the metrics of the VMs of scope's subscriptions through cli."""
        self._cli = cli
        self._scope = tuple(sub.id for sub in scope.subscriptions)
        self._batches: Memo[str, Dict[str, Batch]] = Memo(self._cut)
        self._machines: Reads[MachineUse] = Memo(self._read_machines)
        self._disks: Reads[DiskUse] = Memo(self._read_disks)

    def machine(self, vm: MetricKey, window: Window) -> MachineUse:
        """Give what a VM and its disks did in window, without its data disks where that can't be read."""
        use = self._one(self._machines, vm, window)
        try:
            disks = self._one(self._disks, vm, window)
        except AssessmentError:
            return use
        return replace(use, average={**use.average, **disks.average})

    def disk(self, disk: str, vm: MetricKey, lun: int, window: Window) -> Hourly:
        """Give the busiest minute of each hour of window of the disk at lun of a VM, reads and writes added.

        A disk that a VM let go within the window has hours the LUN it is at now doesn't know.
        """
        if disk.lower() in self._cli.changes(self._readable()).detached:
            raise NotMeasured(DETACHED)
        if lun == OS_DISK:
            return self._one(self._machines, vm, window).os_disk
        return self._one(self._disks, vm, window).hourly.get(lun, {})

    def _readable(self) -> Tuple[str, ...]:
        """Name the subscriptions that Resource Graph can read."""
        return self._cli.readable_subscriptions(self._scope)

    def _one(self, reads: Reads[Use], vm: MetricKey, window: Window) -> Use:
        """Give what reads gave a VM, with the VMs read in the same call."""
        name = vm.id.lower()
        namespace = SET_VIRTUAL_MACHINES if in_uniform_set(name) else VIRTUAL_MACHINES
        found = reads.get((self._batches.get(namespace)[name], window))[name]
        if isinstance(found, AssessmentError):
            raise found
        return found

    def _cut(self, namespace: str) -> Dict[str, Batch]:
        """Give each VM of a type the batch it is read in: those of its subscription and region, VMS_A_CALL at a time.

        The VMs of Uniform scale sets are a type of their own.
        """
        listing = self._cli.virtual_machines if namespace == VIRTUAL_MACHINES else self._cli.set_virtual_machines
        places: Dict[Tuple[str, str, str], List[str]] = {}
        for vm in listing(self._readable()).read:
            places.setdefault((vm.subscription, vm.location, namespace), []).append(vm.id.lower())
        batches: Dict[str, Batch] = {}
        for place, vms in places.items():
            for part in parts(sorted(vms), VMS_A_CALL):
                batches.update(dict.fromkeys(part, Batch(*place, part)))
        return batches

    def _read_machines(self, key: Tuple[Batch, Window]) -> Answers[MachineUse]:
        """Read what the VMs of a batch did, their data disks apart.

        A VM reports no memory left in the minute it starts, so one with such an hour has its memory read by minutes.
        """
        batch, window = key
        answers = self._answers(batch.vms, hours_of(batch, MACHINE_METRICS, MACHINE_FIGURES), window)
        again = [vm for vm, series in answers.items() if not isinstance(series, AssessmentError) and started(series)]
        minutes: Answers[Series] = {}
        for part in parts(again, VMS_A_MINUTES_CALL):
            minutes.update(self._minutes(batch, part, window))
        return each(answers, lambda vm, series: machine_use(series, minutes.get(vm, series)))

    def _minutes(self, batch: Batch, vms: Tuple[str, ...], window: Window) -> Answers[Series]:
        """Read the memory some of a batch's VMs had left in each minute, or why it can't be read."""
        try:
            return self._answers(vms, memory_minutes(batch, vms), window)
        except AssessmentError as error:
            return {vm: error for vm in vms}

    def _read_disks(self, key: Tuple[Batch, Window]) -> Answers[DiskUse]:
        """Read what the data disks of a batch's VMs did."""
        batch, window = key
        answers = self._answers(batch.vms, hours_of(batch, DATA_METRICS, DATA_FIGURES, LUN), window)
        return each(answers, lambda _, series: disk_use(series))

    def _answers(self, vms: Sequence[str], ask: MetricBatch, window: Window) -> Answers[Series]:
        """Read ask, and give each VM's series, or why it has none."""
        found = self._cli.metric_batch(ask, window)
        return {vm: series_of(found.get(vm)) for vm in vms}


def hours_of(batch: Batch, metrics: Tuple[str, ...], figures: Tuple[str, ...], dimension: str = "") -> MetricBatch:
    """Ask figures of each hour of a batch's metrics, the values of the dimension apart."""
    place = (batch.subscription, batch.region, batch.namespace)
    return MetricBatch(*place, batch.vms, metrics, figures, HOUR, dimension)


def memory_minutes(batch: Batch, vms: Tuple[str, ...]) -> MetricBatch:
    """Ask the memory left in each minute, of some of a batch's VMs."""
    return MetricBatch(batch.subscription, batch.region, batch.namespace, vms, (MEMORY,), ("Minimum",), MINUTE, "")


def series_of(answer: Optional[ResourceMetrics]) -> Union[Series, AssessmentError]:
    """Give a VM's series, or why it has none: Azure Monitor left it out, or failed on one of its metrics."""
    if answer is None:
        return CommandFailed(NO_METRICS)
    return CommandFailed(f"{NO_METRICS} ({answer.error})") if answer.error else answer.series


def each(answers: Answers[Series], work: Callable[[str, Series], Use]) -> Answers[Use]:
    """Give what work makes of each VM's series, and keep why the others have none."""
    return {vm: series if isinstance(series, AssessmentError) else work(vm, series) for vm, series in answers.items()}


def points_of(series: Series, metric: str) -> List[MetricPoint]:
    """Give the points of one metric."""
    return [point for found in series if found.metric == metric for point in found.points]


def started(series: Series) -> bool:
    """Tell whether an hour holds a minute with no memory left, which is the minute a VM starts in."""
    return any(point.minimum == 0 for point in points_of(series, MEMORY))


def machine_use(series: Series, memory: Union[Series, AssessmentError]) -> MachineUse:
    """Work out what a VM did from its hours, and the memory it had left from the hours or minutes of memory."""
    cpu = points_of(series, CPU)
    note, known = (memory_unread(memory), ()) if isinstance(memory, AssessmentError) else ("", memory)
    left = [point.minimum for point in points_of(known, MEMORY) if point.minimum]
    os_disk = [found for found in series if found.metric in OS_DISK_METRICS]
    local = loads([found for found in series if found.metric in LOCAL_METRICS], busiest).get("", {})
    averages = loads(os_disk, average).get("", {})
    return MachineUse(
        hours=sum(min(1.0, (point.count or 0.0) / CPU_SAMPLES) for point in cpu),
        cpu=max((point.maximum for point in cpu if point.maximum is not None), default=None),
        memory_left=min(left, default=None),
        memory_note=note,
        sent=sent(points_of(series, SENT), cpu),
        local_operations=max((hour.iops for hour in local.values()), default=None),
        os_disk=loads(os_disk, busiest).get("", {}),
        average={OS_DISK: mean(averages)} if averages else {},
    )


def sent(points: Sequence[MetricPoint], cpu: Sequence[MetricPoint]) -> Optional[float]:
    """Give the bytes a VM sent a second in its busiest minute.

    A point's maximum is its largest sample: a minute sent at most that, times the samples a minute holds. The CPU's
    samples tell how many minutes the fullest hour holds.
    """
    largest = max((point.maximum for point in points if point.maximum is not None), default=None)
    samples = max((point.count for point in points if point.count is not None), default=None)
    hour = min(1.0, max((point.count for point in cpu if point.count is not None), default=0.0) / CPU_SAMPLES)
    if largest is None or samples is None or hour == 0:
        return None
    return largest * math.ceil(samples / (hour * MINUTES_PER_HOUR)) / SECONDS_PER_MINUTE


def disk_use(series: Series) -> DiskUse:
    """Work out what a VM's data disks did from its hours by LUN."""
    hourly, averages = loads(series, busiest), loads(series, average)
    return DiskUse(
        {int(lun): hours for lun, hours in hourly.items() if lun.isdecimal()},
        {int(lun): mean(hours) for lun, hours in averages.items() if lun.isdecimal()},
    )


def busiest(point: MetricPoint) -> Optional[float]:
    """Give a point's busiest minute."""
    return point.maximum


def average(point: MetricPoint) -> Optional[float]:
    """Give a point's average."""
    return point.average


def loads(series: Series, figure: Callable[[MetricPoint], Optional[float]]) -> Dict[str, Dict[str, Load]]:
    """Add a figure of disk metrics hour by hour, for each value of their dimension; an hour with no data has none."""
    found: Dict[str, Dict[str, Load]] = {}
    for one in series:
        for point in one.points:
            value = figure(point)
            if value is not None:
                hours = found.setdefault(one.value, {})
                add_hour(hours, point.stamp, "Operations" in one.metric, "Write" in one.metric, value)
    return found


def mean(hours: Mapping[str, Load]) -> Average:
    """Give the average a second over the hours."""
    operations = sum(hour.iops for hour in hours.values()) / len(hours)
    return Average(operations, sum(hour.throughput for hour in hours.values()) / len(hours))
