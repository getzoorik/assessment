"""The customer's own step on the autoscalers whose minimum something else sets: it becomes 2 there, at its source.

Step 8 leaves an autoscaler that Git, Helm, KEDA or another controller would put back as it was. Here the state's
autoscalers may all be lowered, and the steps that settle it then do with those what they do with the others: each of
their apps runs 2 copies 12 hours a day, where that is fewer than the minimum keeps.
"""

from dataclasses import replace
from typing import Dict, Mapping, Tuple

from zoorik.kubernetes.autoscalers import Autoscaled
from zoorik.kubernetes.manual import Changed
from zoorik.kubernetes.model import ClusterState, Workload
from zoorik.kubernetes.shares import Freed, asked
from zoorik.kubernetes.steps.quiet_times import QUIET_COPIES, fewer, stopped
from zoorik.savings import Kind


class ManagedAutoscalers:
    """Lets the autoscalers that something else sets be lowered too, at quiet times."""

    name = "Managed autoscalers"
    row = "Autoscalers in Git, Helm or KEDA"
    assumption = "2 copies hold each app for 12 hours a day"
    todo = (
        "Set each minimum to 2 in its own file. Let an autoscaler that is told never to scale down do so, and leave an "
        "app that two of them hold only one."
    )
    unread: Tuple[str, ...] = ()

    def __init__(self, autoscaled: Mapping[Workload, Autoscaled]) -> None:
        """Lower the apps of autoscaled that something else holds."""
        self._managed = {app: held for app, held in autoscaled.items() if held.managed}

    def apply(self, state: ClusterState) -> ClusterState:
        """Give the state with every autoscaler lowered at quiet times; as it was when that stops no copy more."""
        return replace(state, lowered=True) if self._freed(state) else state

    def changed(self, before: ClusterState, left: ClusterState) -> Mapping[Workload, Changed]:
        """Give the apps that run fewer copies at quiet times, and what those copies ask for."""
        return {
            app: Changed(Kind.WORKLOAD, f"minimum {self._managed[app].minimum} to {QUIET_COPIES} at quiet times", freed)
            for app, freed in self._freed(before).items()
        }

    def _freed(self, state: ClusterState) -> Dict[Workload, Freed]:
        """Give what the copies ask for that each of the apps runs fewer of in the state's quiet hours.

        A closed machine stays in them, so a copy on one frees nothing.
        """
        quiet = state.times()[-1]
        packed = {machine.name for machine in quiet.machines if machine.open}
        keys = stopped(quiet.pods, self._fewer)
        return asked(pod for pod in quiet.pods if pod.key in keys and pod.node in packed)

    def _fewer(self, app: Workload, copies: int) -> int:
        """Give how many copies fewer an app runs at quiet times: none when something else doesn't hold it."""
        return fewer(copies, self._managed[app]) if app in self._managed else 0
