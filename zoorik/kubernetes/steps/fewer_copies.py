"""Step 5, fewer copies at quiet times: apps with copies to spare run fewer of them 12 hours a day.

An app is a Deployment or an Argo Rollout, and its copies are its pods the run read. An app with 3 or more copies and
no HorizontalPodAutoscaler of its own runs at 2 copies for half of the hours. An app the platform puts back as it was
stays as it is, and so do StatefulSets, DaemonSets and Jobs.

The pods left at quiet times are packed onto as few of step 4's machines as hold them, under step 4's rules; no pool
grows. Those machines run the quiet half of the hours, and step 4's the other half, all at regular prices.
"""

from dataclasses import replace
from typing import Dict, List, Sequence, Set, Tuple

from zoorik.kubectl.api import Scaling
from zoorik.kubectl.objects import ADDON_MODE, Autoscaler
from zoorik.kubernetes.model import ClusterState, Phase, Pod, Workload
from zoorik.kubernetes.steps import QUIET_HOURS, month
from zoorik.kubernetes.steps.pack_across_pools import across
from zoorik.kubernetes.steps.smaller_pods import RECONCILE

ROW = "fewer copies at quiet times"
ASSUMPTION = "each app with 3 or more copies and no autoscaler of its own runs at 2 copies for 12 hours a day"
APP_KINDS = ("Deployment", "Rollout")
# An app needs at least this many copies to run fewer at quiet times.
LEAST_COPIES = 3
QUIET_COPIES = 2


class FewerCopies:
    """Runs each app with copies to spare at 2 of them at quiet times, when that frees machines then."""

    name = "Fewer copies at quiet times"
    row = ROW
    assumption = ASSUMPTION

    def __init__(self, scaling: Scaling) -> None:
        """Count copies with the cluster's autoscalers."""
        self._scaling = scaling

    def apply(self, state: ClusterState) -> ClusterState:
        """Give the state with its quiet hours' machines and pods; the state as it was when that saves nothing."""
        # An autoscaler the run couldn't read may hold any app at its copies, so no app is counted.
        if self._scaling.reason is not None:
            return state
        running = quiet_pods(state.pods, self._scaling.autoscalers)
        if len(running) == len(state.pods):
            return state
        packed = across(replace(state, pods=running), grow=False)
        if packed is None:
            return state
        quiet = replace(state, phases=(Phase(QUIET_HOURS, packed.machines, packed.pods),))
        return quiet if month(quiet) < month(state) else state


def quiet_pods(pods: Sequence[Pod], autoscalers: Sequence[Autoscaler]) -> Tuple[Pod, ...]:
    """Give the pods that run at quiet times: each app with copies to spare keeps its first copies by name."""
    apps: Dict[Workload, List[Pod]] = {}
    for pod in pods:
        if pod.workload.kind in APP_KINDS:
            apps.setdefault(pod.workload, []).append(pod)
    scaled = {(each.namespace, each.kind, each.name) for each in autoscalers}
    stopped: Set[str] = set()
    for app, copies in apps.items():
        if (app.namespace, app.kind, app.name) not in scaled:
            kept = quiet_copies(copies)
            stopped.update(pod.key for pod in sorted(copies, key=lambda pod: pod.key)[kept:])
    return tuple(pod for pod in pods if pod.key not in stopped)


def quiet_copies(copies: Sequence[Pod]) -> int:
    """Give how many of its copies an app keeps at quiet times: 2, or all of them when it has none to spare."""
    # The platform puts back an app it manages as it was.
    if len(copies) < LEAST_COPIES or any(pod.source.labels.get(ADDON_MODE) == RECONCILE for pod in copies):
        return len(copies)
    return QUIET_COPIES
