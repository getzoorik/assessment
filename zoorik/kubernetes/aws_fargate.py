"""Smaller pods on AWS Fargate: the pods of EKS clusters that would be billed less if they asked for what they use.

Fargate runs each pod by itself, at the first of its sizes that holds what the pod asks for and 256 MiB of memory more,
and bills that size for as long as the pod is there. The size a pod has today is in its annotation, which is what AWS
bills. The size after is for the requests that smaller pods and start-up containers, the machines' own steps, give it.

A pod counts when what it asks for today leads to the size it has, or to a larger one: Fargate may count a sidecar, or
pod-level requests, for less than Kubernetes does, and then the size after is at most the one worked out here.
"""

import re
from collections import Counter
from dataclasses import dataclass, replace
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from zoorik.errors import AssessmentError, PriceNotFound
from zoorik.format import MIB_PER_GIB, count
from zoorik.kubectl.objects import Node
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.kubectl.quantity import CPU
from zoorik.kubectl.usage import MEBIBYTE
from zoorik.kubernetes.collect import COMPUTE_TYPE_LABEL, FARGATE, NEEDED, collect
from zoorik.kubernetes.model import MEMORY, ClusterId, ClusterRead, Pod, Resources, Workload
from zoorik.kubernetes.steps.smaller_pods import SmallerPods
from zoorik.kubernetes.steps.startup import StartUp
from zoorik.pricing.fargate_prices import FargatePrices, FargateRate
from zoorik.pricing.machines import HOURS_PER_MONTH
from zoorik.savings import Item, Kind, Place, Saving, counted

ROW = "Fargate pods made smaller (EKS)"
TODO = (
    "Lower the app's requests and limits in its file to fit the new size, with 256 MiB of memory to spare. If an "
    "autoscaler follows the app's CPU or memory, raise its target too."
)
# Why a pod isn't counted.
NO_HOURS = "hours a month not known"
NO_SIZE = "size for smaller requests not known"
# Fargate's sizes: each CPU in millicores, and the sizes of memory it comes with in MiB.
SIZES: Sequence[Tuple[int, Sequence[int]]] = (
    (250, (512, 1024, 2048)),
    (500, range(1024, 4097, 1024)),
    (1000, range(2048, 8193, 1024)),
    (2000, range(4096, 16385, 1024)),
    (4000, range(8192, 30721, 1024)),
    (8000, range(16384, 61441, 4096)),
    (16000, range(32768, 122881, 8192)),
)
# What Fargate adds to a pod's memory, for the parts of Kubernetes that run beside it.
ADDED_MEMORY = 256 * MEBIBYTE
MILLICORES = 1000
# A size as the annotation writes it, such as 0.25vCPU 0.5GB.
GIVEN = re.compile(r"([0-9]+(?:\.[0-9]+)?)vCPU ([0-9]+(?:\.[0-9]+)?)GB")
# The controllers that keep their pods running all month. A Job's pods end, and another kind's may.
LASTING = ("ReplicaSet", "StatefulSet", "ReplicationController")
# More of a resource than a cluster's pods ask for.
BOUNDLESS = 2**60


@dataclass(frozen=True)
class Size:
    """A size of Fargate's: its CPU in millicores and its memory in MiB."""

    cpu: int
    memory: int

    def __str__(self) -> str:
        """Write the size, such as 0.25 vCPU and 0.5 GB."""
        return f"{self.vcpu:g} vCPU and {self.gb:g} GB"

    @property
    def vcpu(self) -> float:
        """Give its vCPUs."""
        return self.cpu / MILLICORES

    @property
    def gb(self) -> float:
        """Give its memory in GB."""
        return self.memory / MIB_PER_GIB

    def holds(self, other: "Size") -> bool:
        """Tell whether other has no more CPU and no more memory."""
        return self.cpu >= other.cpu and self.memory >= other.memory

    def month(self, rate: FargateRate) -> float:
        """Give what a pod of this size that always runs costs a month."""
        return (self.vcpu * rate.vcpu + self.gb * rate.gb) * HOURS_PER_MONTH


@dataclass(frozen=True)
class Resize:
    """A pod whose size changes: its app, its size today and the one after."""

    app: Workload
    today: Size
    after: Size


@dataclass(frozen=True)
class Found:
    """A cluster's pods on Fargate: those whose size changes, and the reason of each one that isn't counted."""

    resizes: Tuple[Resize, ...]
    left: Tuple[str, ...]


