"""Steps 7 and 8, quiet times: the figures worked out by hand, the apps that stay as they are, the hours they run."""

import unittest
from dataclasses import replace
from typing import Dict, List, Mapping, Optional, Tuple

from tests.unit.fleet import GIB, NAMESPACE, api_pod, disk, machine, placed, pool, state
from zoorik.kubectl.objects import ADDON_MODE, LabelSelector, NodeSelectorTerm, Requirement, SpreadConstraint
from zoorik.kubernetes.assessment import app_results, line_results
from zoorik.kubernetes.autoscalers import Autoscaled
from zoorik.kubernetes.catalogue import AZURE_DISK
from zoorik.kubernetes.model import AppResult, ClusterState, Phase, Rate, Workload
from zoorik.kubernetes.placement import ZONE_LABEL
from zoorik.kubernetes.steps import Pipeline, Step, month
from zoorik.kubernetes.steps.quiet_times import (
    AUTOSCALERS_ASSUMPTION,
    AUTOSCALERS_ROW,
    COPIES_ASSUMPTION,
    COPIES_ROW,
    Autoscalers,
    FewerCopies,
    fewer,
)
from zoorik.kubernetes.steps.smaller_pods import RECONCILE
from zoorik.pricing.machines import Capacity
from zoorik.savings import DIRECT

WEB = Workload("Deployment", NAMESPACE, "web")
API = Workload("Deployment", NAMESPACE, "api")
DB = Workload("StatefulSet", NAMESPACE, "db")
# No app has an autoscaler.
NOTHING: Mapping[Workload, Autoscaled] = {}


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


def side_by_side(number: int, *apps: Tuple[Workload, int]) -> ClusterState:
    """Make number machines at $0.20 an hour, $146 a month, each with a copy of each of apps, which asks its CPU."""
    each = [app(number, cpu, workload, per_machine=1) for workload, cpu in apps]
    return replace(each[0], pods=tuple(pod for one in each for pod in one.pods))


def quiet_copies(after: ClusterState) -> Tuple[int, int]:
    """Count the machines and the pods at quiet times."""
    [quiet] = after.phases
    return len(quiet.machines), len(quiet.pods)


def months(today: ClusterState, *steps: Step) -> Tuple[int, ...]:
    """Give the cost a month today and after each step."""
    _, results = Pipeline(steps).run(today)
    return (month(today), *(each.after for each in results))


class FewerTest(unittest.TestCase):
    """How many copies fewer an app runs at quiet times."""

    def test_an_app_with_no_autoscaler_keeps_2_copies(self) -> None:
        """Of 10 copies 8 go, of 3 one, and of 2 or 1 none."""
        self.assertEqual([fewer(copies, None) for copies in (10, 3, 2, 1)], [8, 1, 0, 0])

    def test_an_app_with_an_autoscaler_gives_up_what_its_minimum_is_above_2(self) -> None:
        """Of 10 copies: 2 at a minimum of 4, 1 at 3, none at 2 or 1, as the autoscaler takes the rest away itself."""
        self.assertEqual([fewer(10, Autoscaled(minimum, False)) for minimum in (4, 3, 2, 1)], [2, 1, 0, 0])

    def test_an_app_below_its_autoscalers_minimum_keeps_2_copies(self) -> None:
        """3 copies at a minimum of 5: 3 - 2 = 1 goes."""
        self.assertEqual(fewer(3, Autoscaled(5, False)), 1)


