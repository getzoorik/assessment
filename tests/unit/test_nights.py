"""The customer's own step on nights and weekends: what goes off on a cluster, and what is charged for while it is."""

import unittest
from dataclasses import replace
from datetime import timedelta
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from tests.replay.clusters import READ_AT
from tests.unit.fleet import GIB, api_pod, local_volume, machine, placed, pool, state
from tests.unit.test_collect import NO_VOLUMES, snapshot
from tests.unit.test_packed import names, where
from zoorik.cloud.keys import AZURE, PLATFORM_NAMESPACES
from zoorik.environment import Labels
from zoorik.kubectl.api import Namespaces, Schedules, Snapshot
from zoorik.kubectl.objects import ADDON_MODE, CronJob, Namespace, Owned, OwnerRef, PersistentVolumeClaim
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.kubernetes.facts import Facts, Off
from zoorik.kubernetes.manual import Changed, fleet_rows
from zoorik.kubernetes.model import JOBS_POOL, ClusterId, ClusterState, Hold, Machine, Phase, Pod, Rate, Workload
from zoorik.kubernetes.shares import Freed
from zoorik.kubernetes.steps import Pipeline, Step, month
from zoorik.kubernetes.steps.gp3_disks import Gp3Disks
from zoorik.kubernetes.steps.nights import MAY_BE_HELD, TOO_NEW, Nights, Plan, plan
from zoorik.kubernetes.steps.quiet_times import FewerCopies
from zoorik.kubernetes.steps.spot import Spot
from zoorik.pricing.machines import Capacity
from zoorik.savings import Item, Kind, Place, Saving

DAY = timedelta(days=1)
REASON = "listing failed"
CLUSTER = ClusterId(AZURE, "sub-one", "westeurope", "cluster-one")
HERE = Place(AZURE, "sub-one", "westeurope", "cluster-one")
WEB = Workload("ReplicaSet", "shop", "web-5d8f")
SITE = Workload("Deployment", "shop", "site")
DEV = Workload("ReplicaSet", "dev", "web-5d8f")
QA = Workload("ReplicaSet", "qa", "web-5d8f")
ROW = "Non-production off at nights and weekends"
ALONE = "node n1"
PLAIN = Rate(0.2)
SPOT = Rate(0.2, spot=0.05)
WITH_DISK = Rate(0.2, disk=10.0)


def facts(*levels: str, **changes: Any) -> Facts:
    """Make the facts of a cluster that stops whole, and of which levels say whether it is production."""
    labels = Labels(tuple((level,) for level in levels), False)
    return replace(Facts(labels, None, None, 0.0, True, None, Off.STOPPED), **changes)


def running(namespace: str, name: str = "web", days: float = 2, **changes: Any) -> ApiPod:
    """Make a pod that its node took on some days before the read."""
    return api_pod(name, namespace=namespace, node="n1", started=READ_AT - days * DAY, **changes)


def spaces(*names: str, **labelled: Mapping[str, str]) -> Namespaces:
    """Make namespaces with no labels, and others with some."""
    found = [Namespace(name, {}) for name in names]
    return Namespaces((*found, *(Namespace(name, labels) for name, labels in labelled.items())), None)


def cluster(*pods: ApiPod, namespaces: Optional[Namespaces] = None, **kinds: Any) -> Snapshot:
    """Make a cluster of pods and of their namespaces, which have no labels unless others are given."""
    found = spaces(*sorted({pod.namespace for pod in pods})) if namespaces is None else namespaces
    return snapshot([], pods, namespaces=found, **kinds)


def apps(snapshot: Snapshot, facts: Facts) -> Sequence[Workload]:
    """Give the apps that go off on a cluster."""
    return sorted(plan(snapshot, facts, ()).apps, key=lambda app: (app.namespace, app.kind, app.name))


def whole(*pods: ApiPod, facts: Facts, **kinds: Any) -> bool:
    """Tell whether a cluster of pods goes off whole."""
    return plan(cluster(*pods, **kinds), facts, ()).whole


