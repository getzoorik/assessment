"""Step 5, start-up containers: what each keeps, worked out by hand, the pods left as they are, and what it saves."""

import unittest
from dataclasses import replace
from fractions import Fraction
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from tests.unit.fleet import GIB, api_pod, machine, peaks, placed, pool, state
from tests.unit.test_packed import names
from tests.unit.test_part_search import cheaper, offer
from zoorik.format import MEBIBYTE
from zoorik.kubectl.objects import ADDON_MODE, Container, InitContainer, LimitItem, LimitRange, OwnerRef
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.kubectl.usage import ContainerKey, Peak
from zoorik.kubernetes.collect import LOCAL_VOLUME, NO_CONTROLLER
from zoorik.kubernetes.model import ClusterState, Pod, Resources, Workload
from zoorik.kubernetes.placement import requests_of
from zoorik.kubernetes.steps import Pipeline, Step, month
from zoorik.kubernetes.steps.packed import OneBigPool, SpareMachines
from zoorik.kubernetes.steps.smaller_pods import SmallerPods
from zoorik.kubernetes.steps.startup import ASSUMPTION, ROW, StartUp, capped
from zoorik.savings import DIRECT

WEB = Workload("Deployment", "shop", "web")


def setup(
    cpu: int, memory: Optional[int] = None, limits: Optional[Resources] = None, name: str = "setup"
) -> InitContainer:
    """Make a start-up container that requests cpu and, when given, memory."""
    requests = {"cpu": cpu} if memory is None else {"cpu": cpu, "memory": memory}
    return InitContainer(name, requests, {} if limits is None else limits, (), False)


def sidecar(cpu: int, name: str = "shipper") -> InitContainer:
    """Make a sidecar that requests cpu."""
    return InitContainer(name, {"cpu": cpu}, {}, (), True)


def started(app: Resources, *containers: InitContainer, name: str = "web-1", **changes: Any) -> ApiPod:
    """Make a pod whose container, app, requests app, with init containers in the order they start."""
    running = Container("app", app, {}, ())
    return replace(api_pod(name), containers=(running,), init_containers=containers, **changes)


def new_requests(source: ApiPod, *items: LimitItem) -> Dict[str, Mapping[str, int]]:
    """Give each init container's requests, capped."""
    found = capped(source, requests_of(source), items)
    return {init.name: found[init.name] for init in source.init_containers}


class CappedTest(unittest.TestCase):
    """What each start-up container's request becomes."""

    def test_it_is_at_most_what_the_app_asks_for(self) -> None:
        """App asks 25m and 256 MiB, so a start-up container of 500m and 1 GiB keeps those; nothing else changes."""
        source = started({"cpu": 25, "memory": 256 * MEBIBYTE}, setup(500, GIB))
        self.assertEqual(new_requests(source), {"setup": {"cpu": 25, "memory": 256 * MEBIBYTE}})
        disk = InitContainer("setup", {"cpu": 500, "ephemeral-storage": 2 * GIB}, {}, (), False)
        with_disk = started({"cpu": 25, "ephemeral-storage": GIB}, disk)
        self.assertEqual(new_requests(with_disk), {"setup": {"cpu": 25, "ephemeral-storage": 2 * GIB}})

    def test_a_sidecar_started_before_it_runs_beside_it(self) -> None:
        """App and the sidecars ask 200 + 100 + 100 = 400m. First runs beside setup, so it keeps 300m; last doesn't yet.

        A start-up container that comes before both keeps 400m, as nothing runs beside it. No sidecar changes.
        """
        containers = (setup(900, name="before"), sidecar(100, "first"), setup(350), sidecar(100, "last"))
        self.assertEqual(
            new_requests(started({"cpu": 200}, *containers)),
            {"before": {"cpu": 400}, "first": {"cpu": 100}, "setup": {"cpu": 300}, "last": {"cpu": 100}},
        )

    def test_each_start_up_container_is_capped_on_its_own(self) -> None:
        """They run one after the other: of 900m and 300m, the first keeps the app's 400m and the second its 300m."""
        source = started({"cpu": 400}, setup(900), setup(300, name="warm"))
        self.assertEqual(new_requests(source), {"setup": {"cpu": 400}, "warm": {"cpu": 300}})

    def test_it_never_goes_up(self) -> None:
        """A start-up container of 150m stays below an app of 200m, and one with no request stays with none."""
        none = InitContainer("none", {}, {}, (), False)
        self.assertEqual(new_requests(started({"cpu": 200}, setup(150), none)), {"setup": {"cpu": 150}, "none": {}})

    def test_a_resource_that_nothing_running_asks_for_stays(self) -> None:
        """App asks for no CPU, so nothing says how much the start-up container needs; its memory is capped."""
        source = started({"memory": 64 * MEBIBYTE}, setup(150, GIB))
        self.assertEqual(new_requests(source), {"setup": {"cpu": 150, "memory": 64 * MEBIBYTE}})
        # A sidecar that runs already leaves no more than it asks for itself.
        self.assertEqual(new_requests(started({}, sidecar(100), setup(150)))["setup"], {"cpu": 150})

    def test_the_namespaces_limits_hold(self) -> None:
        """App asks 25m. With a min of 100m, 500m becomes 100m and 80m stays; a Pod's min bounds no container.

        With a ratio of 4 and its limit of 1000m, which it keeps, the request is at least 1000 / 4 = 250m.
        """
        least = LimitItem("Container", {"cpu": 100}, {}, {})
        both = started({"cpu": 25}, setup(500), setup(80, name="warm"))
        self.assertEqual(new_requests(both, least), {"setup": {"cpu": 100}, "warm": {"cpu": 80}})
        self.assertEqual(new_requests(both, replace(least, type="Pod"))["setup"], {"cpu": 25})
        ratio = LimitItem("Container", {}, {}, {"cpu": Fraction(4)})
        self.assertEqual(
            new_requests(started({"cpu": 25}, setup(500, None, {"cpu": 1000})), ratio)["setup"]["cpu"], 250
        )


