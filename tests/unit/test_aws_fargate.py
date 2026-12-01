"""Smaller pods on AWS Fargate: each pod's size, worked out by hand, which pods count, and what they save."""

from dataclasses import replace
from fractions import Fraction
from typing import Any, Mapping, Optional, Sequence, Tuple

from tests.replay.recording import Call
from tests.unit.clis import CloudTestCase, failing
from tests.unit.fleet import GIB, api_pod
from tests.unit.test_collect import node, snapshot
from tests.unit.test_fargate_prices import gb, price_read, served, vcpu
from zoorik.cloud.aws import AwsCli
from zoorik.cloud.keys import AWS
from zoorik.cloud.started import StartedCommands
from zoorik.format import cents
from zoorik.kubectl.objects import InitContainer, LimitItem, LimitRange, Owned, OwnerRef
from zoorik.kubectl.objects import Node as ApiNode
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.kubectl.usage import MEBIBYTE, ContainerKey, Peak, Usage
from zoorik.kubernetes.aws_fargate import ROW, Size, fargate_pods, given, size_for
from zoorik.kubernetes.model import ClusterId, ClusterRead, Resources
from zoorik.pricing.fargate_prices import FargatePrices, FargateRate
from zoorik.savings import Item, Kind, Place, Saving

CLUSTER = ClusterId(AWS, "123456789012", "eu-west-1", "cluster-two")
PLACE = Place(AWS, "123456789012", "eu-west-1", "cluster-two", "shop")
FARGATE = {"eks.amazonaws.com/compute-type": "fargate"}
TODO = (
    "Lower the app's requests and limits in its file to fit the new size, with 256 MiB of memory to spare. If an "
    "autoscaler follows the app's CPU or memory, raise its target too."
)
PRICES = served(vcpu("0.04048"), gb("0.004445"))
WEB = OwnerRef("Deployment", "web")
# What a pod of each size costs a month, at $0.04048 a vCPU and $0.004445 a GB an hour, over 730 hours.
QUARTER = 9.010025  # 0.25 vCPU, 0.5 GB: 730 x (0.01012 + 0.0022225)
QUARTER_1_GB = 10.63245  # 730 x (0.01012 + 0.004445)
HALF_1_GB = 18.02005  # 730 x (0.02024 + 0.004445)
ONE_2_GB = 36.0401  # 730 x (0.04048 + 0.00889)
ONE_3_GB = 39.28495  # 730 x (0.04048 + 0.013335)
ONE_5_GB = 45.77465  # 730 x (0.04048 + 0.022225)


def fargate_node(name: str) -> ApiNode:
    """Make Fargate's node for one pod, which shows room for a quarter of a vCPU and half a GB."""
    return replace(node(name, FARGATE), allocatable={"cpu": 250, "memory": 512 * MEBIBYTE, "pods": 1})


def on_fargate(
    name: str,
    size: str = "1vCPU 3GB",
    cpu: int = 1000,
    memory: int = 2 * GIB,
    controller: Optional[Tuple[str, str]] = ("ReplicaSet", "web-5d8f"),
    **changes: Any,
) -> ApiPod:
    """Make a pod on a Fargate node of its own, at a size, 1 vCPU and 3 GB for 1 vCPU and 2 GiB unless told otherwise.

    The node is named after it.
    """
    return api_pod(name, cpu, memory, controller, node=f"fargate-{name}", provisioned=size, **changes)


def used(cpu: int, memory: int, *pods: ApiPod, container: str = "app") -> Mapping[ContainerKey, Peak]:
    """Give each pod's container one peak: cpu in millicores and memory in MiB."""
    return {ContainerKey(pod.namespace, pod.name, container): Peak(cpu, memory * MEBIBYTE) for pod in pods}


def read(pods: Sequence[ApiPod], peaks: Mapping[ContainerKey, Peak], **kinds: Any) -> ClusterRead:
    """Read a cluster with pods, each on a Fargate node of its own unless it is on machine-1 or on no node."""
    nodes = [fargate_node(pod.node) for pod in pods if pod.node is not None and pod.node != "machine-1"]
    owners = (Owned("ReplicaSet", "shop", "web-5d8f", WEB), Owned("ReplicaSet", "site", "web-5d8f", WEB))
    kinds = {"owners": owners, "usage": Usage(peaks, None), **kinds}
    return ClusterRead(snapshot([node("machine-1", {}), *nodes], pods, **kinds), {})