class AppsTest(unittest.TestCase):
    """The apps that go off on a cluster."""

    def test_an_app_goes_off_by_what_its_namespace_says_and_then_its_cluster(self) -> None:
        """Labels say it before the name, and the name before the cluster, or before its subscription's offer."""
        cases: Sequence[Tuple[str, Mapping[str, str], Facts, bool]] = (
            ("dev", {}, facts("one"), True),
            ("shop", {}, facts("one"), False),
            ("shop", {"env": "staging"}, facts("prod"), True),
            ("dev-tools", {"env": "prod"}, facts("dev"), False),
            ("dev", {}, facts("prod"), True),
            ("shop", {}, facts("cluster-qa"), True),
            ("shop", {}, facts("one", "rg-dev"), True),
            ("live", {}, facts("cluster-qa"), False),
            ("shop", {}, facts("one", labels=Labels((("one",),), True)), True),
            ("shop", {"policy.example.dev/include": "true"}, facts("one"), False),
        )
        for name, labels, known, expected in cases:
            with self.subTest(name, labels=labels, facts=known):
                found = cluster(running(name), namespaces=spaces(**{name: labels}))
                self.assertEqual(apps(found, known), [Workload("ReplicaSet", name, "web-5d8f")] if expected else [])

    def test_what_the_platform_runs_stays(self) -> None:
        """Pods of its namespaces and add-ons, and static pods. Payment-system is the customer's own namespace."""
        for name in (*sorted(PLATFORM_NAMESPACES), "payment-system"):
            with self.subTest(name):
                found = apps(cluster(running(name)), facts("dev"))
                self.assertEqual([app.namespace for app in found], [name] if name == "payment-system" else [])
        for pod in (
            running("dev", controller=("Node", "n1")),
            running("dev", labels={ADDON_MODE: "Reconcile"}),
        ):
            with self.subTest(pod):
                self.assertEqual(apps(cluster(pod), facts("dev")), [])

    def test_only_what_a_schedule_sets_to_0_copies_goes_off(self) -> None:
        """A Deployment's pods are a ReplicaSet's, and its are its own. A bare pod, a Job and the rest stay."""
        goes = ("ReplicaSet", "ReplicationController", "Rollout", "StatefulSet")
        stay = ("DaemonSet", "Job", "SomeOperator")
        pods = [running("dev", kind.lower(), controller=(kind, "a")) for kind in (*goes, *stay)]
        owned = Owned("ReplicaSet", "dev", "b", OwnerRef("Deployment", "b-app"))
        of_deployment = running("dev", "deployment", controller=("ReplicaSet", "b"))
        found = cluster(*pods, of_deployment, running("dev", "bare", controller=None), owners=(owned,))
        self.assertEqual(
            apps(found, facts("one")),
            [Workload("Deployment", "dev", "b-app"), *(Workload(kind, "dev", "a") for kind in goes)],
        )

    def test_an_app_whose_volume_would_be_lost_with_its_machine_stays(self) -> None:
        """It is on its node's own disk, or the run can't follow its claim. One pod's is enough for the whole app."""
        local, found = local_volume("pv-local", "n1"), NO_VOLUMES
        claims = (PersistentVolumeClaim("dev", "data", "pv-local"), PersistentVolumeClaim("dev", "waits", None))
        storage = replace(found, claims=claims, volumes=(local,))
        for claim in ("data", "waits", "unknown"):
            with self.subTest(claim):
                pods = [running("dev", "a", claims=(claim,)), running("dev", "b")]
                self.assertEqual(plan(cluster(*pods, storage=storage), facts("one"), ()), Plan(False, frozenset(), ()))
        self.assertEqual(apps(cluster(running("dev", claims=("data",)), running("qa"), storage=storage), facts()), [QA])

    def test_an_app_that_has_to_stay_on_its_machine_goes_off(self) -> None:
        """It loses nothing when it has no copy, such as one with a device claim."""
        self.assertEqual(apps(cluster(running("dev", device_claims=True)), facts("one")), [DEV])

    def test_a_namespace_where_nothing_has_run_for_a_day_stays_and_is_named(self) -> None:
        """A day shows that it was on last night. One pod of one of its apps shows it for all of them."""
        db = Workload("StatefulSet", "dev", "db")
        new = running("dev", "db-0", days=0.5, controller=("StatefulSet", "db"))
        for days, expected in ((1.0, [DEV, db]), (0.99, [])):
            with self.subTest(days):
                found = plan(cluster(running("dev", days=days), new), facts("one"), ())
                self.assertEqual(sorted(found.apps, key=lambda app: app.kind), expected)
                self.assertEqual(found.unread, () if expected else (TOO_NEW,))
        self.assertEqual(apps(cluster(new, running("qa")), facts("one")), [QA])
        on_prod = plan(cluster(new), facts("prod"), ())
        self.assertEqual(on_prod, Plan(False, frozenset(), (TOO_NEW,)))
        waits = cluster(api_pod("web", namespace="dev"))
        self.assertEqual(plan(waits, facts("one"), ()), Plan(False, frozenset(), (TOO_NEW,)))
        self.assertEqual(TOO_NEW, "what has run for less than a day isn't counted: it may be off at nights already")

    def test_a_bare_pod_shows_nothing_of_the_apps_beside_it(self) -> None:
        """It doesn't go off with them, so it would run at nights even when they don't."""
        bare = running("dev", "bare", controller=None)
        self.assertEqual(apps(cluster(bare, running("dev", days=0.5)), facts("one")), [])