class FewerCopiesTest(unittest.TestCase):
    """The figures of fewer copies, worked out by hand."""

    def test_an_app_of_4_copies_drops_to_2_and_frees_a_machine_for_12_hours(self) -> None:
        """Two machines at $0.20 hold 4 copies of 1.5 cores; 2 copies fit one: $292 to 730 x (0.5 x 2 + 0.5 x 1) x 0.2.

        That is $219, a saving of $73, half of one machine's month.
        """
        today = app(4)
        after, results = Pipeline([FewerCopies(NOTHING)]).run(today)
        (result,) = results
        self.assertEqual((result.name, result.row), ("Fewer copies at quiet times", COPIES_ROW))
        self.assertEqual((result.assumption, result.todo), (COPIES_ASSUMPTION, DIRECT))
        self.assertEqual((result.before, result.after, result.saving), (292, 219, 73))
        self.assertEqual((after.machines, after.pods), (today.machines, today.pods))
        self.assertEqual((quiet_copies(after), after.phases[0].hours), ((1, 2), 84))
        self.assertEqual(app_results(after), (AppResult("Deployment", NAMESPACE, "web", 4, 2),))
        # An app that runs as many at all hours isn't one of them.
        db = placed(api_pod("db-1", 100), "m1", workload=Workload("StatefulSet", NAMESPACE, "db"))
        alike = FewerCopies(NOTHING).apply(replace(today, pods=(*today.pods, db)))
        self.assertEqual(app_results(alike), app_results(after))
        (line,) = line_results(today, after)
        self.assertEqual((line.today, line.after, line.quiet, line.cost_today, line.cost_after), (2, 2, 1, 292, 219))
        self.assertEqual(COPIES_ROW, "fewer copies at quiet times")
        self.assertEqual(COPIES_ASSUMPTION, "2 copies hold each app for 12 hours a day")

    def test_an_app_that_keeps_its_copies_is_out_of_the_report(self) -> None:
        """On each of 4 machines a copy of web, 3 cores, and on 2 of them one of api, 0.5: web drops to 2, api stays."""
        web, api = app(4, 3000, per_machine=1), app(2, 500, API, per_machine=1)
        after = FewerCopies(NOTHING).apply(replace(web, pods=(*web.pods, *api.pods)))
        self.assertEqual(app_results(after), (AppResult("Deployment", NAMESPACE, "web", 4, 2),))

    def test_4_copies_on_4_machines_need_2_for_12_hours(self) -> None:
        """4 copies of 3 cores, one on each of 4 machines at $146: 84 hours of 4 and 84 of 2 are 3 x 146 = $438."""
        self.assertEqual(months(app(4, 3000, per_machine=1), FewerCopies(NOTHING)), (584, 438))

    def test_an_app_of_3_or_of_6_copies_drops_to_2(self) -> None:
        """3 copies on two machines and 6 on three, of 1.5 cores each, are 2 on one machine at quiet times."""
        for copies in (3, 6):
            with self.subTest(copies):
                self.assertEqual(quiet_copies(FewerCopies(NOTHING).apply(app(copies))), (1, 2))

    def test_the_copies_kept_are_the_first_by_name(self) -> None:
        """The copies that run at quiet times are the app's first two pods by namespace and name."""
        after = FewerCopies(NOTHING).apply(app(4))
        self.assertEqual(sorted(pod.source.name for pod in after.phases[0].pods), ["web-0", "web-1"])


class AutoscalersTest(unittest.TestCase):
    """The figures of the autoscalers, worked out by hand."""

    # Four full machines: 16 cores, of which web runs 2 copies at quiet times, 12 cores on 3 machines: 3.5 x 146 = $511.
    TODAY = side_by_side(4, (WEB, 2000), (API, 2000))

    def with_api_at(self, minimum: int, *, managed: bool = False, lowered: bool = False) -> Tuple[int, ...]:
        """Give the cost a month today, after fewer copies, and after api's autoscaler, of a minimum, goes to 2."""
        held = {API: Autoscaled(minimum, managed)}
        return months(replace(self.TODAY, lowered=lowered), FewerCopies(held), Autoscalers(held))

    def test_a_minimum_of_4_goes_to_2(self) -> None:
        """Api's 4 copies are 2 at quiet times: 8 cores on 2 machines: 3 x 146 = $438, a saving of $73.

        They are the hours in which web runs fewer, and no others.
        """
        self.assertEqual(self.with_api_at(4), (584, 511, 438))
        held = {API: Autoscaled(4, False)}
        after, _ = Pipeline([FewerCopies(held), Autoscalers(held)]).run(self.TODAY)
        self.assertEqual([(each.hours, len(each.machines)) for each in after.times()], [(84, 4), (84, 2)])

    def test_a_minimum_of_3_gives_up_one_copy(self) -> None:
        """Five pods of 2 cores need 3 machines: still $511."""
        self.assertEqual(self.with_api_at(3), (584, 511, 511))

    def test_a_minimum_of_2_stays(self) -> None:
        """What runs above 2 copies goes on its own at quiet times, so it is in no saving."""
        self.assertEqual(self.with_api_at(2), (584, 511, 511))

    def test_one_that_something_else_sets_stays_until_the_state_says_every_one_goes(self) -> None:
        """A minimum in a file stays, $511; with every autoscaler lowered it goes to 2, $438."""
        self.assertEqual(self.with_api_at(4, managed=True), (584, 511, 511))
        self.assertEqual(self.with_api_at(4, managed=True, lowered=True), (584, 511, 438))

    def test_the_row_has_its_assumption(self) -> None:
        """Its name, its row, what it rests on and what the customer does."""
        step = Autoscalers(NOTHING)
        self.assertEqual((step.name, step.row), ("Autoscalers at quiet times", "autoscalers at quiet times"))
        self.assertEqual((step.row, step.assumption, step.todo), (AUTOSCALERS_ROW, AUTOSCALERS_ASSUMPTION, DIRECT))
        self.assertEqual(AUTOSCALERS_ASSUMPTION, "a minimum of 2 holds each app for 12 hours a day")

    def test_an_app_without_an_autoscaler_is_fewer_copies_alone(self) -> None:
        """Web and api have none, so nothing is left for this step."""
        self.assertEqual(Autoscalers(NOTHING).apply(self.TODAY), self.TODAY)

    def test_both_steps_together_free_what_neither_does(self) -> None:
        """Three machines hold db's 3 x 1.2 cores and 3 x 1 each of web and api, 9.6 of 12.

        Without one copy of web it is 8.6, and without one of api too, 7.6, which two machines hold: $438, $438, then
        2.5 x 146 = $365. Api's copy alone leaves 8.6, so its autoscaler alone saves nothing.
        """
        today = side_by_side(3, (DB, 1200), (WEB, 1000), (API, 1000))
        held = {API: Autoscaled(3, False)}
        self.assertEqual(months(today, FewerCopies(held), Autoscalers(held)), (438, 438, 365))
        self.assertEqual(months(today, Autoscalers(held)), (438, 438))


