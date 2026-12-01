"""The customer's own step on scheduled jobs: how long each job's machines run, and what is left when they do."""

import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Dict, List, Mapping, Optional, Sequence

from tests.replay.clusters import READ_AT
from tests.unit.fleet import GIB, api_pod, disk, machine, placed, pool, state, taint
from tests.unit.test_broken_apps import OFFERS, searched_twice
from tests.unit.test_collect import node, snapshot
from tests.unit.test_packed import names, where
from tests.unit.test_part_search import cheaper, offer
from tests.unit.test_steps import Counted
from zoorik.cloud.keys import AZURE
from zoorik.kubectl.api import Schedules, Snapshot
from zoorik.kubectl.objects import AffinityTerm, CronJob, LabelSelector, Owned, OwnerRef, Run, Toleration
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.kubernetes.manual import Changed, fleet_rows
from zoorik.kubernetes.model import JOBS_POOL, ClusterId, ClusterState, Hold, Pod, Rate, Workload
from zoorik.kubernetes.placement import HOSTNAME, ZONE_LABEL
from zoorik.kubernetes.shares import Freed
from zoorik.kubernetes.steps import Pipeline, Step, month
from zoorik.kubernetes.steps.gp3_disks import Gp3Disks
from zoorik.kubernetes.steps.packed import OneBigPool
from zoorik.kubernetes.steps.scheduled_jobs import ScheduledJobs, job_hours, unread_jobs
from zoorik.kubernetes.steps.spot import Spot
from zoorik.pricing.machines import Capacity
from zoorik.savings import Kind

HOUR = timedelta(hours=1)
GPU = "node pool gpu"
CLUSTER = ClusterId(AZURE, "sub-one", "westeurope", "cluster-one")
REPORT = Workload("CronJob", "shop", "report")
MAIL = Workload("CronJob", "shop", "mail")
NIGHTLY = CronJob("shop", "report", "0 2 * * *", suspended=False)
# What of a pod is its source's.
SOURCE = ("affinity", "node_selector", "tolerations")
REASON = "cannot list cronjobs.batch: access denied"


def ended(minutes: int, days: int = 1, *, completed: bool = True) -> Run:
    """Make a run of report that started some days before the read and took some minutes, to complete or to fail."""
    started = READ_AT - timedelta(days=days)
    return Run("shop", "report", started, started + timedelta(minutes=minutes), completed)


def going(minutes: int) -> Run:
    """Make a run of report that started some minutes before the read, and goes on."""
    return Run("shop", "report", READ_AT - timedelta(minutes=minutes), None, completed=False)


def job_pod(name: str, on: Optional[str] = "n1", **changes: Any) -> ApiPod:
    """Make a pod of report's that its node took on an hour before the read, unless changes say otherwise."""
    given: Dict[str, Any] = {"node": on, "started": READ_AT - HOUR, "controller": ("Job", "report-1"), **changes}
    return api_pod(name, **given)


def made(name: str, at: Optional[datetime] = datetime(2025, 12, 1)) -> Any:
    """Make a node that was made at some time."""
    return replace(node(name, {}), created=at)


