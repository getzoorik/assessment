"""AWS's metrics of EC2 instances and their EBS volumes, from CloudWatch, THINGS_A_CALL of them at a time.

CloudWatch keeps the figures of each minute, so an hour's Maximum is its busiest one. For a volume it is that only on a
Nitro instance: AWS gives no busiest minute of the others, so they aren't measured.
"""

from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, TypeVar, Union

from zoorik.cloud.aws import AwsCli, CloudWatchSeries, Maxima
from zoorik.cloud.cli import Window, utc_text, utc_time
from zoorik.errors import AssessmentError, NotMeasured
from zoorik.format import SECONDS_PER_MINUTE
from zoorik.metrics.model import Hourly, Load, MachineUse, MetricKey, add_hour, memory_unread, parts
from zoorik.system.memo import Memo

# Four metrics of each are the 100 series of one call.
THINGS_A_CALL = 25
VOLUME_METRICS = "AWS/EBS"
INSTANCE_METRICS = "AWS/EC2"
CPU = "CPUUtilization"
NETWORK = ("NetworkIn", "NetworkOut")
# The series of an instance before its agent's.
OWN_METRICS = 1 + len(NETWORK)
# The CloudWatch agent inside an instance reports its memory, in % used.
AGENT_METRICS = "CWAgent"
MEMORY_USED = "mem_used_percent"
INSTANCE_ID = "InstanceId"
HOUR = 3600
# The shortest time that CloudWatch has figures of for an instance without detailed monitoring.
SHORT = 300
VOLUME_ID = "VolumeId"
# Each metric of a volume says whether it counts operations (else bytes) and whether it counts writes.
EBS_METRICS = (
    ("VolumeReadOps", True, False),
    ("VolumeWriteOps", True, True),
    ("VolumeReadBytes", False, False),
    ("VolumeWriteBytes", False, True),
)
MIB = 2**20
NOT_NITRO = "AWS gives a volume's busiest minute only on a Nitro instance type"

Use = TypeVar("Use")
# The instances or volumes that one call reads: their region, and their ids in order.
Batch = Tuple[str, Tuple[str, ...]]
# What one call gave each of them, or why it gave that one nothing.
Answers = Dict[str, Union[Use, AssessmentError]]
Reads = Memo[Tuple[Batch, Window], Answers[Use]]


class AwsUse:
    """AWS's metrics of EC2 instances and their EBS volumes."""

    def __init__(self, cli: AwsCli) -> None:
        """Read the metrics through cli."""
        self._cli = cli
        self._instance_batches: Memo[str, Dict[str, Batch]] = Memo(self._cut_instances)
        self._volume_batches: Memo[str, Dict[str, Batch]] = Memo(self._cut_volumes)
        self._agents: Memo[str, Dict[str, List[CloudWatchSeries]]] = Memo(self._read_agents)
        self._machines: Reads[MachineUse] = Memo(self._read_machines)
        self._volumes: Reads[Hourly] = Memo(self._read_volumes)

    def machine(self, vm: MetricKey, window: Window) -> MachineUse:
        """Give what an instance did in window."""
        return one(self._machines, self._instance_batches.get(vm.region)[vm.id], vm.id, window)

    def disk(self, disk: str, vm: MetricKey, lun: int, window: Window) -> Hourly:
        """Give the busiest minute of each hour of window of a volume, wherever it was attached, reads and writes added.

        A volume that isn't on a Nitro instance isn't measured.
        """
        batch = self._volume_batches.get(vm.region).get(disk)
        if batch is None:
            raise NotMeasured(NOT_NITRO)
        return one(self._volumes, batch, disk, window)

    def _cut_instances(self, region: str) -> Dict[str, Batch]:
        """Give each instance of a region the batch it is read in."""
        return batches(region, [instance.id for instance in self._cli.instances(region).read])

    def _cut_volumes(self, region: str) -> Dict[str, Batch]:
        """Give each volume on a Nitro instance of a region the batch it is read in."""
        nitro = {name for name, kind in self._cli.instance_types(region).items() if kind.nitro}
        instances = [each for each in self._cli.instances(region).read if each.instance_type in nitro]
        return batches(region, [attached.volume for instance in instances for attached in instance.volumes])

    def _read_agents(self, region: str) -> Dict[str, List[CloudWatchSeries]]:
        """Read the memory series that the agents of a region's instances report, by instance."""
        found: Dict[str, List[CloudWatchSeries]] = {}
        for series in self._cli.metric_series(region, AGENT_METRICS, MEMORY_USED):
            instance = dict(series.dimensions).get(INSTANCE_ID)
            if instance is not None:
                found.setdefault(instance, []).append(series)
        return found

    def _read_machines(self, key: Tuple[Batch, Window]) -> Answers[MachineUse]:
        """Read what a batch's instances did, and the memory of those whose agent reports it."""
        (region, ids), window = key
        agents, memory, note = self._memory(region)
        periods = self._periods(region, window)
        asked = {
            instance: [*machine_series(instance, periods[instance]), *agents.get(instance, ())] for instance in ids
        }
        return {
            instance: machine_use(maxima, periods[instance], memory.get(instance), note)
            for instance, maxima in self._maxima(region, asked, window).items()
        }

    def _periods(self, region: str, window: Window) -> Dict[str, int]:
        """Give the seconds each of a region's instances has its CPU read by.

        One that was started in the window, or may have been, has it read by short times, which tell how long it ran.
        """
        start = utc_text(window.start)
        return {
            instance.id: HOUR if "" < instance.facts.launched < start else SHORT
            for instance in self._cli.instances(region).read
        }

    def _memory(self, region: str) -> Tuple[Mapping[str, List[CloudWatchSeries]], Mapping[str, int], str]:
        """Give the agents' memory series and the bytes of memory of a region's instances, or neither, and why."""
        try:
            types, agents = self._cli.instance_types(region), self._agents.get(region)
        except AssessmentError as error:
            return {}, {}, memory_unread(error)
        memory = {
            instance.id: types[instance.instance_type].memory_mib * MIB
            for instance in self._cli.instances(region).read
            if instance.instance_type in types
        }
        return agents, memory, ""

    def _read_volumes(self, key: Tuple[Batch, Window]) -> Answers[Hourly]:
        """Read what a batch's volumes did."""
        (region, volumes), window = key
        asked = {
            volume: [CloudWatchSeries(VOLUME_METRICS, name, ((VOLUME_ID, volume),)) for name, _, _ in EBS_METRICS]
            for volume in volumes
        }
        return {volume: hourly(maxima) for volume, maxima in self._maxima(region, asked, window).items()}

    def _maxima(
        self, region: str, asked: Mapping[str, Sequence[CloudWatchSeries]], window: Window
    ) -> Dict[str, List[Maxima]]:
        """Read every series asked in one go, and give each instance or volume its own."""
        found = iter(self._cli.maxima(region, [one for series in asked.values() for one in series], window))
        return {thing: [next(found) for _ in series] for thing, series in asked.items()}


