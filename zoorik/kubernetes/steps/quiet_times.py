"""Steps 7 and 8, quiet times: apps with copies to spare run fewer of them 12 hours a day.

An app is a Deployment or an Argo Rollout, and its copies are its pods the run read. With 3 copies or more and no
autoscaler, it runs 2 at quiet times. With an autoscaler, only what the minimum is above 2 can go, since the rest goes
on its own when it is quiet; so the autoscaler's minimum becomes 2, where nothing else would set it again. An app the
platform puts back as it was stays as it is, and so do StatefulSets, DaemonSets and Jobs. Disruption budgets don't
count.

The quiet hours are 84 of the state's last phase's, or of the week when it has none. The copies left are packed onto as
few of that phase's machines as hold them, by step 2's rules.
"""

from dataclasses import replace
from typing import Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set

from zoorik.kubectl.objects import ADDON_MODE
from zoorik.kubernetes.autoscalers import Autoscaled
from zoorik.kubernetes.model import WEEK, ClusterState, Pod, Workload
from zoorik.kubernetes.steps import DIRECT
from zoorik.kubernetes.steps.packed import phase
from zoorik.kubernetes.steps.smaller_pods import RECONCILE

COPIES_ROW = "fewer copies at quiet times"
COPIES_ASSUMPTION = "2 copies hold each app for 12 hours a day"
AUTOSCALERS_ROW = "autoscalers at quiet times"
AUTOSCALERS_ASSUMPTION = "a minimum of 2 holds each app for 12 hours a day"
APP_KINDS = ("Deployment", "Rollout")
QUIET_COPIES = 2
# The quiet hours of the week: 12 a day.
QUIET_HOURS = WEEK // 2

# How many copies fewer an app with a number of them runs at quiet times.
Lowers = Callable[[Workload, int], int]


def fewer(copies: int, held: Optional[Autoscaled]) -> int:
    """Give how many copies fewer an app runs at quiet times, with the autoscalers that hold it, or None for none."""
    floor = copies if held is None else min(copies, held.minimum)
    return max(0, floor - QUIET_COPIES)


def stopped(pods: Sequence[Pod], lowers: Lowers) -> FrozenSet[str]:
    """Name the copies that don't run at quiet times: of each app, the last ones by name."""
    apps: Dict[Workload, List[str]] = {}
    put_back: Set[Workload] = set()
    for pod in pods:
        if pod.workload.kind in APP_KINDS:
            apps.setdefault(pod.workload, []).append(pod.key)
            if pod.source.labels.get(ADDON_MODE) == RECONCILE:
                put_back.add(pod.workload)
    return frozenset(
        key
        for app, copies in apps.items()
        if app not in put_back
        for key in sorted(copies)[len(copies) - lowers(app, len(copies)) :]
    )


def quieter(state: ClusterState, lowers: Lowers) -> ClusterState:
    """Give the state with fewer copies in 84 hours of its last phase; as it was when no app can spare one.

    A change that frees no machine stays, since the copies another step stops then may free one with it.
    """
    last = state.times()[-1]
    keys = stopped(last.pods, lowers)
    if not keys:
        return state
    running = tuple(pod for pod in last.pods if pod.key not in keys)
    quiet = phase(replace(state, machines=last.machines, pods=running), QUIET_HOURS)
    left = last.hours - QUIET_HOURS
    rest = (replace(last, hours=left),) if state.phases and left else ()
    return replace(state, phases=(*state.phases[:-1], *rest, quiet))


class FewerCopies:
    """Runs each app with copies to spare and no autoscaler at 2 of them at quiet times."""

    name = "Fewer copies at quiet times"
    row = COPIES_ROW
    assumption = COPIES_ASSUMPTION
    todo = DIRECT

    def __init__(self, autoscaled: Optional[Mapping[Workload, Autoscaled]]) -> None:
        """Leave out the apps of autoscaled; every app when it is None, as one that wasn't read may hold any of them."""
        self._autoscaled = autoscaled

    def apply(self, state: ClusterState) -> ClusterState:
        """Give the state with its quiet hours."""
        held = self._autoscaled
        if held is None:
            return state
        return quieter(state, lambda app, copies: 0 if app in held else fewer(copies, None))


class Autoscalers:
    """Sets to 2 at quiet times the minimum of each autoscaler that nothing else sets, or of all in a lowered state."""

    name = "Autoscalers at quiet times"
    row = AUTOSCALERS_ROW
    assumption = AUTOSCALERS_ASSUMPTION
    todo = DIRECT

    def __init__(self, autoscaled: Mapping[Workload, Autoscaled]) -> None:
        """Lower the apps of autoscaled."""
        self._autoscaled = autoscaled

    def apply(self, state: ClusterState) -> ClusterState:
        """Give the state with its quiet hours."""
        return quieter(state, lambda app, copies: self._fewer(app, copies, lowered=state.lowered))

    def _fewer(self, app: Workload, copies: int, *, lowered: bool) -> int:
        """Give how many copies fewer an app with an autoscaler runs; when lowered, whatever else sets its minimum."""
        held = self._autoscaled.get(app)
        return 0 if held is None or (held.managed and not lowered) else fewer(copies, held)
