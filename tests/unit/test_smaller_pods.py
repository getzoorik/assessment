"""Step 1, smaller pods: one request per workload and container, from the peaks, within limits and LimitRanges."""

import unittest
from dataclasses import replace
from fractions import Fraction
from typing import Any, Dict, Mapping, Sequence

from tests.unit.fleet import api_pod, machine, peaks, placed, pool, state
from zoorik.format import MEBIBYTE
from zoorik.kubectl.objects import ADDON_MODE, Container, InitContainer, LimitItem, LimitRange, OwnerRef
from zoorik.kubectl.usage import ContainerKey, Peak
from zoorik.kubernetes.model import ClusterState, Pod, Workload
from zoorik.kubernetes.steps import Pipeline
from zoorik.kubernetes.steps.smaller_pods import SmallerPods

WEB = Workload("Deployment", "shop", "web")
A = Workload("Deployment", "shop", "a")
C = Workload("Deployment", "shop", "c")
X = Workload("Deployment", "shop", "x")
DISK = "ephemeral-storage"


def resized(pods: Sequence[Pod], found: Mapping[ContainerKey, Peak], ranges: Sequence[LimitRange] = ()) -> ClusterState:
    """Run smaller pods on pods, all on one machine."""
    return SmallerPods(found, ranges).apply(state([pool()], [machine("m1")], pods))


def requests(after: ClusterState) -> Dict[str, Mapping[str, int]]:
    """Give each pod's request by pod name, as the scheduler counts it."""
    return {pod.source.name: pod.request for pod in after.pods}


def with_containers(name: str, *containers: Container, **changes: Any) -> Pod:
    """Place a pod of web whose containers are those given."""
    return placed(replace(api_pod(name), containers=containers, **changes), "m1", workload=WEB)


def peak(name: str, container: str, cpu: int, memory: int) -> Dict[ContainerKey, Peak]:
    """Give one container's peak."""
    return {ContainerKey("shop", name, container): Peak(cpu, memory)}


class OneRequestPerWorkloadTest(unittest.TestCase):
    """Every replica gets the request that holds its busiest replica."""

    def test_replicas_peaking_at_0_1_0_1_and_0_7_cores_all_get_0_77(self) -> None:
        """The busiest replica peaks at 700m, so every replica asks 700m x 1.1 = 770m, and 32 MiB, the floor."""
        pods = [placed(api_pod(f"web-{n}"), "m1", workload=WEB) for n in range(1, 4)]
        found = {**peak("web-1", "app", 100, MEBIBYTE), **peak("web-2", "app", 100, MEBIBYTE)}
        found.update(peak("web-3", "app", 700, MEBIBYTE))
        after = resized(pods, found)
        self.assertEqual(
            {name: (request["cpu"], request["memory"]) for name, request in requests(after).items()},
            {
                "web-1": (770, 32 * MEBIBYTE),
                "web-2": (770, 32 * MEBIBYTE),
                "web-3": (770, 32 * MEBIBYTE),
            },
        )
        self.assertTrue(all(pod.raised for pod in after.pods))

    def test_a_raised_request_never_goes_above_the_limit(self) -> None:
        """A peak of 700m would ask 770m, but the limit is 500m, so the request is raised to 500m and no further."""
        limited = Container("app", {"cpu": 100, "memory": 64 * MEBIBYTE}, {"cpu": 500}, ())
        after = resized([with_containers("web-1", limited)], peak("web-1", "app", 700, 50 * MEBIBYTE))
        self.assertEqual((requests(after)["web-1"]["cpu"], requests(after)["web-1"]["memory"]), (500, 55 * MEBIBYTE))
        self.assertTrue(after.pods[0].raised)

    def test_a_container_with_no_reading_keeps_its_request(self) -> None:
        """No peak was read, so the pod keeps today's request and is not raised."""
        pods = [placed(api_pod("web-1", 250, 300 * MEBIBYTE), "m1", workload=WEB)]
        after = resized(pods, {})
        self.assertEqual(after.pods, tuple(pods))