def batches(region: str, ids: Sequence[str]) -> Dict[str, Batch]:
    """Give each id the batch it is read in: the ids of its region, in order, THINGS_A_CALL at a time."""
    return {name: (region, part) for part in parts(sorted(set(ids)), THINGS_A_CALL) for name in part}


def one(reads: Reads[Use], batch: Batch, name: str, window: Window) -> Use:
    """Give what reads gave one instance or volume, with the others of its batch."""
    found = reads.get((batch, window))[name]
    if isinstance(found, AssessmentError):
        raise found
    return found


def machine_series(instance: str, period: int) -> List[CloudWatchSeries]:
    """Name the series of an instance's CPU, read by period seconds, and of its network in and out."""
    dimensions = ((INSTANCE_ID, instance),)
    network = (CloudWatchSeries(INSTANCE_METRICS, name, dimensions) for name in NETWORK)
    return [CloudWatchSeries(INSTANCE_METRICS, CPU, dimensions, period), *network]


def machine_use(
    maxima: Sequence[Maxima], period: int, memory: Optional[int], note: str
) -> Union[MachineUse, AssessmentError]:
    """Work out what an instance did from its CPU, its network in and out, and what its agent says of its memory.

    The agent's figures count only when they cover every hour the instance ran. Without detailed monitoring a point of
    the network holds 5 minutes, so a sixtieth of it is never below the busiest minute's bytes a second.
    """
    figures, agent = read(maxima[:OWN_METRICS]), read(maxima[OWN_METRICS:])
    if isinstance(figures, AssessmentError):
        return figures
    if isinstance(agent, AssessmentError):
        note, agent = memory_unread(agent), []
    cpu, received, sent = figures
    used = max((figure for series in agent for figure in series.values()), default=None)
    reported = {hour_of(stamp) for series in agent for stamp in series}
    network = [*received.values(), *sent.values()]
    return MachineUse(
        hours=len(cpu) if period == HOUR else whole(cpu) * SHORT / HOUR,
        cpu=max(cpu.values(), default=None),
        memory_left=memory_left(used, memory) if {hour_of(stamp) for stamp in cpu} <= reported else None,
        memory_note=note,
        sent=max(network) / SECONDS_PER_MINUTE if network else None,
        local_operations=None,
        os_disk={},
        data={},
        average={},
    )


def hour_of(stamp: str) -> str:
    """Give the hour a time stamp is in."""
    return stamp[: len("2026-01-05T09")]


def whole(stamps: Iterable[str]) -> int:
    """Count the short times an instance is sure to have run all of: those it ran before and after too."""
    times = {(time - datetime.min) // timedelta(seconds=SHORT) for time in map(utc_time, stamps) if time is not None}
    return sum(time - 1 in times and time + 1 in times for time in times)


def memory_left(used: Optional[float], memory: Optional[int]) -> Optional[float]:
    """Give the bytes of an instance's memory that its agent saw free in the tightest minute, where both are known."""
    return None if used is None or memory is None else (100 - used) / 100 * memory


def hourly(maxima: Sequence[Maxima]) -> Union[Hourly, AssessmentError]:
    """Add a volume's metrics hour by hour; a busiest minute's count is a sixtieth of it a second."""
    metrics = read(maxima)
    if isinstance(metrics, AssessmentError):
        return metrics
    hours: Dict[str, Load] = {}
    for (_, ops, write), figures in zip(EBS_METRICS, metrics):
        for stamp, figure in figures.items():
            add_hour(hours, stamp, ops, write, figure / SECONDS_PER_MINUTE)
    return hours


def read(maxima: Sequence[Maxima]) -> Union[List[Mapping[str, float]], AssessmentError]:
    """Give the figures of every series, or why the first one that couldn't be read wasn't."""
    figures: List[Mapping[str, float]] = []
    for series in maxima:
        if isinstance(series, AssessmentError):
            return series
        figures.append(series)
    return figures
