"""Step 7, fewer copies at quiet times: the figure worked out by hand, the apps that stay as they are, the limits."""

import unittest
from dataclasses import replace
from typing import Dict, Optional, Tuple

from tests.replay.clusters import autoscaler, kept_autoscaler
from tests.unit.fleet import GIB, NAMESPACE, TYPE, api_pod, machine, placed, pool, state
from zoorik.kubectl.api import Scaling
from zoorik.kubectl.objects import ADDON_MODE
from zoorik.kubernetes.assessment import app_results, line_results
from zoorik.kubernetes.model import AppResult, ClusterState, Workload
from zoorik.kubernetes.steps import Pipeline, month
from zoorik.kubernetes.steps.fewer_copies import ASSUMPTION, ROW, FewerCopies
from zoorik.kubernetes.steps.smaller_pods import RECONCILE

WEB = Workload("Deployment", NAMESPACE, "web")
NOTHING = Scaling((), None)


def app(
    copies: int,
    cpu: int = 1500,
    workload: Workload = WEB,
    labels: Optional[Dict[str, str]] = None,
    per_machine: int = 2,
) -> ClusterState:
    """Make a pool of machines at $0.20 an hour holding an app's copies, per_machine on each, each asking cpu."""
    machines = [machine(f"m{index}") for index in range(1, (copies + per_machine - 1) // per_machine + 1)]
    pods = [
        placed(
            api_pod(f"{workload.name}-{index}", cpu, GIB, labels=labels or {}),
            f"m{index // per_machine + 1}",
            workload=workload,
        )
        for index in range(copies)
    ]
    return state([pool()], machines, pods)


def quiet_copies(after: ClusterState) -> Tuple[int, int]:
    """Count the machines and the pods at quiet times."""
    [quiet] = after.phases
    return len(quiet.machines), len(quiet.pods)


class WorkedFigureTest(unittest.TestCase):
    """The figure worked out by hand."""

    def test_an_app_of_4_copies_drops_to_2_and_frees_a_machine_for_12_hours(self) -> None:
        """Two machines at $0.20 hold 4 copies of 1.5 cores; 2 copies fit one: $292 to 730 x (0.5 x 2 + 0.5 x 1) x 0.2.

        That is $219, a saving of $73, half of one machine's month.
        """
        today = app(4)
        after, results = Pipeline([FewerCopies(NOTHING)]).run(today)
        figures = [(each.name, each.row, each.assumption, each.before, each.after, each.saving) for each in results]
        self.assertEqual(figures, [("Fewer copies at quiet times", ROW, ASSUMPTION, 292, 219, 73)])
        self.assertEqual((after.machines, after.pods), (today.machines, today.pods))
        self.assertEqual((quiet_copies(after), after.phases[0].hours), ((1, 2), 84))
        self.assertEqual(app_results(after), (AppResult("Deployment", NAMESPACE, "web", 4, 2),))
        lines = [
            (each.today, each.after, each.quiet, each.cost_today, each.cost_after)
            for each in line_results(today, after, {TYPE: 0.08})
        ]
        self.assertEqual(lines, [(2, 2, 1, 292, 219)])
        self.assertEqual(
            ASSUMPTION,
            "each app with 3 or more copies and no autoscaler of its own runs at 2 copies for 12 hours a day",
        )

    def test_an_app_of_3_or_of_6_copies_drops_to_2(self) -> None:
        """3 copies on two machines and 6 on three, of 1.5 cores each, are 2 on one machine at quiet times."""
        for copies in (3, 6):
            with self.subTest(copies):
                self.assertEqual(quiet_copies(FewerCopies(NOTHING).apply(app(copies))), (1, 2))

    def test_the_copies_kept_are_the_first_by_name(self) -> None:
        """The copies that run at quiet times are the app's first two pods by namespace and name."""
        after = FewerCopies(NOTHING).apply(app(4))
        self.assertEqual(sorted(pod.source.name for pod in after.phases[0].pods), ["web-0", "web-1"])


class StaysTest(unittest.TestCase):
    """The apps that stay as they are."""

    def test_an_app_with_its_own_autoscaler_stays(self) -> None:
        """An HPA whose scale target is the app, KEDA's included, keeps all its copies; one of another app doesn't."""
        today = app(4)
        own = Scaling((kept_autoscaler(autoscaler(NAMESPACE, "web")),), None)
        self.assertEqual(FewerCopies(own).apply(today), today)
        others = [
            kept_autoscaler(autoscaler(NAMESPACE, "api")),
            kept_autoscaler(autoscaler(NAMESPACE, "web", "StatefulSet")),
            kept_autoscaler(autoscaler("other", "web")),
        ]
        self.assertEqual(quiet_copies(FewerCopies(Scaling(tuple(others), None)).apply(today)), (1, 2))

    def test_an_app_of_2_copies_a_statefulset_and_a_reconciled_app_stay(self) -> None:
        """2 copies have none to spare; StatefulSets, DaemonSets, Jobs and an app the platform resets stay too."""
        cases = {
            "2 copies": app(2),
            "StatefulSet": app(4, workload=Workload("StatefulSet", NAMESPACE, "db")),
            "DaemonSet": app(4, workload=Workload("DaemonSet", NAMESPACE, "agent")),
            "Job": app(4, workload=Workload("Job", NAMESPACE, "report")),
            "Reconcile": app(4, labels={ADDON_MODE: RECONCILE}),
        }
        for name, today in cases.items():
            with self.subTest(name):
                self.assertEqual(FewerCopies(NOTHING).apply(today), today)

    def test_an_argo_rollout_is_an_app(self) -> None:
        """A Rollout's copies drop to 2 as a Deployment's do."""
        after = FewerCopies(NOTHING).apply(app(4, workload=Workload("Rollout", NAMESPACE, "web")))
        self.assertEqual(quiet_copies(after), (1, 2))

    def test_a_cluster_whose_autoscalers_were_not_read_gets_no_step_5(self) -> None:
        """One could hold any app at its copies, so no app is counted."""
        today = app(4)
        reason = "cannot list horizontalpodautoscalers.autoscaling: access denied"
        self.assertEqual(FewerCopies(Scaling((), reason)).apply(today), today)

    def test_copies_that_free_no_machine_leave_the_state_as_it_was(self) -> None:
        """4 copies of 0.5 cores share one machine, so 2 copies at quiet times free none, and nothing is counted."""
        today = app(4, 500, per_machine=4)
        self.assertEqual(FewerCopies(NOTHING).apply(today), today)


class PoolsTest(unittest.TestCase):
    """The quiet hours' machines: any of the cluster's, with the System machine kept and closed ones as they are."""

    def test_the_copies_left_may_share_another_pools_machine(self) -> None:
        """Pool other's machine has 1 of 4 cores in use, so the 2 copies of 1.5 join it, and both of web's stop: $438.

        730 x (0.5 x 3 x 0.2 + 0.5 x 1 x 0.2) is $292.
        """
        today, other = app(4), pool("other")
        machines = [*today.machines, machine("m0", pool=other.id)]
        pods = [*today.pods, placed(api_pod("other-1", 1000, GIB), "m0", other.id)]
        before = state([*today.pools, other], machines, pods)
        after = FewerCopies(NOTHING).apply(before)
        self.assertEqual((month(before), month(after)), (438, 292))
        self.assertEqual([each.name for each in after.phases[0].machines], ["m0"])

    def test_a_closed_machine_runs_at_quiet_times_too_and_takes_no_copy(self) -> None:
        """A closed machine at $0.05 stays beside the one the 2 copies run on: 730 x (0.5 x 0.45 + 0.5 x 0.25), $256."""
        today = app(4)
        before = replace(today, machines=(*today.machines, machine("m3", hourly=0.05, open=False)))
        after = FewerCopies(NOTHING).apply(before)
        self.assertEqual((month(before), month(after)), (329, 256))
        self.assertEqual([each.name for each in after.phases[0].machines], ["m1", "m3"])
        self.assertEqual({pod.node for pod in after.phases[0].pods}, {"m1"})

    def test_a_cluster_keeps_a_system_machine_at_quiet_times(self) -> None:
        """The System machine, at $0.30, opens first and takes the 2 copies: 730 x (0.5 x 0.7 + 0.5 x 0.3) is $365.

        One of the two at $0.20 alone would be $329.
        """
        today, system = app(4), pool("system")
        machines = [*today.machines, machine("s1", pool=system.id, hourly=0.3, system=True)]
        before = state([*today.pools, system], machines, today.pods)
        after = FewerCopies(NOTHING).apply(before)
        self.assertEqual((month(before), month(after)), (511, 365))
        self.assertEqual([each.name for each in after.phases[0].machines], ["s1"])