class HeldTest(unittest.TestCase):
    """A workload whose raise a machine has no room for keeps today's requests, and is held."""

    def test_replicas_whose_raise_overfills_their_machine_keep_todays_requests(self) -> None:
        """Three replicas of 1000m peak at 1500m, so would ask 1650m each: 4,950m on a machine of 4,000m."""
        pods = [placed(api_pod(f"web-{n}", 1000), "m1", workload=WEB) for n in range(1, 4)]
        after = resized(pods, peaks(pods, 1500, 64 * MEBIBYTE))
        self.assertEqual(after.pods, tuple(replace(pod, held=True) for pod in pods))

    def test_a_machine_that_is_over_full_today_holds_no_workload_that_takes_no_more_of_it(self) -> None:
        """Web's two ask 4400m of 4000m. A peak of 1900m asks 2090m each, 4180m: still too much, but less than today.

        Their memory goes up, from 16 MiB to 32, and m1 has room for it.
        """
        pods = [placed(api_pod(f"web-{n}", 2200, 16 * MEBIBYTE), "m1", workload=WEB) for n in (1, 2)]
        after = resized(pods, peaks(pods, 1900, MEBIBYTE))
        self.assertEqual([(each.request["cpu"], each.raised) for each in after.pods], [(2090, True)] * 2)

    def test_a_held_workload_can_leave_another_machine_short_which_holds_that_ones_workload(self) -> None:
        """a-1 and x-1 ask 3500m of m1's 4000m today, and a-2 and c-1 3500m of m2's.

        a's replicas would ask 1100m, which puts m1 at 4100m, so a is held. a-2 goes back to 3000m, and with c-1 raised
        from 500m to 1100m m2 would hold 4100m, so c is held too. x has no reading and keeps its 3000m.
        """
        pods = [
            placed(api_pod("a-1", 500), "m1", workload=A),
            placed(api_pod("x-1", 3000), "m1", workload=X),
            placed(api_pod("a-2", 3000), "m2", workload=A),
            placed(api_pod("c-1", 500), "m2", workload=C),
        ]
        found = {**peak("a-1", "app", 1000, 64 * MEBIBYTE), **peak("a-2", "app", 100, 64 * MEBIBYTE)}
        found.update(peak("c-1", "app", 1000, 64 * MEBIBYTE))
        after = SmallerPods(found, ()).apply(state([pool()], [machine("m1"), machine("m2")], pods))
        self.assertEqual(
            {pod.source.name: (pod.request["cpu"], pod.held) for pod in after.pods},
            {"a-1": (500, True), "x-1": (3000, False), "a-2": (3000, True), "c-1": (500, True)},
        )
        self.assertFalse(any(pod.raised for pod in after.pods))

    def test_a_daemonset_whose_raise_overfills_a_machine_is_held(self) -> None:
        """Each machine gives the DaemonSet's pod its request first: 2200m beside web's 3000m is more than 4000m."""
        daemon = Workload("DaemonSet", "shop", "logs")
        logs = placed(api_pod("logs-m1", 100, controller=("DaemonSet", "logs")), "m1", workload=daemon)
        web = placed(api_pod("web-1", 3000), "m1", workload=WEB)
        after = resized([logs, web], peak("logs-m1", "app", 2000, 64 * MEBIBYTE))
        self.assertEqual(after.pods, (replace(logs, held=True), web))

    def test_a_daemonset_counts_once_on_each_machine_of_its_pool(self) -> None:
        """550m beside web's 3200m fit 4000m, and twice that don't; 1100m don't, on a machine it has no pod on either.

        Logs runs on m1, and web's 3200m are on m1, then on m2.
        """
        daemon = Workload("DaemonSet", "shop", "logs")
        logs = placed(api_pod("logs-m1", 100, controller=("DaemonSet", "logs")), "m1", workload=daemon)
        for use, node, held in ((500, "m1", False), (500, "m2", False), (1000, "m1", True), (1000, "m2", True)):
            with self.subTest(use=use, node=node):
                web = placed(api_pod("web-1", 3200), node, workload=WEB)
                before = state([pool()], [machine("m1"), machine("m2")], [logs, web])
                after = SmallerPods(peak("logs-m1", "app", use, 64 * MEBIBYTE), ()).apply(before)
                self.assertEqual((after.pods[0].held, after.pods[0].raised), (held, not held))

    def test_a_machine_that_holds_too_much_today_takes_a_raise_that_adds_nothing_to_that(self) -> None:
        """4,400m and 500m are on 4,000m. Web would ask 110m and 110 MiB, above its 64: 4,510m, no more than today."""
        pods = [placed(api_pod("x-1", 4400), "m1", workload=X), placed(api_pod("web-1", 500, 64 * MEBIBYTE), "m1")]
        after = resized(pods, peak("web-1", "app", 100, 100 * MEBIBYTE))
        self.assertEqual(requests(after)["web-1"], {"cpu": 110, "memory": 110 * MEBIBYTE, "pods": 1})
        self.assertEqual([(pod.raised, pod.held) for pod in after.pods], [(False, False), (True, False)])


