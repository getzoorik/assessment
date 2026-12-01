"""One cluster's API, read whole: the protocol both read methods give, and the snapshot they give it as."""

from dataclasses import dataclass
from datetime import datetime
from typing import Callable, FrozenSet, List, Mapping, Optional, Protocol, Sequence, Tuple, TypeVar, Union

from zoorik.cloud.fields import Record
from zoorik.errors import AssessmentError
from zoorik.kubectl.objects import (
    AUTOSCALERS,
    CLAIMS,
    CRON_JOBS,
    CSI_NODES,
    JOBS,
    LIMIT_RANGES,
    NAMESPACES,
    NODES,
    PODS,
    REPLICASETS,
    VOLUMES,
    Autoscaler,
    CronJob,
    CsiNode,
    Json,
    Kind,
    LimitRange,
    Namespace,
    Node,
    Owned,
    PersistentVolume,
    PersistentVolumeClaim,
    Pod,
    Run,
    read_autoscaler,
    read_claim,
    read_cron_job,
    read_csi_node,
    read_limit_range,
    read_namespace,
    read_node,
    read_owned,
    read_pod,
    read_run,
    read_volume,
    with_kept_labels,
)
from zoorik.kubectl.usage import SampleWindow, Usage

# Both read methods list each kind in pages of 500, and give each request to the API server 60 s.
PAGE_SIZE = 500
REQUEST_TIMEOUT_SECONDS = 60
REQUEST_TIMEOUT = f"{REQUEST_TIMEOUT_SECONDS}s"

T = TypeVar("T")


@dataclass(frozen=True)
class Storage:
    """A cluster's volume claims, its volumes and its CSI drivers' attach limits; none of them when one isn't read."""

    claims: Tuple[PersistentVolumeClaim, ...]
    volumes: Tuple[PersistentVolume, ...]
    csi_nodes: Tuple[CsiNode, ...]
    # None when all three were read.
    reason: Optional[str]


@dataclass(frozen=True)
class Scaling:
    """A cluster's HorizontalPodAutoscalers, or why they couldn't be read."""

    autoscalers: Tuple[Autoscaler, ...]
    # None when they were read.
    reason: Optional[str]


@dataclass(frozen=True)
class Schedules:
    """A cluster's CronJobs, or why they couldn't be read, and the runs of theirs that it keeps."""

    cron_jobs: Tuple[CronJob, ...]
    # None when they were read.
    reason: Optional[str]
    runs: Tuple[Run, ...]


@dataclass(frozen=True)
class Namespaces:
    """A cluster's namespaces, or why they couldn't be read."""

    items: Tuple[Namespace, ...]
    # None when they were read.
    reason: Optional[str]


@dataclass(frozen=True)
class Snapshot:
    """A cluster as the run read it: every kind the allowlist names, when, and its usage over the window."""

    nodes: Tuple[Node, ...]
    pods: Tuple[Pod, ...]
    owners: Tuple[Owned, ...]
    storage: Storage
    limit_ranges: Tuple[LimitRange, ...]
    scaling: Scaling
    usage: Usage
    # When the kinds had been listed, in UTC.
    read_at: datetime
    schedules: Schedules
    namespaces: Namespaces
    # The nodes that came only to make room for the pod that read the cluster, and go with it: they are in no figure.
    passing: FrozenSet[str] = frozenset()


class KubeApi(Protocol):
    """A cluster's API, read whole by one read method."""

    def read(self, window: SampleWindow) -> Snapshot:
        """Read every kind and sample usage over window; fail when one of KINDS can't be read."""


def records(kind: Kind, items: Sequence[Json]) -> List[Record]:
    """Give kind's kept items as records, each named by its place in the list."""
    return [Record(item, f"{kind.resource}[{index}]") for index, item in enumerate(items)]


def readable(
    kind: Kind, value: Union[Sequence[Json], str], read: Callable[[Record], T]
) -> Tuple[Tuple[T, ...], Optional[str]]:
    """Read the kept items of a kind the cluster is read without; none, and why, when they couldn't be listed or read.

    Value is the items, or why they couldn't be listed.
    """
    if isinstance(value, str):
        return (), value
    try:
        return tuple(read(record) for record in records(kind, value)), None
    except AssessmentError as error:
        return (), f"cannot read {kind.resource}: {error}"


def storage_of(optional: Mapping[str, Union[Sequence[Json], str]]) -> Storage:
    """Read the volume claims, volumes and CSINodes as one group: by one alone, a machine would show slots it lacks."""
    claims, no_claims = readable(CLAIMS, optional[CLAIMS.name], read_claim)
    volumes, no_volumes = readable(VOLUMES, optional[VOLUMES.name], read_volume)
    csi_nodes, no_csi_nodes = readable(CSI_NODES, optional[CSI_NODES.name], read_csi_node)
    reason = no_claims or no_volumes or no_csi_nodes
    return Storage(claims, volumes, csi_nodes, None) if reason is None else Storage((), (), (), reason)


def snapshot(
    items: Mapping[str, Sequence[Json]],
    optional: Mapping[str, Union[Sequence[Json], str]],
    usage: Usage,
    read_at: datetime,
) -> Snapshot:
    """Make the snapshot from each kind's kept items, by kind name, the usage, and when the kinds had been listed.

    Each optional kind gives its kept items, or the reason it couldn't be listed. Without the LimitRanges, the usage
    can't size a pod, so it counts as not read.
    """
    limit_ranges, no_limit_ranges = readable(LIMIT_RANGES, optional[LIMIT_RANGES.name], read_limit_range)
    runs = (read_run(record) for record in records(JOBS, items[JOBS.name]))
    return Snapshot(
        nodes=tuple(read_node(record) for record in records(NODES, items[NODES.name])),
        pods=with_kept_labels([read_pod(record) for record in records(PODS, items[PODS.name])]),
        owners=tuple(
            read_owned(record, kind.item_kind)
            for kind in (REPLICASETS, JOBS)
            for record in records(kind, items[kind.name])
        ),
        storage=storage_of(optional),
        limit_ranges=limit_ranges,
        scaling=Scaling(*readable(AUTOSCALERS, optional[AUTOSCALERS.name], read_autoscaler)),
        usage=usage if no_limit_ranges is None else Usage({}, no_limit_ranges),
        read_at=read_at,
        schedules=Schedules(
            *readable(CRON_JOBS, optional[CRON_JOBS.name], read_cron_job), tuple(run for run in runs if run is not None)
        ),
        namespaces=Namespaces(*readable(NAMESPACES, optional[NAMESPACES.name], read_namespace)),
    )