def step_1(sources: Sequence[ApiPod], found: Mapping[ContainerKey, Peak], *items: LimitItem) -> ClusterState:
    """Run smaller pods on web's pods, all on one machine of 4 cores, in a namespace with items for limits."""
    pods = [placed(each, "m1", workload=WEB) for each in sources]
    return SmallerPods(found, [LimitRange("shop", items)]).apply(state([pool()], [machine("m1")], pods))


def step_5(before: ClusterState, *items: LimitItem) -> ClusterState:
    """Run the step, with nothing packed again, in a namespace with items for limits."""
    return StartUp([LimitRange("shop", items)], []).apply(before)


def cpu(after: ClusterState) -> Tuple[int, ...]:
    """Give what each pod reserves of the CPU."""
    return tuple(pod.request["cpu"] for pod in after.pods)


def peak(container: str, use: int) -> Dict[ContainerKey, Peak]:
    """Give web-1's container a peak of use millicores and 20 MiB."""
    return {ContainerKey("shop", "web-1", container): Peak(use, 20 * MEBIBYTE)}


class PodsTest(unittest.TestCase):
    """The pods whose start-up containers the step lowers: those that step 1 gave what they use."""

    def test_a_pod_reserves_what_it_runs_with(self) -> None:
        """App peaks at 100m, so it asks 110m and 32 MiB; the pod reserves its start-up container's 500m, then 110m."""
        before = step_1([started({"cpu": 400, "memory": GIB}, setup(500, GIB))], peak("app", 100))
        after = step_5(before)
        self.assertEqual([each.request for each in before.pods], [{"cpu": 500, "memory": GIB, "pods": 1}])
        self.assertEqual([each.request for each in after.pods], [{"cpu": 110, "memory": 32 * MEBIBYTE, "pods": 1}])
        self.assertEqual(after.pods[0].requests["setup"], {"cpu": 110, "memory": 32 * MEBIBYTE})

    def test_a_pod_level_request_comes_down_with_it(self) -> None:
        """The pod asked 1000m and peaks at 100m, so 110m, but its start-up container's 500m holds it there: 110m.

        Where no replica has a reading of each of its containers, the pods keep their 1000m, and so they do here.
        """
        before = step_1([started({"cpu": 400}, setup(500), requests={"cpu": 1000})], peak("app", 100))
        self.assertEqual((cpu(before), cpu(step_5(before))), ((500,), (110,)))
        names = ("web-1", "web-2")
        pods = [started({"cpu": 400}, setup(500), sidecar(50), name=name, requests={"cpu": 1000}) for name in names]
        one_each = {**peak("app", 100), ContainerKey("shop", "web-2", "shipper"): Peak(40, MEBIBYTE)}
        after = step_5(step_1(pods, one_each))
        self.assertEqual((cpu(after), after.pods[0].requests["setup"]["cpu"]), ((1000, 1000), 154))

    def test_a_pod_whose_use_was_not_read_stays(self) -> None:
        """No reading says that app and its sidecar need no more than they ask for, nor that one of them doesn't."""
        source = started({"cpu": 100}, sidecar(50), setup(500))
        for found in ({}, peak("app", 100), peak("shipper", 40)):
            before = step_1([source], found)
            self.assertIs(step_5(before), before)
        read = step_1([source], {**peak("app", 100), **peak("shipper", 40)})
        # App asks 110m and the sidecar, which starts first, 44m: the start-up container keeps 110m, the pod 154m.
        self.assertEqual((cpu(read), cpu(step_5(read))), ((544,), (154,)))

    def test_a_replica_takes_its_workloads_readings(self) -> None:
        """Web-2 has no reading, but asks 110m as web-1 does, so both come down from 500m."""
        sources = [started({"cpu": 400}, setup(500), name=name) for name in ("web-1", "web-2")]
        before = step_1(sources, peak("app", 100))
        self.assertEqual((cpu(before), cpu(step_5(before))), ((500, 500), (110, 110)))

    def test_a_held_pod_stays(self) -> None:
        """Three pods that start with 1300m and use 1500m would ask 1650m each, 4,950m of 4,000m, so all are held.

        Their requests of 100m are far below what they use, which the start-up containers' 1300m nearly holds.
        """
        sources = [started({"cpu": 100}, setup(1300), name=f"web-{n}") for n in range(1, 4)]
        before = step_1(sources, peaks([placed(each, "m1") for each in sources], 1500, MEBIBYTE))
        self.assertEqual([pod.held for pod in before.pods], [True] * 3)
        self.assertIs(step_5(before), before)

    def test_a_pod_whose_new_size_kubernetes_refuses_stays(self) -> None:
        """App uses 1000m and would ask 1100m, above the most a pod may ask, so it keeps 100m and its 900m to start."""
        most = LimitItem("Pod", {}, {"cpu": 1050}, {})
        before = step_1([started({"cpu": 100}, setup(900))], peak("app", 1000), most)
        self.assertEqual(cpu(before), (900,))
        self.assertIs(step_5(before, most), before)

    def test_a_pod_whose_lower_start_kubernetes_refuses_stays(self) -> None:
        """App asks 110m, and its start-up container's 500m keeps the pod above the least a pod may ask, 200m."""
        least = LimitItem("Pod", {"cpu": 200}, {}, {})
        before = step_1([started({"cpu": 400}, setup(500))], peak("app", 100), least)
        self.assertEqual((cpu(before), before.pods[0].requests["app"]["cpu"]), ((500,), 110))
        self.assertIs(step_5(before, least), before)

    def test_a_pod_that_nothing_recreates_stays_until_it_is_created_again(self) -> None:
        """It keeps its 500m to start with, whatever keeps it on its machine; 110m once step 6 has it created again."""
        (pod,) = step_1([started({"cpu": 400}, setup(500), controller=None)], peak("app", 100)).pods
        for reason in (NO_CONTROLLER, LOCAL_VOLUME):
            before = state([pool()], [machine("m1")], [replace(pod, stays=reason)])
            self.assertIs(step_5(before), before)
        self.assertEqual(cpu(step_5(state([pool()], [machine("m1")], [pod]))), (110,))

    def test_a_pod_that_stays_on_its_machine_comes_down_there(self) -> None:
        """Its local volume keeps it there, and its ReplicaSet makes it again with 110m."""
        (pod,) = step_1([started({"cpu": 400}, setup(500))], peak("app", 100)).pods
        before = state([pool()], [machine("m1")], [replace(pod, stays=LOCAL_VOLUME)])
        self.assertEqual(cpu(step_5(before)), (110,))

    def test_a_static_pod_and_one_the_platform_puts_back_stay(self) -> None:
        """The API refuses changes to a static pod's mirror, and the platform puts back a pod it reconciles."""
        static = started({"cpu": 100}, setup(500), controller=OwnerRef("Node", "m1"))
        reconciled = started({"cpu": 100}, setup(500), labels={ADDON_MODE: "Reconcile"})
        for source in (static, reconciled):
            before = step_1([source], peak("app", 50))
            self.assertIs(step_5(before), before)