class SizeTest(CloudTestCase):
    """A size of Fargate's."""

    def test_a_pods_size_is_the_first_that_holds_it(self) -> None:
        """Fargate adds 256 MiB, then takes the least CPU that holds the pod's, and has enough memory with it.

        1 vCPU and 2 GiB come to 2,304 MiB, so 3 GB; 8 GiB to 8,448 MiB, more than 1 vCPU has. A size is full to the
        byte: 256 MiB less than its memory fits, and a byte more doesn't.
        """
        cases: Sequence[Tuple[Resources, Optional[Size]]] = (
            ({}, Size(250, 512)),
            ({"cpu": 1000, "memory": 2 * GIB}, Size(1000, 3072)),
            ({"cpu": 1000, "memory": 8 * GIB}, Size(2000, 9216)),
            ({"cpu": 250, "memory": 256 * MEBIBYTE}, Size(250, 512)),
            ({"cpu": 251, "memory": 256 * MEBIBYTE}, Size(500, 1024)),
            ({"cpu": 250, "memory": 256 * MEBIBYTE + 1}, Size(250, 1024)),
            ({"cpu": 250, "memory": 1792 * MEBIBYTE}, Size(250, 2048)),
            ({"cpu": 250, "memory": 1792 * MEBIBYTE + 1}, Size(500, 3072)),
            ({"cpu": 500, "memory": 3840 * MEBIBYTE}, Size(500, 4096)),
            ({"cpu": 500, "memory": 3840 * MEBIBYTE + 1}, Size(1000, 5120)),
            ({"cpu": 1000, "memory": 0}, Size(1000, 2048)),
            ({"cpu": 1000, "memory": 7936 * MEBIBYTE + 1}, Size(2000, 9216)),
            ({"cpu": 2000, "memory": 0}, Size(2000, 4096)),
            ({"cpu": 2000, "memory": 16128 * MEBIBYTE + 1}, Size(4000, 17408)),
            ({"cpu": 4000, "memory": 0}, Size(4000, 8192)),
            ({"cpu": 4000, "memory": 30464 * MEBIBYTE + 1}, Size(8000, 32768)),
            ({"cpu": 8000, "memory": 0}, Size(8000, 16384)),
            ({"cpu": 8000, "memory": 61184 * MEBIBYTE + 1}, Size(16000, 65536)),
            ({"cpu": 16000, "memory": 0}, Size(16000, 32768)),
            ({"cpu": 16000, "memory": 32512 * MEBIBYTE + 1}, Size(16000, 40960)),
            ({"cpu": 16000, "memory": 122624 * MEBIBYTE}, Size(16000, 122880)),
            ({"cpu": 16000, "memory": 122624 * MEBIBYTE + 1}, None),
            ({"cpu": 16001, "memory": 0}, None),
        )
        for request, size in cases:
            with self.subTest(request):
                self.assertEqual(size_for(request), size)

    def test_a_sizes_cost_is_its_cpu_and_its_memory_over_730_hours(self) -> None:
        """1 vCPU and 3 GB: 730 x (0.04048 + 3 x 0.004445) = 730 x 0.053815 = $39.28; the others as above."""
        rate = FargateRate(0.04048, 0.004445)
        sizes = {
            Size(250, 512): QUARTER,
            Size(250, 1024): QUARTER_1_GB,
            Size(500, 1024): HALF_1_GB,
            Size(1000, 2048): ONE_2_GB,
            Size(1000, 3072): ONE_3_GB,
            Size(1000, 5120): ONE_5_GB,
        }
        for size, month in sizes.items():
            with self.subTest(str(size)):
                self.assertAlmostEqual(size.month(rate), month, 9)

    def test_the_size_fargate_gave_is_read_from_the_pod(self) -> None:
        """A GB is 1,024 MiB; a text of another form gives none."""
        texts = {
            "0.25vCPU 0.5GB": Size(250, 512),
            "0.5vCPU 1.0GB": Size(500, 1024),
            "16vCPU 120GB": Size(16000, 122880),
            "": None,
            "1vCPU": None,
            "1vCPU 2GB 20GB": None,
            "1.vCPU 2GB": None,
        }
        for text, size in texts.items():
            with self.subTest(text):
                self.assertEqual(given(api_pod("web-1", provisioned=text)), size)