class LimitRangeTest(unittest.TestCase):
    """The namespace's LimitRanges bound each new request, and a pod that would break one of type Pod keeps its own."""

    def test_container_min_max_and_ratio_hold(self) -> None:
        """A 50m peak asks 55m but the min is 200m; 400 MiB asks 440 MiB but the max is 256 MiB.

        With a 2000m limit and a ratio of 4, the request is at least 500m.
        """
        item = LimitItem("Container", {"cpu": 200}, {"memory": 256 * MEBIBYTE}, {"cpu": Fraction(4)})
        ranges = [LimitRange("shop", (item,))]
        plain = Container("app", {"cpu": 1000, "memory": 1024 * MEBIBYTE}, {}, ())
        after = resized([with_containers("web-1", plain)], peak("web-1", "app", 50, 400 * MEBIBYTE), ranges)
        self.assertEqual((requests(after)["web-1"]["cpu"], requests(after)["web-1"]["memory"]), (200, 256 * MEBIBYTE))
        capped = Container("app", {"cpu": 1000, "memory": 64 * MEBIBYTE}, {"cpu": 2000}, ())
        after = resized([with_containers("web-1", capped)], peak("web-1", "app", 100, 40 * MEBIBYTE), ranges)
        self.assertEqual(requests(after)["web-1"]["cpu"], 500)

    def test_a_ratio_rounds_up(self) -> None:
        """1000m / 3 is 333.3m, and 1000m / 333m is above 3, so the request is 334m."""
        ranges = [LimitRange("shop", (LimitItem("Container", {}, {}, {"cpu": Fraction(3)}),))]
        limited = Container("app", {"cpu": 1000}, {"cpu": 1000}, ())
        after = resized([with_containers("web-1", limited)], peak("web-1", "app", 100, MEBIBYTE), ranges)
        self.assertEqual(requests(after)["web-1"]["cpu"], 334)

    def test_every_limit_range_of_the_namespace_holds_and_no_other(self) -> None:
        """A 50m peak asks 55m, but one LimitRange's min is 200m; 10 MiB asks 32, but another's min is 64."""
        mins = (("shop", {"cpu": 200}), ("shop", {"memory": 64 * MEBIBYTE}), ("billing", {"cpu": 1000}))
        ranges = [LimitRange(namespace, (LimitItem("Container", least, {}, {}),)) for namespace, least in mins]
        after = resized(
            [with_containers("web-1", Container("app", {}, {}, ()))], peak("web-1", "app", 50, 10 * MEBIBYTE), ranges
        )
        self.assertEqual(requests(after)["web-1"], {"cpu": 200, "memory": 64 * MEBIBYTE, "pods": 1})

    def test_a_pod_limit_range_the_new_total_would_break_keeps_todays_requests(self) -> None:
        """The pod's new total, 110m, is below the Pod LimitRange's 500m min, so it keeps today's 1000m."""
        ranges = [LimitRange("shop", (LimitItem("Pod", {"cpu": 500}, {}, {}),))]
        pods = [placed(api_pod("web-1", 1000), "m1", workload=WEB)]
        after = resized(pods, peak("web-1", "app", 100, 50 * MEBIBYTE), ranges)
        self.assertEqual(after.pods, tuple(pods))

    def test_a_pod_whose_limit_would_be_too_many_times_its_new_total_keeps_todays_requests(self) -> None:
        """440m of CPU under a limit of 1760m is 4 times as much, so it is asked; 1761m are more than 4 times 440m.

        A limit beside a request of 0, such as a disk's, which the step leaves as it is, is too much as well.
        """
        ranges = [LimitRange("shop", (LimitItem("Pod", {}, {}, {"cpu": Fraction(4), DISK: Fraction(4)}),))]
        for limits, asked in (({"cpu": 1760}, 440), ({"cpu": 1761}, 1000), ({DISK: MEBIBYTE}, 1000)):
            with self.subTest(limits):
                pod = with_containers("web-1", Container("app", {"cpu": 1000, DISK: 0}, limits, ()))
                after = resized([pod], peak("web-1", "app", 400, MEBIBYTE), ranges)
                self.assertEqual(requests(after)["web-1"]["cpu"], asked)

    def test_so_does_a_pod_the_max_or_the_ratio_would_refuse(self) -> None:
        """Web-1 asks 1000m of at most 2000m. A peak of 1100m would ask 1210m, above a max of 1200m; of 1210m, it may.

        A peak of 300m would ask 330m, and 2000m is more than 6 times that; at a ratio of 7 (2,310m) it may.
        """
        pod = with_containers("web-1", Container("app", {"cpu": 1000}, {"cpu": 2000}, ()))
        cases = [(1100, 1200, 9, 1000), (1100, 1210, 9, 1210), (300, 2000, 6, 1000), (300, 2000, 7, 330)]
        for use, most, ratio, expected in cases:
            with self.subTest(use=use, most=most, ratio=ratio):
                item = LimitItem("Pod", {}, {"cpu": most}, {"cpu": Fraction(ratio)})
                after = resized([pod], peak("web-1", "app", use, MEBIBYTE), [LimitRange("shop", (item,))])
                self.assertEqual(requests(after)["web-1"]["cpu"], expected)