def eight() -> ClusterState:
    """Make eight pods that use 363m and ask 400m, with a start-up container of 900m, four on each of two machines."""
    container = setup(900, 128 * MEBIBYTE)
    pods = [
        placed(started({"cpu": 400, "memory": 128 * MEBIBYTE}, container, name=f"web-{n}"), node)
        for n, node in enumerate(["m1"] * 4 + ["m2"] * 4)
    ]
    return state([pool()], [machine("m1"), machine("m2")], pods)


def smaller(pods: Sequence[Pod]) -> SmallerPods:
    """Give step 1 with the pods' peaks: 363m x 1.1 = 399.3, so each asks 400m."""
    return SmallerPods(peaks(pods, 363, 64 * MEBIBYTE), ())


class StartUpTest(unittest.TestCase):
    """What the step saves."""

    def test_eight_pods_on_two_machines_end_on_one(self) -> None:
        """Eight pods reserve 900m each to start, 7,200m, two machines of 4 cores, $292; 400m each is 3,200m: $146."""
        today = eight()
        packing: List[Step] = [SpareMachines(), OneBigPool(today.machines)]
        after, results = Pipeline([smaller(today.pods), *packing, StartUp((), packing)]).run(today)
        self.assertEqual([(each.before, each.after) for each in results], [(292, 292)] * 3 + [(292, 146)])
        self.assertEqual(len(after.machines), 1)
        found = results[3]
        self.assertEqual((found.name, found.row, found.assumption), ("Start-up containers", ROW, ASSUMPTION))
        self.assertEqual(ROW, "start-up containers")
        self.assertEqual(
            ASSUMPTION, "a start-up step needs no more reserved than its app's running containers do; its limit stays"
        )
        self.assertEqual(found.todo, DIRECT)

    def test_a_cluster_whose_pods_all_run_with_more_stays_as_it_is(self) -> None:
        """No start-up container asks for more than its app, so the step doesn't pack again, though one would do."""
        pods = [placed(started({"cpu": 400}, setup(300), name=f"web-{n}"), f"m{n}") for n in (1, 2)]
        today = SmallerPods(peaks(pods, 363, MEBIBYTE), ()).apply(state([pool()], [machine("m1"), machine("m2")], pods))
        self.assertEqual(month(OneBigPool(today.machines).apply(today)), 146)
        self.assertIs(StartUp((), [OneBigPool(today.machines)]).apply(today), today)

    def test_a_daemonset_takes_less_of_each_machine(self) -> None:
        """Its pod starts with 2000m and runs with 110m, so a machine gives the others 3,890m, not 2,000m: $292 to $146.

        An app of 1500m is on each machine: 3,000m in all.
        """
        logs = Workload("DaemonSet", "shop", "logs")
        pods = [placed(api_pod(f"app-{n}", 1500), f"m{n}") for n in (1, 2)]
        daemons = [started({"cpu": 110}, setup(2000), name=f"logs-{n}") for n in (1, 2)]
        pods += [placed(each, f"m{n}", workload=logs) for n, each in enumerate(daemons, 1)]
        today = state([pool()], [machine("m1"), machine("m2")], pods)
        found = SmallerPods(peaks(pods[2:], 100, MEBIBYTE), ()).apply(today)
        big_pool = OneBigPool(today.machines)
        self.assertEqual(names(big_pool.apply(found)), ["m1", "m2"])
        after = StartUp((), [big_pool]).apply(found)
        self.assertEqual((names(after), month(after)), (["m1"], 146))

    def test_the_machines_are_packed_searched_and_packed_again(self) -> None:
        """At 900m each the eight pods keep two machines, $292: a T4, 3.5 cores at $0.14 an hour, 102.2, holds three.

        So they'd need three T4, 306.6, or two beside one machine, 350.4. At 400m, 3,200m in all, one machine holds
        them, $146, and then one T4, $102.
        """
        today = smaller(eight().pods).apply(eight())
        big_pool, types = OneBigPool(today.machines), cheaper(today, [offer("T4", 0.14, 3.5, 32)])
        self.assertEqual([month(Pipeline([big_pool, types, big_pool]).run(today)[0])], [292])
        after, (result,) = Pipeline([StartUp((), [big_pool, types, big_pool])]).run(today)
        self.assertEqual((result.before, result.after), (292, 102))
        self.assertEqual([each.machine_type for each in after.machines], ["T4"])