class HoursTest(unittest.TestCase):
    """The hours they are taken from: 84 of the last phase's."""

    def off_at_nights(self, on: ClusterState, hourly: float = 0.2) -> ClusterState:
        """Add two machines, m5 and m6, with a dev pod of 3 cores each, to a cluster; they are off for 108 hours."""
        job = Workload("Job", NAMESPACE, "dev")
        dev = [placed(api_pod(f"dev-{number}", 3000, GIB), f"m{number}", workload=job) for number in (5, 6)]
        machines = (*on.machines, machine("m5", hourly=hourly), machine("m6", hourly=hourly))
        return ClusterState(on.pools, machines, (*on.pods, *dev), (Phase(108, on.machines, on.pods),))

    def test_the_quiet_hours_lie_inside_the_last_phase(self) -> None:
        """60 hours of 6 machines and 108 of 4 are 792 / 168 x 146 = 688.29, $688.

        At quiet times web's 2 copies need 2: 60 x 6 + 24 x 4 + 84 x 2 = 624, 542.29, $542. Both steps take the same
        hours, so web's autoscaler, of a minimum of 4, gives the same.
        """
        today = self.off_at_nights(app(4, 3000, per_machine=1))
        steps: List[Step] = [FewerCopies(NOTHING), Autoscalers({WEB: Autoscaled(4, False)})]
        for step in steps:
            with self.subTest(step.name):
                self.assertEqual(months(today, step), (688, 542))
                self.assertEqual([each.hours for each in step.apply(today).times()], [60, 24, 84])

    def test_the_autoscalers_take_the_hours_fewer_copies_took(self) -> None:
        """Web and api run 4 copies of 2 cores each, on 4 machines, and dev is off: $688.

        60 x 6 + 24 x 4 + 84 x 3 = 708, 615.29, $615; with api's minimum at 2 too 84 x 2, so 624, $542.
        """
        held = {API: Autoscaled(4, False)}
        today = self.off_at_nights(side_by_side(4, (WEB, 2000), (API, 2000)))
        steps: List[Step] = [FewerCopies(held), Autoscalers(held)]
        self.assertEqual(months(today, *steps), (688, 615, 542))
        after, _ = Pipeline(steps).run(today)
        self.assertEqual([(each.hours, len(each.machines)) for each in after.times()], [(60, 6), (24, 4), (84, 2)])

    def test_a_machine_that_is_off_takes_no_copy(self) -> None:
        """M5 and m6 cost $73 each: (60 x 730 + 108 x 584) / 168 = 636.14, $636.

        Web's 2 copies need two of the four at $146: (60 x 730 + 24 x 584 + 84 x 292) / 168 = 490.14, $490.
        """
        today = self.off_at_nights(app(4, 3000, per_machine=1), hourly=0.1)
        self.assertEqual(months(today, FewerCopies(NOTHING)), (636, 490))

    def test_a_phase_with_no_pods_has_no_app_to_lower(self) -> None:
        """Four machines stopped for 108 hours: 584 x 60 / 168 = 208.57, $209 before and after."""
        on = app(4, 3000, per_machine=1)
        stopped = tuple(replace(each, rate=Rate(0)) for each in on.machines)
        today = replace(on, phases=(Phase(108, stopped, ()),))
        self.assertEqual(months(today, FewerCopies(NOTHING)), (209, 209))
        self.assertEqual(FewerCopies(NOTHING).apply(today), today)


