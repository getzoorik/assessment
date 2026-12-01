"""The customer's own step on broken apps: which pods and apps are broken, and what their pods' going saves."""

import unittest
from dataclasses import replace
from datetime import timedelta
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from tests.replay.clusters import READ_AT
from tests.unit.fleet import GIB, api_pod, machine, placed, pool, state
from tests.unit.test_collect import node, snapshot
from tests.unit.test_packed import names, where
from tests.unit.test_part_search import cheaper, offer
from zoorik.cloud.keys import AZURE, PLATFORM_NAMESPACES
from zoorik.kubectl.objects import ADDON_MODE, Owned, OwnerRef, Waiting
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.kubernetes.manual import Changed, fleet_rows
from zoorik.kubernetes.model import ClusterId, ClusterState, Hold, Machine, Pod, Workload
from zoorik.kubernetes.shares import Freed
from zoorik.kubernetes.steps import Pipeline, Step, month
from zoorik.kubernetes.steps.broken_apps import CANT_START, BrokenApps, broken_apps, faults
from zoorik.kubernetes.steps.packed import OneBigPool
from zoorik.savings import Item, Kind, Place, Saving

LOOP = "CrashLoopBackOff"
PULL = "ImagePullBackOff"
GPU = "node pool gpu"
CLUSTER = ClusterId(AZURE, "sub-one", "westeurope", "cluster-one")
OLD = Workload("StatefulSet", "shop", "old")
OLD_PODS = "1 pod in CrashLoopBackOff"
DAY = timedelta(days=1)
OFFERS = (offer("T4", 0.16, 4, 8), offer("T2", 0.1, 2, 8))


def waits(name: str, minutes: int, *containers: Waiting, **changes: Any) -> ApiPod:
    """Make a pod that its node took on some minutes before the read, with the containers of it that wait."""
    return api_pod(name, started=READ_AT - timedelta(minutes=minutes), waiting=containers, **changes)


def crashing(name: str, **changes: Any) -> ApiPod:
    """Make a pod of 120 minutes whose container crashed 16 times: every 7.5 minutes."""
    return waits(name, 120, Waiting(LOOP, 16), **changes)


def found(*pods: ApiPod, owners: Sequence[Owned] = (), made: Optional[timedelta] = None) -> Mapping[Workload, str]:
    """Give the broken apps of a cluster of pods, whose node n1 was made some time before the read, or isn't read."""
    nodes = [] if made is None else [replace(node("n1", {}), created=READ_AT - made)]
    return broken_apps(snapshot(nodes, pods, owners=tuple(owners)))


def searched_twice(pod: Pod) -> ClusterState:
    """Make a cluster where a second search among OFFERS saves more, with a pod on a machine m4 of its own.

    The first leaves a and b, c, and d on three T4s: 3 x 116.80. The second puts a beside c, and b on a T2 at $73.
    """
    web = (("a", "m3", 1, 1), ("b", "m1", 2, 6), ("c", "m2", 3, 4), ("d", "m3", 3, 2))
    pods = [placed(api_pod(name, cores * 1000, gib * GIB), on) for name, on, cores, gib in web]
    return state([pool()], [machine(f"m{number}") for number in range(1, 5)], [*pods, pod])


class FaultsTest(unittest.TestCase):
    """faults: what makes one pod broken."""

    def test_a_container_that_crashes_every_ten_minutes_breaks_its_pod(self) -> None:
        """Ten minutes a restart cover 160 of 120 minutes after 16, 120 after 12, 110 after 11, and 2,000 of 7,200."""
        cases = {(120, 16): True, (120, 12): True, (120, 11): False, (7200, 200): False, (7200, 720): True}
        for (minutes, restarts), expected in cases.items():
            with self.subTest(minutes=minutes, restarts=restarts):
                self.assertIs(bool(faults(waits("a", minutes, Waiting(LOOP, restarts)), READ_AT)), expected)

    def test_a_container_that_cant_start_breaks_its_pod_and_one_that_started_once_does_not(self) -> None:
        """Each of the six reasons does after an hour, with no restart; any other way to wait doesn't."""
        self.assertEqual(len(CANT_START), 6)
        for reason in CANT_START:
            with self.subTest(reason):
                self.assertEqual(faults(waits("a", 60, Waiting(reason, 0)), READ_AT), {reason})
                self.assertEqual(faults(waits("a", 60, Waiting(reason, 1)), READ_AT), frozenset())
        for reason in ("ContainerCreating", "PodInitializing", ""):
            with self.subTest(reason):
                self.assertEqual(faults(waits("a", 60, Waiting(reason, 0)), READ_AT), frozenset())
                self.assertEqual(faults(waits("a", 60, Waiting(reason, 30)), READ_AT), frozenset())

    def test_a_pod_younger_than_an_hour_is_not_broken(self) -> None:
        """At 60 minutes it is, at 59 it isn't, and one that no node has had yet has no age."""
        for container in (Waiting(LOOP, 30), Waiting(PULL, 0)):
            with self.subTest(container.reason):
                self.assertEqual(faults(waits("a", 60, container), READ_AT), {container.reason})
                self.assertEqual(faults(waits("a", 59, container), READ_AT), frozenset())
                self.assertEqual(faults(api_pod("a", waiting=(container,)), READ_AT), frozenset())

    def test_one_container_is_enough_and_each_fault_is_named(self) -> None:
        """Of three containers that wait, two break the pod."""
        pod = waits("a", 120, Waiting(LOOP, 11), Waiting(LOOP, 12), Waiting(PULL, 0))
        self.assertEqual(faults(pod, READ_AT), {LOOP, PULL})


