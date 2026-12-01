"""Step 5, start-up containers: none of them reserves more than its pod does once it runs.

A pod reserves the larger of what it starts with and what it runs with, for as long as it runs. So the CPU and memory
request of a start-up container, an init container that isn't a sidecar, becomes at most what the pod's containers and
sidecars ask for in all, less the sidecars already running beside it. Its limit stays, and its request never goes up.
A pod that step 1 didn't size stays as it is, since it may use as much as its start-up containers ask for. So does one
that nothing recreates, until step 6 has it created again: no start-up container of a running pod can change.
"""

from dataclasses import replace
from typing import Dict, List, Mapping, Sequence

from zoorik.kubectl.objects import InitContainer, LimitItem, LimitRange
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.kubernetes.model import ClusterState, Pod, Resources
from zoorik.kubernetes.placement import added
from zoorik.kubernetes.steps import Pipeline, Step
from zoorik.kubernetes.steps.smaller_pods import CONTAINER_LIMITS, SIZED, bounded, limits_by_namespace, resized, running
from zoorik.savings import DIRECT

ROW = "start-up containers"
ASSUMPTION = "a start-up step needs no more reserved than its app's running containers do; its limit stays"


def capped(source: ApiPod, requests: Mapping[str, Resources], items: Sequence[LimitItem]) -> Dict[str, Resources]:
    """Give each container's requests with every start-up container at most what its pod reserves once it runs.

    items are its namespace's limits.
    """
    bounds = [item for item in items if item.type == CONTAINER_LIMITS]
    new = dict(requests)
    # What isn't running yet when the next start-up container starts.
    room: Resources = {}
    for name in running(source):
        room = added(room, requests[name])
    for init in source.init_containers:
        if init.sidecar:
            room = {key: amount - requests[init.name].get(key, 0) for key, amount in room.items()}
        else:
            new[init.name] = {**requests[init.name], **lowered(init, requests[init.name], room, bounds)}
    return new


def lowered(init: InitContainer, today: Resources, room: Resources, bounds: List[LimitItem]) -> Dict[str, int]:
    """Give the requests of a start-up container that are above room, at room or the least that bounds allow it.

    Where room is 0 nothing says what it needs, so it keeps today's.
    """
    asked = {key: today[key] for key in SIZED if 0 < room.get(key, 0) < today.get(key, 0)}
    return {key: min(most, bounded(room[key], init.limits.get(key), bounds, key)) for key, most in asked.items()}


class StartUp:
    """Lowers the start-up containers, and runs the steps that pack and search the machines again."""

    name = "Start-up containers"
    row = ROW
    assumption = ASSUMPTION
    todo = DIRECT

    def __init__(self, limit_ranges: Sequence[LimitRange], again: Sequence[Step]) -> None:
        """Lower within limit_ranges, and run again's steps on the cluster whose pods then ask for less."""
        self._limits = limits_by_namespace(limit_ranges)
        self._again = Pipeline(again)

    def apply(self, state: ClusterState) -> ClusterState:
        """Give the state the steps leave once the start-up containers ask for less."""
        pods = tuple(map(self._lowered, state.pods))
        if pods == state.pods:
            return state
        left, _ = self._again.run(replace(state, pods=pods))
        return left

    def _lowered(self, pod: Pod) -> Pod:
        """Give a pod with its start-up containers at most what it reserves once it runs; some stay as they are."""
        if not pod.sized or (pod.source.controller is None and pod.stays is not None):
            return pod
        items = self._limits.get(pod.source.namespace, [])
        return resized(pod, capped(pod.source, pod.requests, items), pod.level, items)