class JobHoursTest(unittest.TestCase):
    """job_hours: how long each job's machines run in a week."""

    def cluster(
        self, pods: Sequence[ApiPod], cron_jobs: Sequence[CronJob], runs: Sequence[Run], **kinds: Any
    ) -> Snapshot:
        """Make a cluster of node n1, made long ago, whose Job report-1 is the CronJob report's."""
        owners = (Owned("Job", "shop", "report-1", OwnerRef("CronJob", "report")),)
        given = {"owners": owners, "schedules": Schedules(tuple(cron_jobs), None, tuple(runs)), **kinds}
        return snapshot([made("n1")], pods, **given)

    def hours(self, *runs: Run, schedule: str = "0 2 * * *", suspended: bool = False) -> Optional[timedelta]:
        """Give how long report's machines run, with one pod of it and some of its runs."""
        report = CronJob("shop", "report", schedule, suspended)
        return job_hours(self.cluster([job_pod("a")], [report], runs)).get(REPORT)

    def test_each_run_is_as_long_as_the_longest_and_its_machine_an_hour_more(self) -> None:
        """Runs of 60 and 50 minutes, 7 a week: 7 x 2 h is 14 of the week's 168, a twelfth. In 30 minutes 7 x 1.5."""
        self.assertEqual(self.hours(ended(60), ended(50, days=2)), 14 * HOUR)
        self.assertEqual(self.hours(ended(30)), 10.5 * HOUR)

    def test_a_run_that_goes_on_for_longer_than_those_that_ended_has_no_known_end(self) -> None:
        """An hour into a run the longest is still 1 h, and 7 x 2 is 14. A minute later nobody knows what it takes."""
        self.assertEqual(self.hours(ended(60), going(20)), 14 * HOUR)
        self.assertEqual(self.hours(ended(60), going(60)), 14 * HOUR)
        self.assertIsNone(self.hours(ended(60), going(61)))
        self.assertIsNone(self.hours(ended(60), going(20), going(61)))

    def test_a_run_that_failed_can_make_the_longest_longer_but_doesnt_tell_alone(self) -> None:
        """It may have ended early: of 2 hours beside one of 1 that completed, 7 x 3 is 21."""
        failed = ended(120, days=2, completed=False)
        self.assertEqual(self.hours(ended(60), failed), 21 * HOUR)
        self.assertEqual(self.hours(ended(60), failed, going(120)), 21 * HOUR)
        self.assertIsNone(self.hours(failed))
        self.assertIsNone(self.hours(failed, going(20)))

    def test_a_job_that_fills_the_week_has_none(self) -> None:
        """Every 15 minutes, 5 minutes each: 672 x 65 minutes is 728 hours. Daily and 23 h each: 7 x 24 is all of it."""
        self.assertIsNone(self.hours(ended(5), schedule="*/15 * * * *"))
        self.assertIsNone(self.hours(ended(23 * 60)))
        self.assertEqual(self.hours(ended(23 * 60 - 1)), 7 * (24 * HOUR - timedelta(minutes=1)))

    def test_a_job_whose_hours_arent_known_has_none(self) -> None:
        """No run of it has ended, none is kept, its schedule can't be read, or it is suspended and runs by hand."""
        self.assertIsNone(self.hours(going(20)))
        self.assertIsNone(self.hours())
        self.assertIsNone(self.hours(ended(60), schedule="@every 12h"))
        self.assertIsNone(self.hours(ended(60), suspended=True))
        other = replace(ended(60), name="mail")
        self.assertIsNone(self.hours(other))
        self.assertIsNone(self.hours(replace(ended(60), namespace="site")))

    def test_only_a_job_whose_machines_stood_there_before_its_run_counts(self) -> None:
        """A day before its run they did. A minute less, or one of unknown age, and they may have come for it."""
        began = READ_AT - HOUR
        cases = (
            (began - timedelta(days=1), began, True),
            (began - timedelta(days=1) + timedelta(minutes=1), began, False),
            (None, began, False),
            (began - timedelta(days=1), None, False),
        )
        for created, started, counts in cases:
            with self.subTest(created=created, started=started):
                cluster = self.cluster([job_pod("a", started=started)], [NIGHTLY], [ended(60)])
                read = replace(cluster, nodes=(made("n1", created),))
                self.assertEqual(job_hours(read), {REPORT: 14 * HOUR} if counts else {})

    def test_one_machine_that_came_for_the_run_is_enough(self) -> None:
        """Of report's two pods, one is on a node made two hours before the read, and one on a node the run hasn't."""
        for other in ("n2", "n3"):
            with self.subTest(other):
                cluster = self.cluster([job_pod("a"), job_pod("b", other)], [NIGHTLY], [ended(60)])
                read = replace(cluster, nodes=(made("n1"), made("n2", READ_AT - 2 * HOUR)))
                self.assertEqual(job_hours(read), {})

    def test_a_job_with_no_pod_on_a_node_has_none(self) -> None:
        """Between runs, and while its pod waits for a machine. Nor have a Job with no CronJob, and the platform's."""
        pods: List[List[ApiPod]] = [
            [],
            [job_pod("a", None)],
            [job_pod("a", controller=("Job", "once"))],
            [job_pod("a", controller=("ReplicaSet", "report-1"))],
        ]
        for each in pods:
            with self.subTest(each):
                self.assertEqual(job_hours(self.cluster(each, [NIGHTLY], [ended(60)])), {})
        platform = self.cluster(
            [job_pod("a", namespace="kube-system")],
            [replace(NIGHTLY, namespace="kube-system")],
            [replace(ended(60), namespace="kube-system")],
            owners=(Owned("Job", "kube-system", "report-1", OwnerRef("CronJob", "report")),),
        )
        self.assertEqual(job_hours(platform), {})

    def test_a_pod_that_waits_for_a_machine_changes_nothing(self) -> None:
        """The job's other pod runs, so its hours are known."""
        cluster = self.cluster([job_pod("a"), job_pod("b", None)], [NIGHTLY], [ended(60)])
        self.assertEqual(job_hours(cluster), {REPORT: 14 * HOUR})

    def test_cron_jobs_that_couldnt_be_read_are_named_where_one_runs(self) -> None:
        """With the kind read, or with no pod of a CronJob, there is nothing to name."""
        unread = Schedules((), REASON, (ended(60),))
        cluster = self.cluster([job_pod("a")], [], [])
        self.assertEqual(unread_jobs(cluster), ())
        self.assertEqual(unread_jobs(replace(cluster, schedules=unread)), (f"scheduled jobs: {REASON}",))
        self.assertEqual(job_hours(replace(cluster, schedules=unread)), {})
        others: Sequence[Sequence[ApiPod]] = ((), (api_pod("web", node="n1"),), (job_pod("a", None),))
        for pods in others:
            with self.subTest(pods):
                self.assertEqual(unread_jobs(replace(cluster, pods=tuple(pods), schedules=unread)), ())


