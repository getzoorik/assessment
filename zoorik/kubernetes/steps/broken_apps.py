"""The customer's own step on broken apps: those whose every pod crashes again and again, or can't start, do no work.

A pod is broken when its node has had it for an hour or more, and one of its containers or init containers can't start
at all, or crashes at least once every ten minutes on average since then: the kubelet takes a container that has run for
ten minutes to be well again. An app is broken when every pod of it that the run read is. Static pods, and the pods that
the platform runs for its own add-ons, aren't the customer's to delete.

The broken apps' pods go, with the closed machines that only they were on, and the cluster is packed and searched again.
"""

from datetime import datetime, timedelta
from typing import Dict, FrozenSet, List, Mapping, Sequence, Tuple

from zoorik.cloud.keys import PLATFORM_NAMESPACES
from zoorik.format import count
from zoorik.kubectl.api import Snapshot
from zoorik.kubectl.objects import ADDON_MODE
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.kubectl.quantity import CPU
from zoorik.kubernetes.collect import owners_of, workload_of
from zoorik.kubernetes.manual import Changed
from zoorik.kubernetes.model import MEMORY, ClusterState, Workload
from zoorik.kubernetes.shares import Freed
from zoorik.kubernetes.steps import Pipeline, Step, without
from zoorik.savings import Kind

# The row that the scheduled jobs count in too, what it rests on, and what the customer does for it.
ROW = "Broken pods, and jobs for the hours they run"
ASSUMPTION = "the broken apps aren't needed, and each scheduled job takes as long as its longest kept run and an hour"
TODO = "Delete each broken app or scale it to 0, and run each scheduled job in a pool that scales to 0 between runs."

# Why a container waits that crashed and is started again later and later.
CRASHING = "CrashLoopBackOff"
# Why a container waits that can't start.
CANT_START = frozenset(
    {
        "ImagePullBackOff",
        "ErrImagePull",
        "InvalidImageName",
        "ErrImageNeverPull",
        "CreateContainerConfigError",
        "CreateContainerError",
    }
)
HOUR = timedelta(hours=1)
SPELL = timedelta(minutes=10)


def faults(pod: ApiPod, read_at: datetime) -> FrozenSet[str]:
    """Give Kubernetes' words for what breaks a pod; none for a pod that isn't broken."""
    age = timedelta(0) if pod.started is None else read_at - pod.started
    if age < HOUR:
        return frozenset()
    return frozenset(
        each.reason
        for each in pod.waiting
        if (each.reason == CRASHING and each.restarts * SPELL >= age)
        or (each.reason in CANT_START and each.restarts == 0)
    )


def customers(pod: ApiPod) -> bool:
    """Tell whether a pod is the customer's to delete."""
    return not (pod.static or pod.namespace in PLATFORM_NAMESPACES or ADDON_MODE in pod.labels)


def broken_apps(snapshot: Snapshot) -> Dict[Workload, str]:
    """Give each broken app of a cluster, and what is wrong with its pods, such as 2 pods in CrashLoopBackOff."""
    owners = owners_of(snapshot)
    apps: Dict[Workload, List[FrozenSet[str]]] = {}
    for pod in snapshot.pods:
        found = faults(pod, snapshot.read_at) if customers(pod) else frozenset()
        apps.setdefault(workload_of(pod, owners), []).append(found)
    return {
        app: f"{count(len(pods), 'pod')} in {' and '.join(sorted(frozenset().union(*pods)))}"
        for app, pods in apps.items()
        if all(pods)
    }


class BrokenApps:
    """Removes the broken apps, and runs the steps that pack and search the machines again."""

    name = "Broken pods"
    row = ROW
    assumption = ASSUMPTION
    todo = TODO
    unread: Tuple[str, ...] = ()

    def __init__(self, apps: Mapping[Workload, str], again: Sequence[Step]) -> None:
        """Remove apps, each given with what is wrong with its pods, and run again's steps on what is left."""
        self._apps = apps
        self._again = Pipeline(again)

    def apply(self, state: ClusterState) -> ClusterState:
        """Give the state the steps leave without the broken apps."""
        keys = {pod.key for pod in state.pods if pod.workload in self._apps}
        if not keys:
            return state
        left, _ = self._again.run(without(state, keys))
        return left

    def changed(self, before: ClusterState, left: ClusterState) -> Mapping[Workload, Changed]:
        """Give the broken apps, and what each frees: its requests on open machines, and on closed ones that go."""
        kept = {machine.name for machine in left.machines}
        freed = {machine.name for machine in before.machines if machine.open or machine.name not in kept}
        totals: Dict[Workload, Freed] = {}
        for pod in before.pods:
            if pod.workload in self._apps and pod.node in freed:
                each = totals.get(pod.workload, Freed(0, 0))
                cpu, memory = pod.request.get(CPU, 0), pod.request.get(MEMORY, 0)
                totals[pod.workload] = Freed(each.cpu + cpu, each.memory + memory)
        return {app: Changed(Kind.WORKLOAD, self._apps[app], totals[app]) for app in totals}