class WholeTest(unittest.TestCase):
    """The clusters that go off whole."""

    def test_a_cluster_that_isnt_production_and_whose_apps_arent(self) -> None:
        """By its own name, or by its namespaces' where nothing says anything of it."""
        cases = (
            ("shop", facts("dev"), True),
            ("dev", facts("one"), True),
            ("dev", facts("prod"), False),
            ("shop", facts("one"), False),
            ("live", facts("dev"), False),
        )
        for name, known, expected in cases:
            with self.subTest(name, facts=known):
                self.assertIs(whole(running(name), running("kube-system", "dns"), facts=known), expected)

    def test_every_app_counts(self) -> None:
        """Payment-system, which looks like the platform's, is the customer's; one app in it keeps the cluster on."""
        namespaces = spaces("shop", **{"payment-system": {"env": "prod"}})
        pods = [running("shop"), running("payment-system", "pay")]
        self.assertFalse(whole(*pods, namespaces=namespaces, facts=facts("dev")))
        self.assertEqual(apps(cluster(*pods, namespaces=namespaces), facts("dev")), [WEB])

    def test_every_kind_of_app_goes_with_it(self) -> None:
        """A Job's pods and an operator's too. A pod that nothing would make again would be lost."""
        for kind, expected in (("Job", True), ("SomeOperator", True), (None, False)):
            with self.subTest(kind):
                owner = None if kind is None else (kind, "a")
                self.assertIs(whole(running("dev"), running("dev", "b", controller=owner), facts=facts()), expected)

    def test_daemon_sets_and_the_platforms_pods_decide_nothing(self) -> None:
        """Not in a production namespace either, since they are on each machine for what else runs there."""
        agent = running("prod", "agent", controller=("DaemonSet", "agent"))
        dns = running("kube-system", "dns", controller=None)
        self.assertTrue(whole(running("dev"), agent, dns, facts=facts("one")))

    def test_a_volume_that_would_be_lost_keeps_it_on(self) -> None:
        """Also in a job's pod, which would go with the cluster."""
        for controller in (("ReplicaSet", "web-5d8f"), ("Job", "a")):
            with self.subTest(controller):
                pod = running("dev", "b", controller=controller, claims=("data",))
                self.assertFalse(whole(running("dev"), pod, facts=facts("one")))

    def test_a_cronjob_that_is_production_keeps_it_on(self) -> None:
        """Unless it is suspended. One that isn't production goes with the cluster, as a platform's does."""
        for namespace, suspended, expected in (
            ("prod", False, False),
            ("prod", True, True),
            ("dev", False, True),
            ("kube-system", False, True),
        ):
            with self.subTest(namespace, suspended=suspended):
                job = CronJob(namespace, "report", "0 2 * * *", suspended)
                found = cluster(
                    running("dev"),
                    namespaces=spaces("dev", "prod", "kube-system"),
                    schedules=Schedules((job,), None, ()),
                )
                self.assertEqual(plan(found, facts("one"), ()), Plan(expected, frozenset({DEV}), ()))

    def test_a_cluster_with_no_app_goes_off_when_it_says_it_isnt_production(self) -> None:
        """The platform's pods show that it ran for a day: a static pod, which a node has of its own, doesn't."""
        dns = running("kube-system", "dns")
        static = running("kube-system", "proxy", controller=("Node", "n1"))
        self.assertTrue(whole(dns, facts=facts("dev")))
        self.assertFalse(whole(dns, facts=facts("one")))
        self.assertFalse(whole(running("kube-system", "dns", days=0.5), static, facts=facts("dev")))
        self.assertFalse(whole(facts=facts("dev")))

    def test_a_cluster_that_hasnt_run_for_a_day_stays_and_is_named(self) -> None:
        """A job's pod shows it too. The platform's and the agents' show nothing of the apps."""
        old = [running("kube-system", "dns"), running("dev", "agent", controller=("DaemonSet", "agent"))]
        new = running("dev", "new", days=0.5)
        found = plan(cluster(*old, new), facts("one"), ())
        self.assertEqual(found, Plan(False, frozenset(), (TOO_NEW,)))
        job = running("dev", "job", days=0.5, controller=("Job", "a"))
        self.assertEqual(plan(cluster(*old, job), facts("one"), ()), Plan(False, frozenset(), (TOO_NEW,)))
        job = running("dev", "job", controller=("Job", "a"))
        self.assertTrue(whole(*old, job, facts=facts("one")))

    def test_a_namespace_where_nothing_has_run_for_a_day_keeps_it_on(self) -> None:
        """What turns the dev apps off at night runs in qa: these go off alone. A job of today says nothing of dev."""
        new, job = running("dev", days=0.5), running("dev", "job", days=0.5, controller=("Job", "a"))
        found = plan(cluster(running("qa"), new), facts("one"), ())
        self.assertEqual(found, Plan(False, frozenset({QA}), (TOO_NEW,)))
        self.assertTrue(whole(running("qa"), job, facts=facts("one")))
        self.assertTrue(whole(running("qa"), new, running("dev", "old"), facts=facts("one")))

    def test_only_a_cluster_that_its_cloud_can_turn_off(self) -> None:
        """Of another the apps go off."""
        for off, expected in ((Off.STOPPED, True), (Off.EMPTIED, True), (Off.APPS, False)):
            with self.subTest(off):
                found = plan(cluster(running("dev")), facts("one", off=off), ())
                self.assertEqual(found, Plan(expected, frozenset({DEV}), ()))


