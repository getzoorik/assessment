"""The customer's own step on ARM machines: apps whose images have an arm64 build move to arm64 machines, where cheaper.

Every app on an open machine may then run on arm64 too, and each amd64 part is searched among arm64 types alone, bought
as it is, in its zones. A pod that asks for an architecture or a machine type keeps to it, so it stays on an amd64
machine. A new machine gives pods what step 4's model says of its type, less what an arm64 system keeps more than an
amd64 one. No new pool of them is taken for a System one, which an AKS cluster has to keep.
"""

from dataclasses import replace
from typing import Dict, Mapping, Tuple

from zoorik.format import MEBIBYTE
from zoorik.kubernetes.allocatable import ClusterNodes, TypeRoom
from zoorik.kubernetes.catalogue import AMD64, ARM64, MachineType
from zoorik.kubernetes.manual import Changed
from zoorik.kubernetes.model import MEMORY, ClusterRead, ClusterState, Workload
from zoorik.kubernetes.placement import ARCH_LABEL
from zoorik.kubernetes.steps import Pipeline, month
from zoorik.kubernetes.steps.cheaper_types import Candidate, Planned, candidates_of, parts_of
from zoorik.kubernetes.steps.part_search import Made, Part

ARM = Made(ARM64, system=False)
# What an arm64 system keeps of a machine's memory beyond what an amd64 one does, at most: this, and one part in so many
# of the memory.
KEEPS_MORE = 192 * MEBIBYTE
KEEPS_PART = 64


def arm_plans(cluster: ClusterNodes, types: Mapping[str, MachineType]) -> Dict[Part, Tuple[Candidate, ...]]:
    """Give the arm64 types that each amd64 part of a cluster may move to."""
    found: Dict[Part, Tuple[Candidate, ...]] = {}
    for part, machines in parts_of(cluster.state, types).items():
        candidates = candidates_of(cluster, machines, ARM64, types)
        if part.architecture == AMD64 and isinstance(candidates, tuple):
            found[part] = tuple(map(less_room, candidates))
    return found


def less_room(candidate: Candidate) -> Candidate:
    """Give a candidate with what an arm64 system leaves of the room that an amd64 one would."""
    room = candidate.room.allocatable
    memory = room[MEMORY] - KEEPS_MORE - candidate.kind.memory_mib * MEBIBYTE // KEEPS_PART
    return replace(candidate, room=TypeRoom({**room, MEMORY: memory}, candidate.room.attach))


def unread_arm(source: ClusterRead, planned: Planned) -> Tuple[str, ...]:
    """Say why a cluster with arm64 types to move to takes none of them."""
    return (source.no_arm,) if source.no_arm and any(planned.arm.values()) else ()


class ArmMachines:
    """Lets the apps of amd64 machines run on arm64 ones too, and packs and searches again with arm64 types as well."""

    name = "ARM machines"
    row = "ARM machines"
    assumption = "every app's images have an arm64 build"
    todo = "Build the images for arm64 too, and add an ARM pool."

    def __init__(self, again: Pipeline, unread: Tuple[str, ...]) -> None:
        """Run again, whose first step searches among arm64 types; unread says why the cluster takes none."""
        self._again = again
        self.unread = unread

    def apply(self, state: ClusterState) -> ClusterState:
        """Give the state with apps on arm64 machines, when that costs less."""
        here = {each.name for each in state.machines if each.open}
        pods = (replace(pod, archs=pod.archs | {ARM64}) if pod.node in here else pod for pod in state.pods)
        left = self._again.repeated(replace(state, pods=tuple(pods)))
        arm = {each.name for each in left.machines if each.labels.get(ARCH_LABEL) == ARM64}
        moved = any(pod.node in arm and AMD64 in pod.archs for pod in left.pods)
        settled = self._again.settled
        return left if moved and month(settled(left)) < month(settled(state)) else state

    def changed(self, before: ClusterState, left: ClusterState) -> Mapping[Workload, Changed]:
        """Give none: it is the cluster's machines that change."""
        return {}