class FargatePodsTest(CloudTestCase):
    """fargate_pods."""

    def saving(self, *reads: ClusterRead, prices: Optional[Call] = PRICES) -> Saving:
        """Count the pods of clusters, each at the next of cluster-two's names; prices None for no price read at all."""
        host, runner = self.host([] if prices is None else [prices])
        clusters = [(replace(CLUSTER, name=f"cluster-{n}" if n else CLUSTER.name), r) for n, r in enumerate(reads)]
        found = fargate_pods(clusters, FargatePrices(AwsCli(host, StartedCommands())))
        self.assertEqual(len(runner.runs), 0 if prices is None else 1)
        return found

    def only(self, *pods: ApiPod, peaks: Mapping[ContainerKey, Peak], **kinds: Any) -> Tuple[str, float]:
        """Count the pods of a cluster that has one item, and give its change and its dollars to the cent."""
        found = self.saving(read(pods, peaks, **kinds))
        self.assertEqual((len(found.items), found.unread), (1, ()))
        return found.items[0].change, cents(found.items[0].dollars)

    def none(self, *pods: ApiPod, peaks: Mapping[ContainerKey, Peak], **kinds: Any) -> Tuple[str, ...]:
        """Count the pods of a cluster whose prices nothing needs, and give what isn't counted."""
        found = self.saving(read(pods, peaks, **kinds), prices=None)
        self.assertEqual(found.items, ())
        return found.unread

    def test_an_apps_pods_save_what_their_smaller_size_costs_less(self) -> None:
        """Two pods use 100m and 200 MiB, so they ask 110m and 220 MiB: with 256 MiB more, 0.25 vCPU and 0.5 GB.

        Each saves $39.28495 - $9.010025 = $30.274925, and both $60.54985, $61 a month.
        """
        pods = (on_fargate("web-1"), on_fargate("web-2"))
        found = self.saving(read(pods, used(100, 200, *pods)))
        change = "2 pods from 1 vCPU and 3 GB to 0.25 vCPU and 0.5 GB"
        dollars = found.items[0].dollars
        self.assertEqual(found, Saving(ROW, "", TODO, (Item(Kind.WORKLOAD, "web", PLACE, change, dollars),)))
        self.assertEqual(ROW, "Fargate pods made smaller (EKS)")
        self.assertAlmostEqual(dollars, 60.54985, 9)
        self.assertEqual(found.month, 61)

    def test_each_namespaces_app_is_an_item_of_its_own(self) -> None:
        """One of two pods in shop and one in site, both of a Deployment named web: the larger saving is first."""
        pods = (on_fargate("web-1"), replace(on_fargate("web-2"), namespace="site"), on_fargate("web-3"))
        items = self.saving(read(pods, used(100, 200, *pods))).items
        self.assertEqual([(item.name, item.place.namespace) for item in items], [("web", "shop"), ("web", "site")])
        self.assertEqual([cents(item.dollars) for item in items], [60.55, 30.27])

    def test_start_up_containers_shrink_too(self) -> None:
        """The start-up container's 1 vCPU and 4 GiB make the pod 1 vCPU and 5 GB (4,096 + 256 MiB) today.

        After, it asks what the app does, 110m and 220 MiB: $45.77465 - $9.010025 = $36.764625.
        """
        setup = InitContainer("setup", {"cpu": 1000, "memory": 4 * GIB}, {}, (), False)
        pod = on_fargate("web-1", "1vCPU 5GB", 250, 256 * MEBIBYTE, init_containers=(setup,))
        change = "1 pod from 1 vCPU and 5 GB to 0.25 vCPU and 0.5 GB"
        self.assertEqual(self.only(pod, peaks=used(100, 200, pod)), (change, 36.76))

    def test_one_request_holds_an_apps_busiest_pod_wherever_it_runs(self) -> None:
        """One pod of the app is on a machine and uses 900m and 200 MiB, so all ask 990m and 220 MiB.

        The one on Fargate, which uses 100m, gets 1 vCPU and 2 GB: $39.28495 - $36.0401 = $3.24485. The one on the
        machine, and one that isn't placed yet, count for nothing.
        """
        far, near = on_fargate("web-1"), replace(on_fargate("web-2"), node="machine-1")
        waiting = replace(on_fargate("web-3"), node=None)
        peaks = {**used(100, 200, far), **used(900, 200, near)}
        self.assertEqual(
            self.only(far, near, waiting, peaks=peaks), ("1 pod from 1 vCPU and 3 GB to 1 vCPU and 2 GB", 3.24)
        )

    def test_a_pod_that_grows_counts_against_its_app(self) -> None:
        """Both use 400m and 200 MiB, so both ask 440m and 220 MiB: 0.5 vCPU and 1 GB, whatever room their nodes show.

        One saves $39.28495 - $18.02005 = $21.2649, and the other costs $18.02005 - $9.010025 = $9.010025 more.
        """
        large, small = on_fargate("web-1"), on_fargate("web-2", "0.25vCPU 0.5GB", 250, 256 * MEBIBYTE)
        change = "1 pod from 1 vCPU and 3 GB to 0.5 vCPU and 1 GB; 1 pod from 0.25 vCPU and 0.5 GB to 0.5 vCPU and 1 GB"
        self.assertEqual(self.only(large, small, peaks=used(400, 200, large, small)), (change, 12.25))
        self.assertEqual(self.saving(read([small], used(400, 200, small))).items, ())

    def test_a_request_stays_within_the_namespaces_limits(self) -> None:
        """An app that has to ask for 300m keeps 0.5 vCPU and gets 1 GB: $39.28495 - $18.02005 = $21.2649.

        So does one whose start-up container may limit itself to 4 times its request at most: limited to 2 vCPUs, it
        asks for 500m. $45.77465 - $18.02005 = $27.7546.
        """
        pod = on_fargate("web-1")
        limits = (LimitRange("shop", (LimitItem("Container", {"cpu": 300}, {}, {}),)),)
        change = "1 pod from 1 vCPU and 3 GB to 0.5 vCPU and 1 GB"
        self.assertEqual(self.only(pod, peaks=used(100, 200, pod), limit_ranges=limits), (change, 21.26))
        setup = InitContainer("setup", {"cpu": 1000, "memory": 4 * GIB}, {"cpu": 2000}, (), False)
        pod = on_fargate("web-1", "1vCPU 5GB", 250, 256 * MEBIBYTE, init_containers=(setup,))
        limits = (LimitRange("shop", (LimitItem("Container", {}, {}, {"cpu": Fraction(4)}),)),)
        change = "1 pod from 1 vCPU and 5 GB to 0.5 vCPU and 1 GB"
        self.assertEqual(self.only(pod, peaks=used(100, 200, pod), limit_ranges=limits), (change, 27.75))

    def test_a_sidecar_that_fargate_counts_for_less_never_makes_it_overstate(self) -> None:
        """The app asks 900m and 2 GiB and its sidecar 200m: 1,100m, so 2 vCPU if Fargate adds them, and it gave 1.

        They use 100m and 200 MiB, and 100m and 100 MiB, so they ask 220m and 330 MiB in all: 0.25 vCPU and, with 256
        MiB more, 1 GB. From the size it has that saves $39.28495 - $10.63245 = $28.6525.
        """
        sidecar = InitContainer("proxy", {"cpu": 200}, {}, (), True)
        pod = on_fargate("web-1", cpu=900, init_containers=(sidecar,))
        peaks = {**used(100, 200, pod), **used(100, 100, pod, container="proxy")}
        self.assertEqual(self.only(pod, peaks=peaks), ("1 pod from 1 vCPU and 3 GB to 0.25 vCPU and 1 GB", 28.65))

    def test_a_pod_that_needs_its_size_saves_nothing(self) -> None:
        """One with no reading, one that uses what it asks for, and one that would ask more than Fargate has.

        910m x 1.1 is 1,001m, so 2 vCPU: more. 15,000m x 1.1 is 16,500m.
        """
        unread, small = on_fargate("web-1"), on_fargate("web-1", "0.25vCPU 0.5GB", 250, 256 * MEBIBYTE)
        huge = on_fargate("web-1", "16vCPU 120GB", 16000, 119 * GIB)
        self.assertEqual(self.none(unread, peaks={}), ())
        self.assertEqual(self.none(small, peaks=used(200, 200, small)), ())
        self.assertEqual(self.none(huge, peaks=used(15000, 200, huge)), ())
        busy = on_fargate("web-1")
        self.assertEqual(self.saving(read([busy], used(910, 200, busy))), Saving(ROW, "", TODO, ()))

    def test_only_a_controller_that_keeps_its_pods_tells_their_hours(self) -> None:
        """A ReplicaSet, a StatefulSet and a ReplicationController do. A Job and an operator don't, nor does no one."""
        for kind in ("StatefulSet", "ReplicationController"):
            with self.subTest(kind):
                pod = on_fargate("db-0", controller=(kind, "db"))
                change = "1 pod from 1 vCPU and 3 GB to 0.25 vCPU and 0.5 GB"
                self.assertEqual(self.only(pod, peaks=used(100, 200, pod)), (change, 30.27))
        others = (("Job", "report-1"), ("EphemeralRunner", "runner-1"), None)
        pods = [on_fargate(f"one-{n}", controller=controller) for n, controller in enumerate(others)]
        why = 'of cluster "cluster-two" in eu-west-1: hours a month not known'
        self.assertEqual(self.none(*pods, peaks=used(100, 200, *pods)), (f"3 Fargate pods {why}",))
        self.assertEqual(self.none(pods[0], peaks=used(100, 200, pods[0])), (f"1 Fargate pod {why}",))

    def test_a_size_the_requests_do_not_explain_is_not_counted(self) -> None:
        """None given, one of more CPU or of more memory than the requests lead to, and requests too large for any.

        1 vCPU and 4 GiB lead to 1 vCPU and 5 GB, and 1 vCPU and 2 GiB to 1 vCPU and 3 GB.
        """
        pods = [
            on_fargate("web-1", ""),
            on_fargate("web-2", "2vCPU 4GB", memory=4 * GIB),
            on_fargate("web-3", "1vCPU 4GB"),
            on_fargate("web-4", "16vCPU 120GB", 17000),
        ]
        why = '4 Fargate pods of cluster "cluster-two" in eu-west-1: size for smaller requests not known'
        self.assertEqual(self.none(*pods, peaks=used(100, 200, *pods)), (why,))

    def test_usage_that_was_not_read_leaves_the_clusters_pods_out(self) -> None:
        """The reason is the cluster's; a pod whose hours aren't known is left out for that all the same."""
        pods = (on_fargate("web-1"), on_fargate("job-1", controller=("Job", "job")), on_fargate("web-2"))
        usage = Usage({}, "metrics-server is not installed")
        cluster = 'of cluster "cluster-two" in eu-west-1'
        self.assertEqual(
            self.none(*pods, peaks={}, usage=usage),
            (
                f"1 Fargate pod {cluster}: hours a month not known",
                f"2 Fargate pods {cluster}: usage not read: metrics-server is not installed",
            ),
        )

    def test_a_cluster_with_no_fargate_node_has_nothing_to_count(self) -> None:
        """Its pods are on machines; nothing is read for it, and nothing is named, though its usage wasn't read."""
        pod = replace(on_fargate("web-1"), node="machine-1")
        self.assertEqual(self.none(pod, peaks={}, usage=Usage({}, "metrics-server is not installed")), ())

    def test_prices_that_cannot_be_read_are_named_once(self) -> None:
        """Two clusters of a region, one read of its prices, and one reason: none listed, or the failure's."""
        pod = on_fargate("web-1")
        clusters = (read([pod], used(100, 200, pod)), read([pod], used(100, 200, pod)))
        denied = "An error occurred (AccessDeniedException) when calling the GetProducts operation: not authorized"
        cases = (
            (served(vcpu("0.04048")), "no Fargate list price in eu-west-1"),
            (failing(price_read("eu-west-1"), denied), "Fargate prices not readable for eu-west-1: access denied"),
        )
        for call, why in cases:
            with self.subTest(why):
                self.assertEqual(self.saving(*clusters, prices=call), Saving(ROW, "", TODO, (), (why,)))

    def test_each_clusters_apps_are_counted_at_its_regions_prices(self) -> None:
        """Two clusters with one pod each: an item each, $30.274925, and $60.54985 in all from one price read."""
        pod = on_fargate("web-1")
        found = self.saving(read([pod], used(100, 200, pod)), read([pod], used(100, 200, pod)))
        self.assertEqual([item.place.cluster for item in found.items], ["cluster-two", "cluster-1"])
        self.assertEqual(found.month, 61)