class UnreadTest(unittest.TestCase):
    """What couldn't be read that may turn more off, with its exact text."""

    def test_namespaces_that_werent_read_keep_everything_on(self) -> None:
        """Their labels may say that they are production, and so is a CronJob in one of them on a cluster of no app."""
        unread = Namespaces((), REASON)
        text = "namespaces not readable: their apps are counted as production (listing failed)"
        for pod, known in (
            (running("dev"), facts("dev")),
            (running("dev"), facts("prod")),
            (running("kube-system", "dns"), facts("dev")),
        ):
            found = plan(cluster(pod, namespaces=unread), known, ())
            self.assertEqual(found, Plan(False, frozenset(), (text,)))

    def test_tags_that_werent_read_keep_the_cluster_on(self) -> None:
        """They may say that it is production, so only the apps of a namespace that says it isn't go off."""
        known = facts("one", unheard="tags not readable: access denied")
        for name, off, unread in (
            ("dev", frozenset({DEV}), ("tags not readable: access denied",)),
            ("shop", frozenset(), ("tags not readable: access denied",)),
            ("prod", frozenset(), ()),
        ):
            with self.subTest(name):
                self.assertEqual(plan(cluster(running(name)), known, ()), Plan(False, off, unread))
        empty = plan(cluster(running("kube-system", "dns")), known, ())
        self.assertEqual(empty, Plan(False, frozenset(), ("tags not readable: access denied",)))

    def test_volumes_that_werent_read_keep_their_apps_on(self) -> None:
        """Only an app that would go off without its claim is named."""
        storage = replace(NO_VOLUMES, reason="persistentvolumes: access denied")
        text = "apps with a volume stay on: persistentvolumes: access denied"
        for name, claims, unread in (("dev", ("data",), (text,)), ("dev", (), ()), ("prod", ("data",), ())):
            with self.subTest(name, claims=claims):
                found = plan(cluster(running(name, claims=claims), storage=storage), facts("one"), ())
                self.assertEqual(found.unread, unread)

    def test_cronjobs_that_werent_read_keep_the_cluster_on(self) -> None:
        """There may be one in any namespace: only where each isn't production does none matter. The apps go."""
        unread = Schedules((), REASON, ())
        text = "the cluster stays on for its scheduled jobs: listing failed"
        for each, expected in (
            (("dev", "qa"), Plan(True, frozenset({DEV}), ())),
            (("dev", "kube-system"), Plan(True, frozenset({DEV}), ())),
            (("dev", "shop"), Plan(False, frozenset({DEV}), (text,))),
        ):
            with self.subTest(each):
                found = cluster(running("dev"), namespaces=spaces(*each), schedules=unread)
                self.assertEqual(plan(found, facts("one"), ()), expected)
        kept = cluster(running("dev"), namespaces=spaces("dev", "shop"), schedules=unread)
        self.assertEqual(plan(kept, facts("one", off=Off.APPS), ()).unread, ())

    def test_machines_that_may_be_held_are_named_where_something_goes_off(self) -> None:
        """Of a reservation or a host the run knows that it is charged for."""
        self.assertEqual(
            MAY_BE_HELD, "some machines stay on, since they may be on reserved capacity or a dedicated host"
        )
        for hold, name, unread in (
            (Hold.UNKNOWN, "dev", (MAY_BE_HELD,)),
            (Hold.UNKNOWN, "shop", ()),
            (Hold.RESERVATION, "dev", ()),
            (Hold.HOST, "dev", ()),
            (None, "dev", ()),
        ):
            with self.subTest(hold, name=name):
                found = plan(cluster(running(name)), facts("one"), [machine("n1", hold=hold)])
                self.assertEqual(found.unread, unread)
        held = [machine("n1", hold=Hold.UNKNOWN)]
        for controller, known in ((("Job", "a"), facts("one")), (("StatefulSet", "db"), facts("prod"))):
            with self.subTest(controller):
                found = plan(cluster(running("dev", controller=controller)), known, held)
                self.assertEqual(found.unread, (MAY_BE_HELD,))