class StaysTest(unittest.TestCase):
    """The apps that stay as they are."""

    def test_an_app_with_its_own_autoscaler_stays(self) -> None:
        """One whose target is the app keeps all its copies, whoever sets it; one of another app doesn't."""
        today = app(4)
        for managed in (True, False):
            with self.subTest(managed=managed):
                self.assertEqual(FewerCopies({WEB: Autoscaled(4, managed)}).apply(today), today)
        others = (API, replace(WEB, kind="StatefulSet"), replace(WEB, namespace="other"))
        held = {each: Autoscaled(4, False) for each in others}
        self.assertEqual(quiet_copies(FewerCopies(held).apply(today)), (1, 2))

    def test_an_app_of_2_copies_a_statefulset_and_a_reconciled_app_stay(self) -> None:
        """2 copies have none to spare; StatefulSets, DaemonSets, Jobs and an app the platform resets stay too."""
        cases = {
            "2 copies": app(2),
            "StatefulSet": app(4, workload=DB),
            "DaemonSet": app(4, workload=Workload("DaemonSet", NAMESPACE, "agent")),
            "Job": app(4, workload=Workload("Job", NAMESPACE, "report")),
            "Reconcile": app(4, labels={ADDON_MODE: RECONCILE}),
        }
        for name, today in cases.items():
            with self.subTest(name):
                held = {each.workload: Autoscaled(4, False) for each in today.pods}
                self.assertEqual(FewerCopies(NOTHING).apply(today), today)
                if name != "2 copies":
                    self.assertEqual(Autoscalers(held).apply(today), today)

    def test_one_copy_the_platform_puts_back_holds_its_app(self) -> None:
        """The mode is on the last copy alone, and all four stay."""
        today = app(4)
        source = replace(today.pods[3].source, labels={ADDON_MODE: RECONCILE})
        one = replace(today, pods=(*today.pods[:3], replace(today.pods[3], source=source)))
        self.assertEqual(FewerCopies(NOTHING).apply(one), one)

    def test_an_argo_rollout_is_an_app(self) -> None:
        """A Rollout's copies drop to 2 as a Deployment's do, and so do those of one with an autoscaler."""
        rollout = replace(WEB, kind="Rollout")
        today = app(4, workload=rollout)
        self.assertEqual(quiet_copies(FewerCopies(NOTHING).apply(today)), (1, 2))
        self.assertEqual(quiet_copies(Autoscalers({rollout: Autoscaled(4, False)}).apply(today)), (1, 2))

    def test_a_cluster_whose_autoscalers_were_not_read_gets_no_fewer_copies(self) -> None:
        """One could hold any app at its copies, so no app is counted."""
        today = app(4)
        self.assertEqual(FewerCopies(None).apply(today), today)

    def test_copies_that_free_no_machine_stay_in_the_state_and_out_of_the_report(self) -> None:
        """4 copies of 0.5 cores share one machine, which 2 need too: the cost is the same, and no app is named."""
        today = app(4, 500, per_machine=4)
        after = FewerCopies(NOTHING).apply(today)
        self.assertEqual((quiet_copies(after), month(today), month(after)), ((1, 2), 146, 146))
        self.assertEqual(app_results(after), ())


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

    def test_the_copies_that_stay_need_not_be_spread_again(self) -> None:
        """Web, spread over zones, has two copies on m1 with disks of its zone, and two on m3, in m2's zone: they stop.

        M2 keeps db (3 cores), and m3 stops: 730 x (0.6 + 0.4) / 2, $365. Kubernetes looks at a spread when it places a
        pod, and the two on m1, where step 4 put one of them, stay there.
        """
        over = SpreadConstraint(1, ZONE_LABEL, "DoNotSchedule", LabelSelector({"app": "web"}, ()), None, None, None, ())
        in_z1 = replace(disk("pv"), node_affinity=(NodeSelectorTerm((Requirement(ZONE_LABEL, "In", ("z1",)),), ()),))
        zones = {"m1": "z1", "m2": "z2", "m3": "z2"}
        copies = [api_pod(f"web-{n}", 1000, GIB, labels={"app": "web"}, spread=(over,)) for n in range(4)]
        pods = [placed(each, "m1", workload=WEB, volumes=(in_z1,)) for each in copies[:2]]
        pods[1] = replace(pods[1], source=replace(pods[1].source, node="m0"))
        pods += [placed(each, "m3", workload=WEB) for each in copies[2:]]
        pods.append(placed(api_pod("db-1", 3000, GIB), "m2", workload=DB))
        machines = [machine(name, zone, attach={AZURE_DISK: 8}) for name, zone in zones.items()]
        self.assertEqual(months(state([pool()], machines, pods), FewerCopies(NOTHING)), (438, 365))

    def test_a_machine_on_spot_takes_the_copies_left(self) -> None:
        """Three machines at $146 and one on spot at $0.05, 36.50, hold 4 copies of 3 cores: 438 + 37 = $475.

        At quiet times the spot one and a regular one hold 2: 438 x 0.5 + 146 x 0.5 = 292, and 36.50 all week: $329.
        """
        today = app(4, 3000, per_machine=1)
        spot = machine("m4", hourly=0.05, capacity=Capacity.SPOT)
        before = replace(today, machines=(*today.machines[:3], spot))
        self.assertEqual(months(before, FewerCopies(NOTHING)), (475, 329))