def size_for(request: Resources) -> Optional[Size]:
    """Give the size that Fargate runs a pod at for what it asks; None when it asks more than the largest one holds."""
    memory = request.get(MEMORY, 0) + ADDED_MEMORY
    fitting = (
        Size(cpu, size)
        for cpu, sizes in SIZES
        for size in sizes
        if request.get(CPU, 0) <= cpu and memory <= size * MEBIBYTE
    )
    return next(fitting, None)


def given(pod: ApiPod) -> Optional[Size]:
    """Give the size that a pod's annotation says it has; None when it says none."""
    found = GIVEN.fullmatch(pod.provisioned)
    if found is None:
        return None
    return Size(round(float(found.group(1)) * MILLICORES), round(float(found.group(2)) * MIB_PER_GIB))


def boundless(node: Node) -> Node:
    """Give a node as a machine that has room for every pod."""
    labels = {key: value for key, value in node.labels.items() if key != COMPUTE_TYPE_LABEL}
    return replace(node, labels=labels, allocatable=dict.fromkeys(NEEDED, BOUNDLESS))


def resized(cluster: ClusterId, read: ClusterRead) -> List[Tuple[Pod, Pod]]:
    """Give each pod on a Fargate node as it is, and as it is once it asks for what it uses.

    An app may have pods on machines too, and one request holds its busiest pod, so every pod is sized. Fargate has the
    room for what a pod asks, so every node is taken to have it, and no pod is held back.
    """
    snapshot = read.snapshot
    fargate = {node.name for node in snapshot.nodes if node.labels.get(COMPUTE_TYPE_LABEL) == FARGATE}
    if not fargate:
        return []
    nodes = tuple(map(boundless, snapshot.nodes))
    today = collect(cluster, replace(read, snapshot=replace(snapshot, nodes=nodes))).state
    sized = SmallerPods(snapshot.usage.peaks, snapshot.limit_ranges).apply(today)
    after = StartUp(snapshot.limit_ranges, []).apply(sized)
    return [(old, new) for old, new in zip(today.pods, after.pods) if old.node in fargate]


def find(cluster: ClusterId, read: ClusterRead) -> Found:
    """Find a cluster's pods on Fargate whose size changes, and those that can't be counted."""
    usage = read.snapshot.usage.reason
    resizes: List[Resize] = []
    left: List[str] = []
    for old, new in resized(cluster, read):
        controller = old.source.controller
        today, asked, after = given(old.source), size_for(old.request), size_for(new.request)
        if controller is None or controller.kind not in LASTING:
            left.append(NO_HOURS)
        elif usage is not None:
            left.append(f"usage not read: {usage}")
        elif today is None or asked is None or not asked.holds(today):
            left.append(NO_SIZE)
        elif after is not None and after != today:
            resizes.append(Resize(old.workload, today, after))
    return Found(tuple(resizes), tuple(left))


def app_item(cluster: ClusterId, app: Workload, resizes: Sequence[Resize], rate: FargateRate) -> Item:
    """Give an app's item: how many of its pods go from which size to which, and what that saves."""
    changes = Counter((each.today, each.after) for each in resizes)
    return Item(
        Kind.WORKLOAD,
        app.name,
        Place(cluster.cloud, cluster.account, cluster.region, cluster.name, app.namespace),
        "; ".join(f"{count(pods, 'pod')} from {today} to {after}" for (today, after), pods in changes.items()),
        sum(each.today.month(rate) - each.after.month(rate) for each in resizes),
    )


def app_items(cluster: ClusterId, resizes: Sequence[Resize], rate: FargateRate) -> List[Item]:
    """Give the items of a cluster's apps."""
    apps: Dict[Workload, List[Resize]] = {}
    for each in resizes:
        apps.setdefault(each.app, []).append(each)
    return [app_item(cluster, app, found, rate) for app, found in apps.items()]


def fargate_pods(clusters: Iterable[Tuple[ClusterId, ClusterRead]], prices: FargatePrices) -> Saving:
    """Count what the pods of clusters save at the size Fargate runs them at once they ask for what they use."""
    items: List[Item] = []
    unread: List[str] = []
    for cluster, read in clusters:
        found = find(cluster, read)
        where = f'cluster "{cluster.name}" in {cluster.region}'
        unread += (f"{count(pods, 'Fargate pod')} of {where}: {why}" for why, pods in Counter(found.left).items())
        if not found.resizes:
            continue
        try:
            items += app_items(cluster, found.resizes, prices.rate(cluster.region))
        except PriceNotFound as error:
            unread.append(str(error))
        except AssessmentError as error:
            unread.append(f"Fargate prices not readable for {cluster.region}: {error}")
    return Saving(ROW, "", TODO, counted(items), tuple(dict.fromkeys(unread)))
