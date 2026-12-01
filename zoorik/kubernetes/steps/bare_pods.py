"""Step 6, pods that nothing recreates: pods with no controller move too, so their machines can go.

They are created again once, with their start-up containers lowered, wherever the packing and the search put them, and
stay there from then on: nothing makes them leave a machine at quiet times. A pod that something else keeps on its
machine, such as a local volume, stays.
"""

from dataclasses import replace
from typing import AbstractSet, Optional, Sequence

from zoorik.kubernetes.collect import NO_CONTROLLER
from zoorik.kubernetes.model import ClusterState
from zoorik.kubernetes.steps import Pipeline, Step

ROW = "pods that nothing recreates"
ASSUMPTION = "the pods that nothing recreates are created again on other machines"
TODO = "Indirect: create these pods again once; their machines then go."


class BarePods:
    """Moves the pods with no controller too, and runs the steps that pack and search the machines again."""

    name = "Pods that nothing recreates"
    row = ROW
    assumption = ASSUMPTION
    todo = TODO

    def __init__(self, again: Sequence[Step]) -> None:
        """Run again's steps on the cluster whose bare pods may move."""
        self._again = Pipeline(again)

    def apply(self, state: ClusterState) -> ClusterState:
        """Give the state the steps leave when the bare pods move with the others."""
        bare = {pod.key for pod in state.pods if pod.stays == NO_CONTROLLER}
        if not bare:
            return state
        left, _ = self._again.run(marked(state, bare, None))
        return marked(left, bare, NO_CONTROLLER)


def marked(state: ClusterState, pods: AbstractSet[str], stays: Optional[str]) -> ClusterState:
    """Give the state with why each of pods stays on its machine; None for pods that may move."""
    return replace(state, pods=tuple(replace(pod, stays=stays) if pod.key in pods else pod for pod in state.pods))
