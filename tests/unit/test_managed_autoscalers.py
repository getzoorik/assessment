"""The customer's own step on the autoscalers that something else sets: which it lowers, and what that saves."""

import unittest
from dataclasses import replace
from typing import Any, Dict, List, Mapping, Tuple

from tests.unit.fleet import GIB, api_pod, machine, placed, pool, state
from tests.unit.test_packed import names
from tests.unit.test_quiet_times import API, DB, WEB, side_by_side
from zoorik.cloud.keys import AZURE
from zoorik.kubectl.objects import ADDON_MODE
from zoorik.kubernetes.autoscalers import Autoscaled
from zoorik.kubernetes.manual import fleet_rows
from zoorik.kubernetes.model import ClusterId, ClusterState, Phase, Pod, Rate, Workload
from zoorik.kubernetes.shares import Freed
from zoorik.kubernetes.steps import Pipeline, Step, month
from zoorik.kubernetes.steps.broken_apps import BrokenApps
from zoorik.kubernetes.steps.managed_autoscalers import ManagedAutoscalers
from zoorik.kubernetes.steps.packed import OneBigPool
from zoorik.kubernetes.steps.quiet_times import Autoscalers, FewerCopies
from zoorik.kubernetes.steps.smaller_pods import RECONCILE
from zoorik.kubernetes.steps.spot import Spot
from zoorik.savings import Item, Kind, Place, Saving

CLUSTER = ClusterId(AZURE, "sub-one", "westeurope", "cluster-one")
HERE = Place(AZURE, "sub-one", "westeurope", "cluster-one", "shop")
GIT = Workload("Deployment", "shop", "git")
CRASH = Workload("Deployment", "shop", "crash")
ML = Workload("Deployment", "shop", "ml")


def tail(held: Mapping[Workload, Autoscaled]) -> List[Step]:
    """Give the steps that settle a cluster whose autoscalers hold apps."""
    return [FewerCopies(held), Autoscalers(held), Spot()]


class StepTest(unittest.TestCase):
    """ManagedAutoscalers on four machines of $146, each with a copy of web, 2 cores, and one of api, 2 cores."""

    TODAY = side_by_side(4, (WEB, 2000), (API, 2000))

    def row(self, today: ClusterState, held: Mapping[Workload, Autoscaled]) -> Saving:
        """Give the step's row."""
        (row,), _ = fleet_rows(CLUSTER, today, Pipeline([]), [ManagedAutoscalers(held)], tail(held))
        return row

    def test_a_minimum_that_a_file_sets_goes_to_2(self) -> None:
        """Web has no autoscaler and runs 2 for 84 hours: 12 cores on 3 machines, 3.5 x 146 = $511. Api's 4 copies, too.

        So 8 cores on 2 machines: 3 x 146 = $438, a saving of $73.
        """
        self.assertEqual(
            self.row(self.TODAY, {API: Autoscaled(4, True)}),
            Saving(
                "Autoscalers in Git, Helm or KEDA",
                "2 copies hold each app for 12 hours a day",
                "Set each minimum to 2 in its own file. Let an autoscaler that is told never to scale down do so, and "
                "leave an app that two of them hold only one.",
                (Item(Kind.WORKLOAD, "api", HERE, "minimum 4 to 2 at quiet times", 73),),
            ),
        )

    def test_a_saving_is_split_by_the_copies_each_app_runs_fewer_of(self) -> None:
        """Web's two copies fewer and api's one, of 2 cores and 1 GiB each, are 10 cores on 3 machines: $511, not 584.

        Of the $73, two thirds are 48.67 and a third 24.33: $49 and $24.
        """
        row = self.row(self.TODAY, {API: Autoscaled(3, True), WEB: Autoscaled(5, True)})
        self.assertEqual(
            [(item.name, item.change, item.dollars) for item in row.items],
            [("web", "minimum 5 to 2 at quiet times", 49), ("api", "minimum 3 to 2 at quiet times", 24)],
        )

    def test_an_autoscaler_that_nothing_else_sets_counts_in_step_8_alone(self) -> None:
        """Web's goes to 2 before and after, $511, so api's saves the $73 again, and web is not among the row's."""
        row = self.row(self.TODAY, {API: Autoscaled(4, True), WEB: Autoscaled(4, False)})
        self.assertEqual([(item.name, item.dollars) for item in row.items], [("api", 73)])

    def test_a_state_where_no_copy_stops_stays_as_it_is(self) -> None:
        """A minimum of 2, one that nothing else sets, one of another app, and none at all."""
        cases: Tuple[Dict[Workload, Autoscaled], ...] = (
            {API: Autoscaled(2, True)},
            {API: Autoscaled(4, False)},
            {Workload("Deployment", "site", "api"): Autoscaled(4, True)},
            {},
        )
        for held in cases:
            with self.subTest(held):
                self.assertIs(ManagedAutoscalers(held).apply(self.TODAY), self.TODAY)

    def test_an_app_that_step_7_leaves_stays_as_it_is(self) -> None:
        """A StatefulSet, 2 copies that its minimum of 4 hasn't reached, and one that the platform puts back."""
        held = Autoscaled(4, True)
        put_back = side_by_side(4, (API, 2000))
        labelled = tuple(
            replace(pod, source=replace(pod.source, labels={ADDON_MODE: RECONCILE})) for pod in put_back.pods
        )
        for today, app in (
            (side_by_side(4, (DB, 2000)), DB),
            (side_by_side(2, (API, 2000)), API),
            (replace(put_back, pods=labelled), API),
        ):
            with self.subTest(app):
                self.assertIs(ManagedAutoscalers({app: held}).apply(today), today)

    def test_copies_that_free_no_machine_save_nothing(self) -> None:
        """Four machines with 2 cores of api and 4 of db's 2 each: db keeps all four."""
        today = side_by_side(4, (API, 1000), (DB, 3000))
        self.assertEqual(self.row(today, {API: Autoscaled(4, True)}).items, ())

    def test_copies_on_machines_that_take_no_other_pods_have_no_part_of_the_saving(self) -> None:
        """Four GPU machines run a copy of ml each, whose minimum of 4 is a file's: they stay, so the $73 are api's."""
        gpus = [machine(f"g{number}", pool="node pool gpu", open=False) for number in range(4)]
        copies = [placed(api_pod(f"ml-{each.name}", 2000, GIB), each.name, each.pool, ML) for each in gpus]
        today = replace(
            self.TODAY,
            pools=(*self.TODAY.pools, pool("gpu")),
            machines=(*self.TODAY.machines, *gpus),
            pods=(*self.TODAY.pods, *copies),
        )
        row = self.row(today, {API: Autoscaled(4, True), ML: Autoscaled(4, True)})
        self.assertEqual([(item.name, item.dollars) for item in row.items], [("api", 73)])
        step = ManagedAutoscalers({ML: Autoscaled(4, True)})
        self.assertIs(step.apply(today), today)

    def test_the_copies_are_those_of_the_last_hours(self) -> None:
        """A step before may have stopped apps at night: of the last phase's copies, api has 3, so one of them goes."""
        day = Phase(108, self.TODAY.machines, tuple(pod for pod in self.TODAY.pods if pod.source.name != "api-3"))
        night = Phase(60, (), ())
        today = replace(self.TODAY, phases=(night, day))
        step = ManagedAutoscalers({API: Autoscaled(4, True)})
        self.assertEqual(step.changed(today, step.apply(today))[API].freed, Freed(2000, GIB))