class BrokenAppsTest(unittest.TestCase):
    """broken_apps: which apps are broken."""

    def test_an_app_is_broken_when_every_pod_of_it_is(self) -> None:
        """Three crashing pods are; two beside one that runs, or that no node has yet, aren't."""
        pods = [crashing(f"old-{index}", controller=("StatefulSet", "old")) for index in range(3)]
        self.assertEqual(found(*pods), {OLD: "3 pods in CrashLoopBackOff"})
        others = (
            waits("old-3", 120, controller=("StatefulSet", "old")),
            api_pod("old-3", controller=("StatefulSet", "old")),
        )
        for other in others:
            with self.subTest(other.started):
                self.assertEqual(found(*pods, other), {})

    def test_its_pods_are_those_of_the_controller_above(self) -> None:
        """A new ReplicaSet of api can't start, and the old one runs: api isn't broken. A CronJob's pods are its own."""
        owners = [
            Owned("ReplicaSet", "shop", "api-1", OwnerRef("Deployment", "api")),
            Owned("ReplicaSet", "shop", "api-2", OwnerRef("Deployment", "api")),
            Owned("Job", "shop", "report-1", OwnerRef("CronJob", "report")),
        ]
        new = waits("api-2-a", 120, Waiting(PULL, 0), controller=("ReplicaSet", "api-2"))
        old = waits("api-1-a", 7200, controller=("ReplicaSet", "api-1"))
        report = crashing("report-1-a", controller=("Job", "report-1"), node="n1")
        self.assertEqual(
            found(new, old, report, owners=owners, made=DAY),
            {Workload("CronJob", "shop", "report"): OLD_PODS},
        )
        self.assertIn(Workload("Deployment", "shop", "api"), found(new, owners=owners))

    def test_a_pod_that_nothing_recreates_is_an_app_of_its_own(self) -> None:
        """Beside a healthy one, a crashing bare pod is broken; each of its faults is in what is wrong with it."""
        pod = waits("debug", 120, Waiting(PULL, 0), Waiting(LOOP, 16), controller=None, node="n1")
        self.assertEqual(
            found(pod, api_pod("shell", controller=None), made=DAY),
            {Workload("Pod", "shop", "debug"): "1 pod in CrashLoopBackOff and ImagePullBackOff"},
        )

    def test_a_pod_that_may_end_is_broken_only_on_a_machine_that_didnt_come_for_it(self) -> None:
        """A Job's, an operator's and a bare one, each 2 hours old: on a machine of a day, not on one a minute younger.

        Nor on one that isn't read. A controller that keeps its pods running keeps their machine too, whatever its age.
        """
        for controller in (("Job", "report-1"), ("Workflow", "etl"), None):
            with self.subTest(controller):
                pod = crashing("a", controller=controller, node="n1")
                self.assertEqual(list(found(pod, made=DAY).values()), [OLD_PODS])
                self.assertEqual(found(pod, made=DAY - timedelta(minutes=1)), {})
                self.assertEqual(found(pod), {})
        for kind in ("ReplicaSet", "StatefulSet", "ReplicationController", "DaemonSet"):
            with self.subTest(kind):
                pod = crashing("a", controller=(kind, "a"), node="n1")
                self.assertEqual(list(found(pod, made=timedelta(hours=2)).values()), [OLD_PODS])

    def test_what_the_platform_runs_is_not_the_customers_to_delete(self) -> None:
        """Nor is a static pod, in any of the platform's namespaces or with an add-on's label; a DaemonSet's is."""
        for namespace in sorted(PLATFORM_NAMESPACES):
            with self.subTest(namespace):
                self.assertEqual(found(crashing("a", namespace=namespace)), {})
        self.assertEqual(found(crashing("a", labels={ADDON_MODE: "EnsureExists"})), {})
        self.assertEqual(found(crashing("a", controller=("Node", "n1"), node="n1"), made=DAY), {})
        daemons = found(crashing("a", controller=("DaemonSet", "agent")))
        self.assertEqual(daemons, {Workload("DaemonSet", "shop", "agent"): OLD_PODS})


