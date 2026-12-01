"""The customer's own step on broken apps: those whose every pod crashes again and again, or can't start, do no work.

A pod is broken when its node has had it for an hour or more, and one of its containers or init containers can't start
at all, or crashes at least once every ten minutes on average since then: the kubelet takes a container that has run for
ten minutes to be well again. An app is broken when every pod of it that the run read is. Static pods, and the pods that
the platform runs for its own add-ons, aren't the customer's to delete.

A Job's pod, and any that no lasting controller keeps, goes by itself some time, and a machine that came for it goes too
and costs only those hours today. So such a pod is broken only on a machine that was made a day or more ago.

The broken apps' pods go, with the closed machines that only they were on, and the cluster is packed and searched again.
"""

from datetime import datetime, timedelta
from typing import Dict, FrozenSet, List, Mapping, Optional, Tuple

from zoorik.cloud.keys import PLATFORM_NAMESPACES
from zoorik.format import count
from zoorik.kubectl.api import Snapshot
from zoorik.kubectl.objects import ADDON_MODE
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.kubernetes.collect import owners_of, workload_of
from zoorik.kubernetes.manual import Changed
from zoorik.kubernetes.model import ClusterState, Workload
from zoorik.kubernetes.shares import asked
from zoorik.kubernetes.steps import Pipeline, without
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
# The controllers that keep their pods running all month. A Job's pods end, and another kind's may.
LASTING = ("ReplicaSet", "StatefulSet", "ReplicationController", "DaemonSet")
# A machine that has been there this long didn't come for a pod that ends.
A_DAY = timedelta(days=1)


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


def lasts(pod: ApiPod, made: Optional[datetime], read_at: datetime) -> bool:
    """Tell whether a pod stays, or the machine it is on, made at some time, does when it goes."""
    kept = pod.controller is not None and pod.controller.kind in LASTING
    return kept or (made is not None and read_at - made >= A_DAY)


def customers(pod: ApiPod) -> bool:
    """Tell whether a pod is the customer's to delete."""
    return not (pod.static or pod.namespace in PLATFORM_NAMESPACES or ADDON_MODE in pod.labels)


def broken_apps(snapshot: Snapshot) -> Dict[Workload, str]:
    """Give each broken app of a cluster, and what is wrong with its pods, such as 2 pods in CrashLoopBackOff."""
    owners, read_at = owners_of(snapshot), snapshot.read_at
    made = {node.name: node.created for node in snapshot.nodes}
    apps: Dict[Workload, List[FrozenSet[str]]] = {}
    for pod in snapshot.pods:
        counts = customers(pod) and lasts(pod, made.get(pod.node or ""), read_at)
        found = faults(pod, read_at) if counts else frozenset()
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

    def __init__(self, apps: Mapping[Workload, str], again: Pipeline) -> None:
        """Remove apps, each given with what is wrong with its pods, and run again on what is left."""
        self._apps = apps
        self._again = again

    def apply(self, state: ClusterState) -> ClusterState:
        """Give the state without the broken apps."""
        keys = {pod.key for pod in state.pods if pod.workload in self._apps}
        if not keys:
            return state
        return self._again.repeated(without(state, keys))

    def changed(self, before: ClusterState, left: ClusterState) -> Mapping[Workload, Changed]:
        """Give the broken apps, and what each frees: its requests on open machines, and on closed ones that go."""
        kept = {machine.name for machine in left.machines}
        freed = {machine.name for machine in before.machines if machine.open or machine.name not in kept}
        gone = asked(pod for pod in before.pods if pod.workload in self._apps and pod.node in freed)
        return {app: Changed(Kind.WORKLOAD, self._apps[app], gone[app]) for app in gone}