class PodShapesTest(unittest.TestCase):
    """Pod-level requests, sidecars and init containers, static pods and pods the platform puts back."""

    def test_a_pod_level_request_follows_its_containers_summed_peaks(self) -> None:
        """Peaks of 300m and 200m sum to 500m, so the pod asks 550m; 500 and 300 MiB sum to 800, so 880 MiB."""
        app = Container("app", {"cpu": 1000, "memory": 1024 * MEBIBYTE}, {}, ())
        proxy = Container("proxy", {"cpu": 500, "memory": 512 * MEBIBYTE}, {}, ())
        pod = with_containers("web-1", app, proxy, requests={"cpu": 2000, "memory": 2048 * MEBIBYTE})
        found = {**peak("web-1", "app", 300, 500 * MEBIBYTE), **peak("web-1", "proxy", 200, 300 * MEBIBYTE)}
        after = resized([pod], found)
        self.assertEqual(after.pods[0].request, {"cpu": 550, "memory": 880 * MEBIBYTE, "pods": 1})

    def test_a_pod_level_request_never_goes_below_its_containers(self) -> None:
        """Five containers peak at 1m and 1 MiB, 5m and 5 MiB in all, for which the pod would ask 10m and 32 MiB.

        Each container's floors are 10m and 32 MiB, 50m and 160 MiB in all, and Kubernetes refuses a pod-level request
        below what the containers come to. So the pod asks those.
        """
        five = [Container(f"app-{n}", {"cpu": 200, "memory": 100 * MEBIBYTE}, {}, ()) for n in range(5)]
        pod = with_containers("web-1", *five, requests={"cpu": 1000, "memory": 512 * MEBIBYTE})
        found = {key: value for each in five for key, value in peak("web-1", each.name, 1, MEBIBYTE).items()}
        after = resized([pod], found).pods[0]
        self.assertEqual(after.request, {"cpu": 50, "memory": 160 * MEBIBYTE, "pods": 1})
        self.assertEqual(after.requests, {each.name: {"cpu": 10, "memory": 32 * MEBIBYTE} for each in five})
        self.assertEqual(after.level, {"cpu": 10, "memory": 32 * MEBIBYTE})

    def test_a_pod_whose_containers_come_to_more_than_its_pod_level_limit_keeps_todays_requests(self) -> None:
        """Five containers of 5m would ask 10m each, 50m in all, but the pod-level limit is 40m."""
        five = [Container(f"app-{n}", {"cpu": 5}, {}, ()) for n in range(5)]
        pod = with_containers("web-1", *five, requests={"cpu": 30}, limits={"cpu": 40})
        found = {key: value for each in five for key, value in peak("web-1", each.name, 1, MEBIBYTE).items()}
        self.assertEqual(resized([pod], found).pods, (pod,))

    def test_a_pod_level_request_covers_what_it_names_today(self) -> None:
        """App would ask 110 MiB, but its limit is 40 MiB, which the pod asks too: only its CPU is asked for the pod.

        What else is asked for the pod, or for a container, such as huge pages or a GPU, stays.
        """
        whole = {"cpu": 1000, "hugepages-2Mi": 64 * MEBIBYTE}
        app = Container("app", {"cpu": 500, "nvidia.com/gpu": 1}, {"memory": 40 * MEBIBYTE}, ())
        after = resized([with_containers("web-1", app, requests=whole)], peak("web-1", "app", 100, 100 * MEBIBYTE))
        asked = {"cpu": 110, "memory": 40 * MEBIBYTE, "hugepages-2Mi": 64 * MEBIBYTE, "nvidia.com/gpu": 1, "pods": 1}
        self.assertEqual(after.pods[0].request, asked)

    def test_a_pod_level_limit_bounds_the_pod_level_request(self) -> None:
        """Two containers at their limits of 200m ask 200m each; 400m x 1.1 is 440m, and the pod's limit is 400m."""
        two = [Container(name, {"cpu": 300}, {"cpu": 200}, ()) for name in ("app", "proxy")]
        pod = with_containers("web-1", *two, requests={"cpu": 700}, limits={"cpu": 400})
        found = {**peak("web-1", "app", 200, MEBIBYTE), **peak("web-1", "proxy", 200, MEBIBYTE)}
        self.assertEqual(resized([pod], found).pods[0].request["cpu"], 400)

    def test_a_pod_level_request_is_that_of_the_busiest_replica_and_a_raise_of_it_is_one(self) -> None:
        """App stays at its limit of 300m; 300m x 1.1 is 330m, so both pods ask that, above their 300m."""
        app = Container("app", {"cpu": 300, "memory": 64 * MEBIBYTE}, {"cpu": 300}, ())
        pods = [with_containers(name, app, requests={"cpu": 300}) for name in ("web-1", "web-2")]
        found = {**peak("web-1", "app", 300, MEBIBYTE), **peak("web-2", "app", 100, MEBIBYTE)}
        after = resized(pods, found)
        self.assertEqual([(pod.request["cpu"], pod.raised) for pod in after.pods], [(330, True)] * 2)

    def test_a_container_limit_bounds_no_pod_level_request(self) -> None:
        """Peaks of 40m and 200m ask 44m and 220m, so the pod asks 264m: app's limit of 50m is not the pod's."""
        app = Container("app", {"cpu": 50}, {"cpu": 50}, ())
        proxy = Container("proxy", {"cpu": 500}, {}, ())
        pod = with_containers("web-1", app, proxy, requests={"cpu": 1000})
        found = {**peak("web-1", "app", 40, MEBIBYTE), **peak("web-1", "proxy", 200, MEBIBYTE)}
        self.assertEqual(resized([pod], found).pods[0].request["cpu"], 264)

    def test_sidecars_are_sized_and_other_init_containers_keep_their_requests(self) -> None:
        """The sidecar runs beside app, so both are sized; setup starts alone at 2000m, which stays the pod's CPU."""
        app = Container("app", {"cpu": 1000, "memory": 512 * MEBIBYTE}, {}, ())
        setup = InitContainer("setup", {"cpu": 2000}, {}, (), False)
        shipper = InitContainer("shipper", {"cpu": 500, "memory": 256 * MEBIBYTE}, {}, (), True)
        pod = with_containers("web-1", app, init_containers=(setup, shipper))
        found = {**peak("web-1", "app", 100, 100 * MEBIBYTE), **peak("web-1", "shipper", 100, 100 * MEBIBYTE)}
        after = resized([pod], found)
        self.assertEqual(after.pods[0].request, {"cpu": 2000, "memory": 220 * MEBIBYTE, "pods": 1})

    def test_a_pod_is_sized_when_each_of_its_running_containers_has_what_it_uses(self) -> None:
        """App and the sidecar both need a reading, of any replica; setup, which has ended, needs none."""
        app = Container("app", {"cpu": 1000}, {}, ())
        init = (InitContainer("setup", {"cpu": 2000}, {}, (), False), InitContainer("shipper", {}, {}, (), True))
        pods = [with_containers(name, app, init_containers=init) for name in ("web-1", "web-2")]
        one = peak("web-1", "app", 100, MEBIBYTE)
        for found, sized in (({}, False), (one, False), ({**one, **peak("web-2", "shipper", 10, MEBIBYTE)}, True)):
            self.assertEqual([pod.sized for pod in resized(pods, found).pods], [sized] * 2)

    def test_static_and_reconciled_pods_keep_their_requests(self) -> None:
        """The API refuses changes to a static pod's mirror, and the platform puts back a pod it reconciles."""
        static = placed(api_pod("proxy-m1", 500, controller=("Node", "m1")), "m1")
        reconciled = placed(api_pod("dns-1", 500, labels={ADDON_MODE: "Reconcile"}), "m1")
        after = resized([static, reconciled], peaks([static, reconciled], 100, 50 * MEBIBYTE))
        self.assertEqual(after.pods, (static, reconciled))
        self.assertEqual(static.source.controller, OwnerRef("Node", "m1"))

    def test_smaller_pods_alone_saves_nothing(self) -> None:
        """The machines don't change, so the step's cost after is its cost before."""
        pods = [placed(api_pod(f"web-{n}", 1000), "m1", workload=WEB) for n in range(1, 4)]
        today = state([pool()], [machine("m1")], pods)
        after, steps = Pipeline([SmallerPods(peaks(pods, 100, 50 * MEBIBYTE), ())]).run(today)
        self.assertEqual([(step.before, step.after, step.saving) for step in steps], [(146, 146, 0)])
        self.assertEqual(after.machines, today.machines)