class StepTest(unittest.TestCase):
    """BrokenApps: what is left without the broken apps' pods, and what each frees."""

    def old(self, node: str, cpu: int = 3000, **changes: Any) -> Pod:
        """Place the broken app's pod on a machine."""
        return placed(api_pod(f"old-{node}", cpu, GIB, controller=("StatefulSet", "old")), node, **changes)

    def web(self, name: str, node: str, cpu: int = 3000, **changes: Any) -> Pod:
        """Place a healthy app's pod on a machine."""
        return placed(api_pod(name, cpu, GIB), node, **changes)

    def run_on(self, today: ClusterState, *again: Step) -> ClusterState:
        """Give the state the step leaves, with the cluster's own machines to pack onto, or with other steps."""
        return BrokenApps({OLD: OLD_PODS}, Pipeline(again or [OneBigPool(today.machines)])).apply(today)

    def test_the_machine_a_broken_app_holds_goes(self) -> None:
        """Pods of 3 cores on two machines of $146: without the broken one, $292 to $146, all of it the app's."""
        today = state([pool()], [machine("m1"), machine("m2")], [self.old("m1"), self.web("web-1", "m2")])
        again = Pipeline([OneBigPool(today.machines)])
        rows, _ = fleet_rows(CLUSTER, today, again, [BrokenApps({OLD: OLD_PODS}, again)], [])
        self.assertEqual(
            rows,
            (
                Saving(
                    "Broken pods, and jobs for the hours they run",
                    "the broken apps aren't needed, and each scheduled job takes as long as its longest kept run and "
                    "an hour",
                    "Delete each broken app or scale it to 0, and run each scheduled job in a pool that scales to 0 "
                    "between runs.",
                    (
                        Item(
                            Kind.WORKLOAD,
                            "old",
                            Place(AZURE, "sub-one", "westeurope", "cluster-one", "shop"),
                            OLD_PODS,
                            146,
                        ),
                    ),
                ),
            ),
        )

    def test_the_others_move_together(self) -> None:
        """Web's 2 cores on m1 and 2 on m2, and the broken app's 1 core on each: $292. Without it, one holds both."""
        pods = [self.old("m1", 1000), self.old("m2", 1000), self.web("a", "m1", 2000), self.web("b", "m2", 2000)]
        today = state([pool()], [machine("m1"), machine("m2")], pods)
        left = self.run_on(today)
        self.assertEqual((month(today), month(left), where(left)), (292, 146, {"a": "m1", "b": "m1"}))

    def test_the_machines_are_packed_searched_and_packed_again(self) -> None:
        """Without the broken pod of 3 cores, web's 1 core on m2 moves to a T2 of 2 cores at $0.10: $292 to $73."""
        pods = [self.old("m1"), self.web("a", "m2", 1000)]
        today = state([pool()], [machine("m1"), machine("m2")], pods)
        big_pool, types = OneBigPool(today.machines), cheaper(today, [offer("T2", 0.1, 2, 8)])
        self.assertEqual(month(self.run_on(today, big_pool, types, big_pool)), 73)

    def test_the_search_goes_on_until_it_finds_nothing(self) -> None:
        """Without the broken pod on m4, the first search leaves $350.40, and the second 306.60."""
        today = searched_twice(self.old("m4"))
        big_pool, types = OneBigPool(today.machines), cheaper(today, OFFERS)
        self.assertEqual(month(self.run_on(today, big_pool, types, big_pool)), 307)

    def test_an_open_machine_that_only_a_broken_app_was_on_takes_other_pods(self) -> None:
        """Web's pod moves to the machine at $0.10 that Part 1 added for the broken app: $219 to $73, not to $146."""
        pods = [self.old("new", 1000), self.web("a", "m1", 1000)]
        today = state([pool()], [machine("m1"), machine("new", hourly=0.1)], pods)
        left = self.run_on(today, OneBigPool([machine("m1")]))
        self.assertEqual((month(today), month(left), where(left)), (219, 73, {"a": "new"}))

    def test_a_closed_machine_that_only_a_broken_app_was_on_goes_with_its_overhead(self) -> None:
        """A GPU machine at $0.526 an hour, $383.98 a month: with it goes its DaemonSet's pod. $530 to $146."""
        gpu = machine("g1", pool=GPU, hourly=0.526, open=False)
        agent = placed(api_pod("agent", controller=("DaemonSet", "agent")), "g1", GPU)
        pods = [self.old("g1", pool=GPU), agent, self.web("a", "m1")]
        today = state([pool(), pool("gpu")], [gpu, machine("m1")], pods)
        left = self.run_on(today)
        self.assertEqual((month(today), month(left), names(left)), (530, 146, ["m1"]))
        self.assertEqual(where(left), {"a": "m1"})

    def test_a_closed_machine_stays_where_its_price_or_its_pods_or_its_pool_keeps_it(self) -> None:
        """One with no price saves nothing, nor does one that is charged for all the same.

        One with another app's pod keeps that, and AKS keeps a System machine.
        """
        other = self.web("a", "g1", 500, pool=GPU)
        cases: Tuple[Tuple[Machine, Sequence[Pod]], ...] = (
            (machine("g1", pool=GPU, hourly=None, open=False), []),
            (machine("g1", pool=GPU, open=False), [other]),
            (machine("g1", pool=GPU, open=False, system=True), []),
            (machine("g1", pool=GPU, open=False, hold=Hold.RESERVATION), []),
            (machine("g1", pool=GPU, open=False, hold=Hold.HOST), []),
        )
        for closed, others in cases:
            with self.subTest(closed):
                today = state([pool("gpu")], [closed], [self.old("g1", pool=GPU), *others])
                self.assertEqual(names(self.run_on(today)), ["g1"])

    def test_a_broken_daemon_set_leaves_a_closed_machine_as_it_is(self) -> None:
        """A GPU machine with no app, idle today, isn't there for the DaemonSet's pod: it stays, and costs the same."""
        agent = Workload("DaemonSet", "shop", "agent")
        pods = [placed(api_pod("agent", controller=("DaemonSet", "agent")), "g1", GPU)]
        today = state([pool("gpu")], [machine("g1", pool=GPU, open=False)], pods)
        left = BrokenApps({agent: OLD_PODS}, Pipeline([OneBigPool(today.machines)])).apply(today)
        self.assertEqual((names(left), left.pods), (["g1"], ()))

    def test_the_room_a_broken_daemon_set_takes_on_every_machine_is_the_pods(self) -> None:
        """Two machines, each with an agent of 1 core and web's pod of 2: $292. Without the agent one holds both."""
        agent = Workload("DaemonSet", "shop", "agent")
        agents = [placed(api_pod(f"agent-{m}", 1000, controller=("DaemonSet", "agent")), m) for m in ("m1", "m2")]
        pods = [*agents, self.web("a", "m1", 2000), self.web("b", "m2", 2000)]
        today = state([pool()], [machine("m1"), machine("m2")], pods)
        step = BrokenApps({agent: OLD_PODS}, Pipeline([OneBigPool(today.machines)]))
        left = step.apply(today)
        self.assertEqual((month(today), month(left)), (292, 146))
        self.assertEqual(step.changed(today, left), {agent: Changed(Kind.WORKLOAD, OLD_PODS, Freed(2000, 256 * 2**20))})

    def test_the_overhead_of_the_machines_gone_before_still_counts(self) -> None:
        """The agent's pod of an open machine that Part 1 removed stays: a new machine would run one of it too."""
        agent = placed(api_pod("agent", controller=("DaemonSet", "agent")), "gone")
        today = state([pool()], [machine("m1")], [agent, self.old("m1", 1000), self.web("a", "m1", 1000)])
        self.assertEqual(where(self.run_on(today)), {"agent": "gone", "a": "m1"})

    def test_a_cluster_with_no_pod_of_a_broken_app_stays_as_it_is(self) -> None:
        """Its broken pods may all be off its machines, so nothing is packed again, though one machine would do."""
        today = state([pool()], [machine("m1"), machine("m2")], [self.web("a", "m1", 1000), self.web("b", "m2", 1000)])
        self.assertIs(self.run_on(today), today)

    def test_an_app_frees_what_its_pods_ask_on_open_machines_and_on_closed_ones_that_go(self) -> None:
        """Pods of 3, 2 and 1 cores on an open machine, a closed one that goes and one that stays, and one unpriced.

        3000m and 2000m count, with 1 GiB each.
        """
        machines = [
            machine("m1"),
            machine("g1", pool=GPU, open=False),
            machine("g2", pool=GPU, open=False),
            machine("g3", pool=GPU, hourly=None, open=False),
        ]
        pods: List[Pod] = [
            self.old("m1", 3000),
            self.old("g1", 2000, pool=GPU),
            self.old("g2", 1000, pool=GPU),
            self.old("g3", 1000, pool=GPU),
            self.web("a", "g2", 500, pool=GPU),
        ]
        today = state([pool(), pool("gpu")], machines, pods)
        step = BrokenApps({OLD: OLD_PODS}, Pipeline([OneBigPool(today.machines)]))
        left = step.apply(today)
        self.assertEqual(names(left), ["g2", "g3"])
        self.assertEqual(step.changed(today, left), {OLD: Changed(Kind.WORKLOAD, OLD_PODS, Freed(5000, 2 * GIB))})


if __name__ == "__main__":
    unittest.main()