class WorkedClusterTest(unittest.TestCase):
    """The row on a whole cluster: after the broken apps' and before the rows that follow."""

    def pods(self, app: Workload, count: int, cpu: int, on: str, **changes: Any) -> List[Pod]:
        """Place some of an app's pods on a machine, each asking cpu and 1 GiB."""
        names = (f"{app.name}-{on}-{number}" for number in range(count))
        return [placed(api_pod(name, cpu, GIB), on, workload=app, **changes) for name in names]

    def test_a_cluster_with_a_broken_app_windows_and_gpu_machines(self) -> None:
        """Five machines of 4 cores at $0.20, $0.05 on spot: m1, of AKS's System pool, and four more, with 16 cores.

        Three Windows machines at $0.40, 876, and two GPU ones at $1.505, 2,197.30, are closed, so two of ten run on
        spot: 3 x 146 + 73 + 876 + 2,197 = $3,584. Without crash's 4 cores four machines hold the rest, and two of nine
        run on spot: 2 x 146 + 73 = 365, $3,438, so it saves 146. Git's autoscaler keeps 6 of 1 core each. At 2 the
        quiet 12 cores are on three machines: 2.5 x 146 = 365 less, with two that run all week on spot, 1.5 x 146 = 219
        and 73, $3,365, so it saves 73.
        """
        rate = Rate(0.2, spot=0.05)
        dev, core = Workload("Deployment", "shop", "dev"), Workload("StatefulSet", "shop", "core")
        machines = [
            *(machine(f"m{number}", rate=rate, system=number == 1) for number in range(1, 6)),
            *(machine(f"w{number}", pool="node pool win", hourly=0.4, open=False) for number in range(3)),
            *(machine(f"g{number}", pool="node pool gpu", hourly=1.505, open=False) for number in range(2)),
        ]
        pods = [
            *self.pods(CRASH, 2, 2000, "m1"),
            *self.pods(GIT, 4, 1000, "m2"),
            *self.pods(GIT, 2, 1000, "m3"),
            *self.pods(dev, 1, 2000, "m3"),
            *self.pods(dev, 1, 2000, "m4"),
            *self.pods(core, 2, 1000, "m4"),
            *self.pods(core, 4, 1000, "m5"),
        ]
        fleet = state([pool(), pool("win"), pool("gpu")], machines, pods)
        held = {GIT: Autoscaled(6, True)}
        again = Pipeline([OneBigPool(fleet.machines)])
        broken = BrokenApps({CRASH: "2 pods in CrashLoopBackOff"}, again)
        rows, _ = fleet_rows(CLUSTER, fleet, again, [broken, ManagedAutoscalers(held)], tail(held))
        self.assertEqual(month(Spot().apply(fleet)), 3584)
        self.assertEqual(names(broken.apply(fleet))[2:6], ["m1", "m2", "m3", "m4"])
        self.assertEqual(
            [[(item.name, item.change, item.dollars) for item in row.items] for row in rows],
            [[("crash", "2 pods in CrashLoopBackOff", 146)], [("git", "minimum 6 to 2 at quiet times", 73)]],
        )


if __name__ == "__main__":
    unittest.main()