def four(rate: Rate = PLAIN, **changes: Any) -> ClusterState:
    """Make a cluster of four machines at a rate, each with a copy of site, whose 3 cores fill it."""
    nodes = [machine(f"n{number}", rate=rate, **changes) for number in range(1, 5)]
    pods = [placed(api_pod(f"site-{node.name}", 3000, GIB), node.name, workload=SITE) for node in nodes]
    return state([pool()], nodes, pods)


class WholeStepTest(unittest.TestCase):
    """A cluster that goes off whole."""

    def row(self, today: ClusterState, off: Off, *tail: Step) -> Saving:
        """Give the row of a cluster that is turned off in a way."""
        step = Nights("cluster-one", off, Plan(True, frozenset({WEB}), ("not read",)))
        (row,), _ = fleet_rows(CLUSTER, today, Pipeline([]), [step], tail)
        return row

    def saved(self, today: ClusterState, off: Off, *tail: Step) -> int:
        """Give what the row of a cluster that is turned off in a way saves."""
        return self.row(today, off, *tail).month

    def test_a_cluster_with_no_machines_for_108_hours_pays_for_60(self) -> None:
        """4 x 146 = $584 is 584 x 60 / 168 = 208.57, so $209: $375 less."""
        item = Item(Kind.CLUSTER, "cluster-one", HERE, "no machines 108 of 168 hours", 375)
        expected = Saving(
            ROW,
            "nobody uses them outside 12 hours on weekdays",
            "Set a start and stop schedule: 12 hours, Monday to Friday.",
            (item,),
            ("not read",),
        )
        self.assertEqual(self.row(four(), Off.EMPTIED), expected)

    def test_a_stopped_cluster_pays_for_its_disks_all_week(self) -> None:
        """4 x (146 + 10) = $624. 60 hours of 624 and 108 of 40 are 222.86 + 25.71 = 248.57, so $249: $375 less.

        A fee goes with its machine: 4 x 146 = $584 of which half is a fee is 209 again.
        """
        (item,) = self.row(four(WITH_DISK), Off.STOPPED).items
        self.assertEqual((item.change, item.dollars), ("stopped 108 of 168 hours", 375))
        self.assertEqual(self.saved(four(Rate(0.1, fee=0.1)), Off.STOPPED), 375)
        self.assertEqual(self.saved(four(WITH_DISK), Off.EMPTIED), 624 - 223)

    def test_a_disk_that_is_moved_to_gp3_is_moved_in_every_hour(self) -> None:
        """4 x (146 + 8) = $616. 60 hours of 616 and 108 of 32 are 220 + 20.57 = 240.57, so $241: $375 less."""
        self.assertEqual(self.saved(four(Rate(0.2, disk=10.0, cheaper_disk=8.0)), Off.STOPPED, Gp3Disks()), 375)

    def test_spot_and_the_schedule_count_one_dollar_once(self) -> None:
        """One machine of the four is on spot at 0.05, $36.50: 3 x 146 = $438 and 37 are $475.

        At 60 of 168 hours, 156.43 and 13.04: 156 + 13 = $169. Stopped or with no machines, that is $306 less.
        """
        for off in (Off.STOPPED, Off.EMPTIED):
            with self.subTest(off):
                self.assertEqual(self.saved(four(SPOT), off, Spot()), 306)

    def test_quiet_times_are_in_the_hours_it_is_off(self) -> None:
        """Four copies of site on 4 machines: at 84 hours of 2, 3 x 146 = $438. Off, they save no more: 438 - 209.

        With disks, 3 x 156 = $468, and the four that are stopped keep theirs: 468 - 249.
        """
        self.assertEqual(self.saved(four(), Off.EMPTIED, FewerCopies({})), 229)
        self.assertEqual(self.saved(four(WITH_DISK), Off.STOPPED, FewerCopies({})), 219)

    def test_a_machine_that_is_charged_for_all_the_same_stays(self) -> None:
        """One of the four: 146 + 438 x 60 / 168 = 156.43. Both are one line: $302.43, so $302 of $584, $282 less.

        One on dedicated hardware is charged for while it runs: 584 x 60 / 168 = $208.57, 375 less.
        """
        for hold, saved in (
            (Hold.RESERVATION, 282),
            (Hold.HOST, 282),
            (Hold.UNKNOWN, 282),
            (Hold.TENANCY, 375),
        ):
            for off in (Off.STOPPED, Off.EMPTIED):
                with self.subTest(hold, off=off):
                    today = four()
                    (first, *others) = today.machines
                    held = replace(today, machines=(replace(first, hold=hold), *others))
                    self.assertEqual(self.saved(held, off), saved)

    def test_a_job_keeps_the_hours_it_has(self) -> None:
        """Report's machine costs 14 of 168 hours, $12.17, whether the cluster is on or off: 12 + 209 is 375 less."""
        job = machine("job/shop/report/n9", pool=JOBS_POOL, hourly=0.2 / 12, open=False)
        today = four()
        for off in (Off.STOPPED, Off.EMPTIED):
            with self.subTest(off):
                self.assertEqual(self.saved(replace(today, machines=(*today.machines, job)), off), 375)

    def test_a_machine_in_no_group_is_stopped(self) -> None:
        """Nothing makes it again, so its disk of $10 stays: 60 hours of 156 and 108 of 10 are $62.14, 94 less.

        One on spot that runs alone can't be stopped for a schedule, so it stays.
        """
        for capacity, expected in ((Capacity.REGULAR, 94), (Capacity.SPOT, 0)):
            with self.subTest(capacity):
                alone = machine("n1", pool=ALONE, rate=WITH_DISK, capacity=capacity)
                today = state([pool("n1", "node")], [alone], [])
                self.assertEqual(self.saved(today, Off.EMPTIED), expected)

    def test_a_spot_machine_of_a_pool_goes(self) -> None:
        """Its pool is scaled: 584 is 209."""
        self.assertEqual(self.saved(four(capacity=Capacity.SPOT), Off.EMPTIED), 375)
        self.assertEqual(self.saved(four(capacity=Capacity.SPOT), Off.STOPPED), 375)

    def test_a_machine_with_no_price_stays_one(self) -> None:
        """It isn't counted in today's cost, nor in what is left of it."""
        today = four()
        unpriced = machine("n9", pool="node pool gpu", hourly=None)
        for off in (Off.STOPPED, Off.EMPTIED):
            with self.subTest(off):
                self.assertEqual(self.saved(replace(today, machines=(*today.machines, unpriced)), off), 375)