class StepTest(unittest.TestCase):
    """ScheduledJobs: what is left when the jobs' machines run for their hours."""

    def job(self, on: str, cpu: int = 3000, job: Workload = REPORT, **changes: Any) -> Pod:
        """Place a job's pod on a machine."""
        source = {key: changes.pop(key) for key in SOURCE if key in changes}
        return placed(api_pod(f"{job.name}-{on}", cpu, GIB, **source), on, workload=job, **changes)

    def web(self, name: str, on: str, cpu: int = 3000, **changes: Any) -> Pod:
        """Place a pod of an app that runs all week on a machine."""
        return placed(api_pod(name, cpu, GIB), on, **changes)

    def step(self, today: ClusterState, hours: Mapping[Workload, timedelta], *again: Step) -> ScheduledJobs:
        """Give the step, with the cluster's own machines to pack onto again, or with other steps."""
        return ScheduledJobs(hours, (), Pipeline(again or [OneBigPool(today.machines)]))

    def run_on(self, today: ClusterState, *again: Step, hours: timedelta = 14 * HOUR) -> ClusterState:
        """Give the state the step leaves when report's machines run for 14 hours of the week, unless hours say else."""
        return self.step(today, {REPORT: hours}, *again).apply(today)

    def test_the_machine_only_a_job_needs_costs_its_hours(self) -> None:
        """Pods of 3 cores on two machines of $146. Report's runs 14 of 168 hours, at 146 / 12 = 12.17: $292 to $158.

        The other pod is then on the first of the two, which are alike.
        """
        today = state([pool()], [machine("m1"), machine("m2")], [self.job("m1"), self.web("a", "m2")])
        step = self.step(today, {REPORT: 14 * HOUR})
        left = step.apply(today)
        self.assertEqual((month(today), month(left)), (292, 158))
        self.assertEqual(where(left), {"report-m1": "job/shop/report/m1", "a": "m1"})
        self.assertEqual(names(left), ["job/shop/report/m1", "m1"])
        self.assertEqual([pod.stays for pod in left.pods], [None, "its machine runs for its job alone"])
        (row,), _ = fleet_rows(CLUSTER, today, Pipeline([]), [step], [])
        self.assertEqual(
            [(item.kind, item.name, item.place.namespace, item.change, item.dollars) for item in row.items],
            [(Kind.WORKLOAD, "report", "shop", "14 of 168 hours a week", 134)],
        )

    def test_its_copy_is_the_machine_for_its_hours_and_takes_no_other_pod(self) -> None:
        """At a twelfth: a price of 0.24 and a fee of 0.12 an hour, a disk of $24 that would be $12 on gp3.

        It is a machine of its own, so nothing sets it apart that does the job's machine.
        """
        rate = Rate(0.24, 0.12, 24.0, spot=0.06, uncounted=(1, 4), cheaper_disk=12.0)
        found = machine("m1", "zone-2", rate=rate, system=True, attach={"disk": 4}, hold=Hold.TENANCY)
        today = state([pool()], [found, machine("m2", system=True)], [self.job("m1"), self.web("a", "m2")])
        (copy, _) = self.run_on(today).machines
        name = "job/shop/report/m1"
        twelfth = Rate(0.24 / 12, 0.12 / 12, 2.0, spot=None, uncounted=(1, 4), cheaper_disk=1.0)
        expected = replace(found, name=name, pool=JOBS_POOL, system=False, open=False, rate=copy.rate, hold=None)
        self.assertEqual(copy, replace(expected, labels={**found.labels, HOSTNAME: name}))
        assert copy.rate is not None
        self.assertEqual((copy.rate.uncounted, copy.rate.spot), (twelfth.uncounted, None))
        self.assertAlmostEqual(copy.rate.month, twelfth.month)
        self.assertAlmostEqual(copy.rate.cheaper_disk or 0, 1.0)

    def test_its_hours_are_named_rounded_up(self) -> None:
        """Seven runs of 30 minutes and an hour are 10.5 hours."""
        today = state([pool()], [machine("m1"), machine("m2")], [self.job("m1"), self.web("a", "m2")])
        step = self.step(today, {REPORT: 10.5 * HOUR})
        self.assertEqual(step.changed(today, step.apply(today))[REPORT].change, "11 of 168 hours a week")

    def test_a_job_that_shares_its_machine_with_an_app_stays(self) -> None:
        """Report's core and web's 3 on one machine: it stays for web, so $146 + 12 is more, and nothing changes."""
        today = state([pool()], [machine("m1")], [self.job("m1", 1000), self.web("a", "m1")])
        self.assertIs(self.run_on(today), today)

    def test_the_others_move_together_when_the_job_leaves_them_room(self) -> None:
        """Web's 2 cores and report's 1 on each of two machines: without report's, one holds both: $292 to 146 + 24."""
        pods = [self.job("m1", 1000), self.job("m2", 1000), self.web("a", "m1", 2000), self.web("b", "m2", 2000)]
        today = state([pool()], [machine("m1"), machine("m2")], pods)
        step = self.step(today, {REPORT: 14 * HOUR})
        left = step.apply(today)
        self.assertEqual((month(today), month(left)), (292, 170))
        self.assertEqual(where(left)["report-m2"], "job/shop/report/m2")
        self.assertEqual(step.changed(today, left)[REPORT].freed, Freed(2000, 2 * GIB))

    def test_jobs_that_hold_a_machine_together_go_together(self) -> None:
        """Report and mail ask 2 cores each on one machine: neither alone frees it, both do: $146 to 12.17 + 12.17."""
        today = state([pool()], [machine("m1")], [self.job("m1", 2000), self.job("m1", 2000, MAIL)])
        step = self.step(today, {REPORT: 14 * HOUR, MAIL: 14 * HOUR})
        left = step.apply(today)
        self.assertEqual(
            (month(today), month(left), names(left)), (146, 24, ["job/shop/mail/m1", "job/shop/report/m1"])
        )
        half = Freed(2000, GIB)
        self.assertEqual(
            step.changed(today, left),
            {job: Changed(Kind.WORKLOAD, "14 of 168 hours a week", half) for job in (MAIL, REPORT)},
        )

    def test_a_job_that_frees_no_more_than_it_costs_goes_back(self) -> None:
        """Mail's core is beside web on m2, which stays for web: mail's copy would add $12.17.

        Report's copy frees m1 and sync's m3: 146 + 2 x 12.17.
        """
        sync = Workload("CronJob", "shop", "sync")
        pods = [self.job("m1"), self.job("m2", 1000, MAIL), self.job("m3", job=sync), self.web("a", "m2")]
        today = state([pool()], [machine("m1"), machine("m2"), machine("m3")], pods)
        step = self.step(today, {job: 14 * HOUR for job in (REPORT, MAIL, sync)})
        left = step.apply(today)
        self.assertEqual(month(left), 170)
        apart = {"report-m1": "job/shop/report/m1", "sync-m3": "job/shop/sync/m3"}
        self.assertEqual(where(left), {**apart, "mail-m2": "m1", "a": "m1"})
        self.assertEqual(list(step.changed(today, left)), [REPORT, sync])

    def test_a_job_that_frees_just_what_it_costs_goes_back(self) -> None:
        """Mail's copies of two machines cost half of $182.50 each, and free one of them for 182.50: web's 2 x 2 cores.

        Report's machine costs a quarter.
        """
        mail = [self.job(name, 1000, MAIL) for name in ("m2", "m3")]
        pods = [self.job("m1"), *mail, self.web("a", "m2", 2000), self.web("b", "m3", 2000)]
        today = state([pool()], [machine(name, hourly=0.25) for name in ("m1", "m2", "m3")], pods)
        step = self.step(today, {REPORT: 42 * HOUR, MAIL: 84 * HOUR})
        left = step.apply(today)
        self.assertEqual(list(step.changed(today, left)), [REPORT])
        self.assertEqual(names(left), ["job/shop/report/m1", "m1", "m2"])

    def test_a_job_is_kept_by_what_the_settled_cluster_costs(self) -> None:
        """Seven machines of $146, $36.50 on spot, where 20% is two: 5 x 146 + 73 = $803. Two jobs could go apart.

        Report's 14 hours: 4 x 146 = 584, 73 and 12 is $669. With mail's 84 too, 73, only one of the five left is on
        spot: 584, 37 and 85 is $706. So mail stays, though before spot its copy costs 73 and frees 146.
        """
        machines = [machine(f"m{number}", rate=Rate(0.2, spot=0.05)) for number in range(1, 8)]
        apps = (self.web(f"w{number}", f"m{number}") for number in range(3, 8))
        today = state([pool()], machines, [self.job("m1"), self.job("m2", job=MAIL), *apps])
        settles = Pipeline([OneBigPool(machines)], [Spot()])
        step = ScheduledJobs({REPORT: 14 * HOUR, MAIL: 84 * HOUR}, (), settles)
        left = step.apply(today)
        self.assertEqual((month(Spot().apply(today)), month(Spot().apply(left))), (803, 669))
        self.assertEqual(list(step.changed(today, left)), [REPORT])

    def test_what_packing_alone_saves_is_no_jobs(self) -> None:
        """Web's core on each of two machines fits one: $292 to 146. Report's beside it frees none, at 0.9 x 146."""
        pods = [self.job("m1", 1000), self.web("a", "m1", 1000), self.web("b", "m2", 1000)]
        today = state([pool()], [machine("m1"), machine("m2")], pods)
        self.assertEqual(month(OneBigPool(today.machines).apply(today)), 146)
        self.assertIs(self.run_on(today, hours=0.9 * 168 * HOUR), today)

    def test_jobs_that_cost_more_apart_stay(self) -> None:
        """Report and mail share m1 at 0.7 of the week each: 2 x 102.20 is more than 146, and one of them frees none."""
        today = state([pool()], [machine("m1")], [self.job("m1", 2000), self.job("m1", 2000, MAIL)])
        hours = {REPORT: 0.7 * 168 * HOUR, MAIL: 0.7 * 168 * HOUR}
        self.assertIs(self.step(today, hours).apply(today), today)

    def test_the_machines_are_searched_again(self) -> None:
        """Without report's 3 cores, one machine of $146 holds web's 1 and 2, and a T2 of 3 cores costs $73: 73 + 12."""
        pods = [self.job("m1"), self.web("a", "m1", 1000), self.web("b", "m2", 2000)]
        today = state([pool()], [machine("m1"), machine("m2")], pods)
        big_pool, types = OneBigPool(today.machines), cheaper(today, [offer("T2", 0.1, 3)])
        self.assertEqual(month(self.run_on(today, big_pool, types, big_pool)), 85)

    def test_the_search_goes_on_until_it_finds_nothing(self) -> None:
        """Without report's pod on m4, the first search leaves $350.40, and the second 306.60. Its copy costs 12."""
        today = searched_twice(self.job("m4"))
        big_pool, types = OneBigPool(today.machines), cheaper(today, OFFERS)
        self.assertEqual(month(self.run_on(today, big_pool, types, big_pool)), 307 + 12)

    def test_a_gpu_machine_that_only_a_job_needs_costs_its_hours_too(self) -> None:
        """A closed machine at $0.526 an hour, $383.98, costs 32 with report alone. With another app's pod it stays."""
        gpu = machine("g1", pool=GPU, hourly=0.526, open=False)
        agent = placed(api_pod("agent", controller=("DaemonSet", "agent")), "g1", GPU)
        today = state([pool("gpu")], [gpu], [self.job("g1", pool=GPU), agent])
        left = self.run_on(today)
        self.assertEqual((month(today), month(left), names(left)), (384, 32, ["job/shop/report/g1"]))
        shared = replace(today, pods=(*today.pods, self.web("a", "g1", 500, pool=GPU)))
        self.assertIs(self.run_on(shared), shared)

    def test_a_job_on_a_machine_that_is_kept_or_has_no_price_stays(self) -> None:
        """AKS keeps the last System machine, whatever is on it, and a machine with no price saves nothing."""
        for kept in (machine("m1", system=True), machine("m1", hourly=None, open=False)):
            with self.subTest(kept):
                today = state([pool()], [kept], [self.job("m1")])
                self.assertIs(self.run_on(today), today)

    def test_a_pod_that_couldnt_run_on_a_machine_of_its_jobs_own_stays(self) -> None:
        """It has to be beside another pod, asks for its machine by name, stays for a reason, or shares a volume."""
        near = AffinityTerm(LabelSelector({"app": "web"}, ()), (), None, ZONE_LABEL, (), ())
        cases: Dict[str, Dict[str, Any]] = {
            "affinity": {"affinity": (near,)},
            "name": {"node_selector": {HOSTNAME: "m1"}},
            "stays": {"stays": "its volume is bound to its node"},
            "volume": {"volumes": (disk("data"),)},
        }
        for case, changes in cases.items():
            with self.subTest(case):
                pods = [self.job("m1", **changes), self.web("a", "m2", volumes=(disk("data"),))]
                today = state([pool()], [machine("m1"), machine("m2")], pods)
                self.assertIs(self.run_on(today), today)

    def test_a_volume_of_its_own_comes_with_it(self) -> None:
        """Both of report's pods mount it, and no other app's does: they go, 292 to 24."""
        pods = [self.job(name, volumes=(disk("data"),)) for name in ("m1", "m2")]
        machines = [machine(name, attach={"disk.csi.azure.com": 8}) for name in ("m1", "m2")]
        self.assertEqual(month(self.run_on(state([pool()], machines, pods))), 24)

    def test_a_cluster_with_no_pod_of_a_job_stays_as_it_is(self) -> None:
        """Nothing is packed again, though one machine would do, and nothing is settled."""
        today = state([pool()], [machine("m1"), machine("m2")], [self.web("a", "m1", 1000), self.web("b", "m2", 1000)])
        tail = Counted()
        step = ScheduledJobs({REPORT: 14 * HOUR}, (), Pipeline([OneBigPool(today.machines)], [tail]))
        self.assertIs(step.apply(today), today)
        self.assertEqual(tail.runs, 0)

    def test_a_job_adds_no_cost_that_the_run_cant_price(self) -> None:
        """m1's disk has no price and m2's has. Web moves from m2 to m1, so a copy of m1 would be one such disk more."""
        pods = [self.job("m1", 2000), self.web("a", "m1", 1000), self.web("b", "m2", 3000)]
        machines = [machine("m1", rate=Rate(0.1, uncounted=(1, 0))), machine("m2")]
        today = state([pool()], machines, pods)
        self.assertEqual((month(today), self.run_on(today)), (219, today))

    def test_the_tail_takes_its_copy_as_it_is(self) -> None:
        """Four machines, one of them report's. On gp3 disks and spot, the copy has its disk's part and stays regular.

        Each is $146 at 0.2 an hour, $29.20 at 0.04 on spot, with a disk of $24, $12 on gp3. The copy costs 170 / 12 =
        14.17, on gp3 158 / 12 = 13.17. The others are 3 x 170 = 510 today, 3 x 158 = 474 on gp3, and with one on spot
        2 x 158 = 316 and 29.20 + 12 = 41.20.
        """
        rate = Rate(0.2, disk=24.0, spot=0.04, cheaper_disk=12.0)
        machines = [machine(f"m{number}", rate=rate) for number in range(1, 5)]
        pods = [self.job("m1"), *(self.web(f"w{number}", f"m{number}") for number in range(2, 5))]
        left = self.run_on(state([pool()], machines, pods))
        on_gp3 = Gp3Disks().apply(left)
        self.assertEqual((month(left), month(on_gp3)), (510 + 14, 474 + 13))
        self.assertEqual(month(Spot().apply(on_gp3)), 316 + 41 + 13)

    def test_its_copy_is_no_machine_of_the_20_percent(self) -> None:
        """Six machines, one of them report's: five are left, so one goes to spot, and with the copy it would be two."""
        machines = [machine(f"m{number}", rate=Rate(0.2, spot=0.05)) for number in range(1, 7)]
        pods = [self.job("m1"), *(self.web(f"w{number}", f"m{number}") for number in range(2, 7))]
        left = Spot().apply(self.run_on(state([pool()], machines, pods)))
        self.assertEqual(sum(1 for each in left.machines if each.capacity is Capacity.SPOT), 1)

    def test_its_copy_on_spot_is_one_of_the_20_percent(self) -> None:
        """Report alone tolerates its spot machine, and its copy is on spot too: the one of five, so no other goes."""
        spot = machine("m1", rate=Rate(0.05), capacity=Capacity.SPOT, taints=(taint("batch"),))
        machines = [spot, *(machine(f"m{number}", rate=Rate(0.2, spot=0.05)) for number in range(2, 7))]
        job = self.job("m1", tolerations=(Toleration("batch", "Exists", None, None),))
        pods = [job, *(self.web(f"w{number}", f"m{number}") for number in range(2, 7))]
        left = Spot().apply(self.run_on(state([pool()], machines, pods)))
        self.assertEqual(
            [each.name for each in left.machines if each.capacity is Capacity.SPOT], ["job/shop/report/m1"]
        )

    def test_the_row_saves_what_the_settled_fleet_loses(self) -> None:
        """Five machines of $146, $36.50 on spot: today one of five is on it, and without night's one of four.

        Today 4 x 146 = 584, and 37. Night's 4 cores for 14 of 168 hours: 3 x 146 = 438, 37, and 146 / 12 = 12. It saves
        621 - 487 = 134. The second copies of the pods that stay keep their machines, as the pods that fill theirs do.
        """
        night = Workload("CronJob", "shop", "night")
        rate = Rate(0.2, spot=0.05)
        pods = [
            *(self.web(f"web-{number}", "n1", 1000) for number in range(4)),
            *(self.web(f"api-{number}", "n2", 2000) for number in range(2)),
            *(self.web(f"x86-{number}", "n3", 2000, stays="it stays") for number in range(2)),
            self.job("n4", 4000, night),
            *(self.web(f"misc-{number}", "n5", 2000) for number in range(2)),
        ]
        fleet = state([pool()], [machine(f"n{number}", rate=rate) for number in range(1, 6)], pods)
        (row,), _ = fleet_rows(CLUSTER, fleet, Pipeline([]), [self.step(fleet, {night: 14 * HOUR})], [Spot()])
        self.assertEqual(month(Spot().apply(fleet)), 621)
        self.assertEqual([(item.name, item.dollars) for item in row.items], [("night", 134)])


if __name__ == "__main__":
    unittest.main()