class AppsStepTest(unittest.TestCase):
    """A cluster of which apps go off."""

    def step(self, *found: Workload) -> Nights:
        """Give the step that turns apps off on a cluster that can't go off whole."""
        return Nights("cluster-one", Off.STOPPED, Plan(False, frozenset(found), ()))

    def off(self, name: str, on: str, app: Workload = DEV, cpu: int = 3000, **changes: Any) -> Pod:
        """Place a pod of an app that isn't production on a machine."""
        return placed(api_pod(name, cpu, GIB, namespace=app.namespace), on, workload=app, **changes)

    def two(self, *more: Machine) -> ClusterState:
        """Make a cluster with web's 3 cores on one machine and dev's on another, and with more machines."""
        pods = [placed(api_pod("web", 3000, GIB), "n1"), self.off("dev", "n2")]
        return state([pool()], [machine("n1"), machine("n2"), *more], pods)

    def rows(self, today: ClusterState, *found: Workload) -> List[Tuple[Kind, str, Place, str, float]]:
        """Give the items of the row of a cluster of which apps go off."""
        (row,), _ = fleet_rows(CLUSTER, today, Pipeline([]), [self.step(*found)], [])
        return [(item.kind, item.name, item.place, item.change, item.dollars) for item in row.items]

    def test_the_pods_left_need_fewer_machines(self) -> None:
        """Two machines of $146 for 60 hours and one for 108: 292 x 60 / 168 + 146 x 108 / 168 = 198.14: $94 less."""
        today = self.two()
        left = self.step(DEV).apply(today)
        self.assertEqual((month(today), month(left)), (292, 198))
        self.assertEqual((names(left), where(left)), (["n1", "n2"], where(today)))
        (off,) = left.phases
        self.assertEqual(off.hours, 108)
        self.assertEqual([each.name for each in off.machines], ["n1"])
        self.assertEqual([pod.key for pod in off.pods], ["shop/web"])
        place = replace(HERE, namespace="dev")
        item = (Kind.NAMESPACE, "dev", place, "apps off 108 of 168 hours", 94)
        self.assertEqual(self.rows(today, DEV), [item])

    def test_the_pods_left_may_move_to_the_machine_of_those_that_go(self) -> None:
        """Dev's machine stays for web, and dev frees web's own."""
        pods = [self.off("dev", "n1"), placed(api_pod("web", 3000, GIB), "n2")]
        today = state([pool()], [machine("n1"), machine("n2")], pods)
        (off,) = self.step(DEV).apply(today).phases
        self.assertEqual([(pod.key, pod.node) for pod in off.pods], [("shop/web", "n1")])
        self.assertEqual([each[1:2] + each[4:] for each in self.rows(today, DEV)], [("dev", 94)])

    def test_the_saving_is_split_by_what_each_namespace_asks(self) -> None:
        """Dev's two apps free 2 cores of a machine's 4 and qa's one 1, at 1 GiB each.

        Dev frees 2 of 3 cores and 2 of 3 GiB: two thirds of $94 is 62.67, and qa's third 31.33: $63 and $31.
        """
        db = Workload("StatefulSet", "dev", "db")
        pods = [self.off("a", "n2", DEV, 1000), self.off("b", "n2", db, 1000), self.off("c", "n2", QA, 1000)]
        today = state([pool()], [machine("n1"), machine("n2")], [placed(api_pod("web", 3000, GIB), "n1"), *pods])
        left = self.step(DEV, db, QA).apply(today)
        self.assertEqual(month(left), 198)
        text = "apps off 108 of 168 hours"
        self.assertEqual(
            self.step(DEV, db, QA).changed(today, left),
            {
                Workload("Namespace", "dev", "dev"): Changed(Kind.NAMESPACE, text, Freed(2000, 2 * GIB)),
                Workload("Namespace", "qa", "qa"): Changed(Kind.NAMESPACE, text, Freed(1000, GIB)),
            },
        )
        found = [(name, dollars) for _, name, _, _, dollars in self.rows(today, DEV, db, QA)]
        self.assertEqual(found, [("dev", 63), ("qa", 31)])

    def test_apps_that_free_no_machine_save_nothing(self) -> None:
        """Dev's core is beside web, which keeps the machine."""
        today = state([pool()], [machine("n1")], [placed(api_pod("web", 2000), "n1"), self.off("dev", "n1", cpu=1000)])
        self.assertEqual(self.rows(today, DEV), [])

    def test_a_cluster_with_no_pod_of_them_stays_as_it_is(self) -> None:
        """Its apps have all moved to a step before, or run no copy."""
        today = self.two()
        self.assertIs(self.step(QA).apply(today), today)

    def test_the_cluster_keeps_one_system_machine_and_the_machine_of_a_pod_that_stays(self) -> None:
        """Every app on it is off, and a pod that nothing recreates is still there."""
        pods = [self.off("a", "n1"), self.off("b", "n2"), self.off("c", "n3")]
        bare = placed(api_pod("bare", 100, controller=None), "n3", stays="nothing would recreate it")
        nodes = [machine("n1", system=True), machine("n2", system=True), machine("n3")]
        (off,) = self.step(DEV).apply(state([pool()], nodes, [*pods, bare])).phases
        self.assertEqual([each.name for each in off.machines], ["n1", "n3"])

    def test_a_closed_machine_goes_with_its_own_apps(self) -> None:
        """A GPU machine of $0.526 an hour, $383.98, runs only dev's: at 60 hours $137.14, $247 less.

        Beside an app that stays on, it stays, and dev's app frees nothing of it.
        """
        gpu = machine("g1", pool="node pool gpu", hourly=0.526, open=False)
        today = state([pool("gpu")], [gpu], [self.off("dev", "g1", pool="node pool gpu")])
        self.assertEqual([each[1:2] + each[4:] for each in self.rows(today, DEV)], [("dev", 247)])
        web = placed(api_pod("web", 100), "g1", "node pool gpu")
        shared = replace(today, pods=(*today.pods, web))
        self.assertEqual(self.rows(shared, DEV), [])
        step = self.step(DEV)
        self.assertEqual(step.changed(shared, step.apply(shared)), {})

    def test_a_machine_that_may_be_charged_for_all_the_same_stays_with_no_pod(self) -> None:
        """Dev's going saves nothing that is known."""
        today = self.two()
        held = replace(today, machines=(today.machines[0], replace(today.machines[1], hold=Hold.UNKNOWN)))
        both = replace(today, machines=tuple(replace(each, hold=Hold.UNKNOWN) for each in today.machines))
        for each in (held, both):
            (off,) = self.step(DEV).apply(each).phases
            self.assertEqual([(left.name, left.open) for left in off.machines], [("n1", True), ("n2", False)])
            self.assertEqual(self.rows(each, DEV), [])

    def test_a_machine_that_is_charged_for_all_the_same_takes_the_pods_that_stay(self) -> None:
        """Dev's is, so web moves there and its own goes: 146 + 146 x 60 / 168 is 198.14, 94 less. Both are: nothing."""
        for hold in (Hold.RESERVATION, Hold.HOST):
            with self.subTest(hold):
                today = self.two()
                held = replace(today, machines=(today.machines[0], replace(today.machines[1], hold=hold)))
                (off,) = self.step(DEV).apply(held).phases
                self.assertEqual([(each.name, each.open) for each in off.machines], [("n2", True)])
                self.assertEqual([each[1:2] + each[4:] for each in self.rows(held, DEV)], [("dev", 94)])
                both = replace(today, machines=tuple(replace(each, hold=hold) for each in today.machines))
                self.assertEqual(self.rows(both, DEV), [])

    def test_a_job_keeps_the_hours_it_has(self) -> None:
        """Dev's job has a machine of its own for part of the week, whatever goes off."""
        job = Workload("CronJob", "dev", "report")
        today = self.two(machine("job/dev/report/n9", pool=JOBS_POOL, hourly=0.2 / 12, open=False))
        pod = self.off("report", "job/dev/report/n9", job, pool=JOBS_POOL)
        (off,) = self.step(DEV, job).apply(replace(today, pods=(*today.pods, pod))).phases
        self.assertEqual([each.name for each in off.machines], ["n1", "job/dev/report/n9"])

    def test_quiet_times_are_in_the_hours_they_are_off(self) -> None:
        """Site and dev's api run four copies each, on 8 machines: $1,168. At 84 hours of 2 copies each, that is $876.

        Off, 8 machines for 60 hours, site's 4 for 24 and 2 for 84: 417.14 + 83.43 + 146 = 646.57, so $647.
        """
        api = Workload("Deployment", "dev", "api")
        nodes = [machine(f"n{number}") for number in range(1, 9)]
        site = [placed(api_pod(f"site-{each}", 3000, GIB), f"n{each}", workload=SITE) for each in range(1, 5)]
        today = state([pool()], nodes, [*site, *(self.off(f"api-{each}", f"n{each}", api) for each in range(5, 9))])
        (row,), _ = fleet_rows(CLUSTER, today, Pipeline([]), [self.step(api)], [FewerCopies({})])
        self.assertEqual(row.month, 876 - 647)
        left = FewerCopies({}).apply(self.step(api).apply(today))
        self.assertEqual([each.hours for each in left.times()], [60, 24, 84])

    def test_a_machine_on_spot_is_so_in_every_hour(self) -> None:
        """Each machine is on spot at 0.05 of 0.2. 20% of 2 is 1, and web's machine is worth the most: it runs all week.

        Before, 146 + 36.50 is 182.50, two lines: 146 + 37 = $183. Off, web's 36.50 all week and dev's 146 for 60 hours,
        52.14: 37 + 52 = $89, so $94 less.
        """
        today = self.two()
        rated = replace(today, machines=tuple(replace(each, rate=SPOT) for each in today.machines))
        (row,), _ = fleet_rows(CLUSTER, rated, Pipeline([]), [self.step(DEV)], [Spot()])
        self.assertEqual(row.month, 94)

    def test_a_cluster_that_goes_off_whole_turns_no_app_off_alone(self) -> None:
        """The off hours have none of its pods."""
        plan = Plan(True, frozenset({DEV}), ())
        (off,) = Nights("cluster-one", Off.EMPTIED, plan).apply(self.two()).phases
        self.assertEqual(off, Phase(108, (), ()))

    def test_one_that_its_cloud_cant_turn_off_turns_its_apps_off(self) -> None:
        """Node auto-provisioning removes the machines that they leave."""
        found: Dict[Off, int] = {}
        for off in Off:
            left = Nights("cluster-one", off, Plan(False, frozenset({DEV}), ())).apply(self.two())
            found[off] = month(left)
        self.assertEqual(found, {Off.STOPPED: 198, Off.EMPTIED: 198, Off.APPS: 198})
