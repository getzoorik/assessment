"""What the Kubernetes part prices a cluster's machines at, the kinds of disk their types take, and a pool's lines."""

import threading
import unittest
from dataclasses import replace
from datetime import timedelta
from fractions import Fraction
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from tests.replay.clusters import READ_AT
from tests.replay.fake_cloud import CapturingConsole
from tests.unit.fleet import APPS, GIB, TYPE, Costs, api_pod, cluster_result, disk, machine, placed, pool, state
from tests.unit.test_broken_apps import searched_twice
from tests.unit.test_cheaper_types import kind
from tests.unit.test_collect import NO_VOLUMES, TYPE_LABEL, aks_read, node
from zoorik.cloud.keys import AWS, AZURE
from zoorik.console import Progress
from zoorik.environment import OFF_ROW, Labels
from zoorik.errors import AssessmentError
from zoorik.kubectl.api import Namespaces, Storage
from zoorik.kubectl.objects import (
    ADDON_MODE,
    CsiNode,
    InitContainer,
    LimitItem,
    LimitRange,
    Namespace,
    OwnerRef,
    PersistentVolumeClaim,
    Waiting,
)
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.kubectl.usage import ContainerKey, Peak, SampleWindow, Usage
from zoorik.kubernetes.allocatable import TypeRoom
from zoorik.kubernetes.assessment import (
    ClusterCloud,
    KubernetesAssessment,
    Price,
    PriceKey,
    Reading,
    assess,
    equipped,
    line_results,
    may_have_prices,
    not_on_spot,
    offered,
    part_one,
    rated,
    read_line,
    types_of,
)
from zoorik.kubernetes.catalogue import AZURE_DISK, PREMIUM, SPOT_NODE, ULTRA
from zoorik.kubernetes.collect import collect
from zoorik.kubernetes.discovery import Found
from zoorik.kubernetes.extras import Extra
from zoorik.kubernetes.facts import Facts, Off
from zoorik.kubernetes.model import (
    ClusterId,
    ClusterRead,
    ClusterResult,
    Hold,
    KubernetesResult,
    Rate,
    StepResult,
    Unread,
)
from zoorik.kubernetes.placement import ARCH_LABEL, OS_LABEL
from zoorik.kubernetes.steps.broken_apps import CRASHING
from zoorik.kubernetes.steps.cheaper_types import Candidate, Planned
from zoorik.kubernetes.steps.part_search import Part
from zoorik.pricing.machines import AllDay, Capacity, System
from zoorik.savings import DIRECT, INDIRECT, Item, Kind, Place, Saving

REGION = "westeurope"
CLUSTER = ClusterId(AZURE, "sub-one", REGION, "cluster-one")
OTHER_TYPE = "Standard_E4s_v5"
NO_PRICE = f"no list price for {OTHER_TYPE} in westeurope"
NO_SPOT_PRICE = f"no spot price for {TYPE} in westeurope"
OTHER_SYSTEM = "only Linux and Windows machines are priced"


def prices(regular: Price, spot: Price) -> Dict[PriceKey, Price]:
    """Price the default type, and the other type at nothing."""
    return {
        (AZURE, REGION, TYPE, Capacity.REGULAR, System.LINUX): regular,
        (AZURE, REGION, TYPE, Capacity.SPOT, System.LINUX): spot,
        (AZURE, REGION, OTHER_TYPE, Capacity.REGULAR, System.LINUX): NO_PRICE,
        (AZURE, REGION, OTHER_TYPE, Capacity.SPOT, System.LINUX): NO_PRICE,
    }


def reading_of(source: ClusterRead, *says: str) -> Reading:
    """Give the reading of a cluster that stops whole, and whose tags say nothing, or whether it is production."""
    facts = Facts(Labels((says,), False), None, None, 0.0, True, None, Off.STOPPED)
    return Reading(CLUSTER, source, collect(CLUSTER, source), facts)


def using(pods: Sequence[ApiPod]) -> Mapping[ContainerKey, Peak]:
    """Give each pod's app the peak that its request holds: the request / 1.1, rounded down."""
    return {
        ContainerKey(pod.namespace, pod.name, app.name): Peak(
            app.requests["cpu"] * 10 // 11, app.requests["memory"] * 10 // 11
        )
        for pod in pods
        for app in pod.containers
    }


class Listed:
    """A cloud's clusters, listed when the other cloud's are being listed too."""

    def __init__(self, both: threading.Barrier, scope: str) -> None:
        """Wait at both; scope's clusters can't be listed, and one scope has none."""
        self._both = both
        self._unread = Unread(AZURE, scope, "access denied")

    def clusters(self, progress: Progress) -> Found:
        """Wait for the other cloud, then list."""
        self._both.wait()
        return Found((), (), (), (self._unread,), 1, {})


class DiscoveryTest(unittest.TestCase):
    """The clouds whose clusters are listed."""

    def test_both_clouds_are_listed_side_by_side_and_their_lines_keep_the_clouds_order(self) -> None:
        """A cloud's own lines stand together, whichever cloud answers first."""
        both = threading.Barrier(2, timeout=10)
        none: Any = None
        clouds = [
            ClusterCloud(key, Listed(both, scope), none, none, none, lambda _clusters: ())
            for key, scope in ((AZURE, "sub-one"), (AWS, "eu-west-1"))
        ]
        console = CapturingConsole()
        KubernetesAssessment(clouds, SampleWindow(0), console.part("Kubernetes")).run()
        self.assertEqual(
            console.lines["Kubernetes"],
            [
                "Subscription sub-one: clusters not listed, access denied",
                "1 subscription with no AKS clusters.",
                "Region eu-west-1: clusters not listed, access denied",
                "1 region with no EKS clusters.",
            ],
        )


class ReadLineTest(unittest.TestCase):
    """read_line: what the run says it read of a cluster."""

    def test_a_node_that_came_for_the_read_alone_is_not_counted(self) -> None:
        """Two nodes were there before the read, and a third came for it."""
        nodes = [node(f"node-{number}", {}) for number in range(3)]
        read = aks_read(nodes, passing=frozenset({"node-2"}))
        cluster = ClusterId(AZURE, "sub-one", "westeurope", "cluster-one")
        self.assertEqual(read_line(cluster, read), "Cluster cluster-one (westeurope): 2 nodes, 0 pods")


class RatedTest(unittest.TestCase):
    """rated gives each machine what it costs, or why it has no price."""

    def test_a_machine_costs_its_list_price_and_a_regular_one_may_run_at_its_spot_price(self) -> None:
        """At $0.20 regular and $0.08 spot: a regular machine may run spot, and one on spot costs $0.08 as it is."""
        machines = [machine("m1", hourly=None), machine("m2", hourly=None, capacity=Capacity.SPOT)]
        found = rated(CLUSTER, state([pool()], machines, []), prices(0.2, 0.08), Costs())
        self.assertEqual([each.rate for each in found.machines], [Rate(0.2, spot=0.08), Rate(0.08)])

    def test_a_machine_costs_its_own_disk_and_its_fee_too(self) -> None:
        """A disk of $21.68 a month, 19.50 on gp3, a fee of 4 x 0.00941 an hour, and one with no price on its 4 vCPUs.

        730 x (0.20 + 0.03764) + 21.68 = 173.4772 + 21.68 = $195.1572.
        """
        costs = Costs({TYPE: Extra(21.68, 0.03764, (0, 4), 19.5)})
        (found,) = rated(CLUSTER, state([pool()], [machine("m1", hourly=None)], []), prices(0.2, 0.08), costs).machines
        self.assertEqual(found.rate, Rate(0.2, 0.03764, 21.68, 0.08, (0, 4), 19.5))
        assert found.rate is not None
        self.assertAlmostEqual(found.rate.month, 195.1572)

    def test_a_machine_says_what_keeps_it_charged_for(self) -> None:
        """As its pool does; one in another pool is charged for only while it runs."""
        machines = [machine("m1", hourly=None), machine("m2", hourly=None, pool="node pool other")]
        costs = Costs(holds={APPS: Hold.RESERVATION})
        found = rated(CLUSTER, state([pool()], machines, []), prices(0.2, 0.08), costs)
        self.assertEqual([each.hold for each in found.machines], [Hold.RESERVATION, None])

    def test_a_type_with_no_spot_price_has_its_list_price_alone(self) -> None:
        """Nothing is spot for it, and nothing is wrong with its price."""
        found = rated(CLUSTER, state([pool()], [machine("m1", hourly=None)], []), prices(0.2, NO_SPOT_PRICE), Costs())
        self.assertEqual([(each.rate, each.note) for each in found.machines], [(Rate(0.2), "")])

    def test_a_windows_machine_costs_the_price_of_windows_and_runs_at_no_spot_price(self) -> None:
        """At $0.40 regular, whatever Linux costs; one that is on spot costs $0.18 there.

        Where its price holds Linux, as with a licence of the customer's, it is that of a Linux machine.
        """
        listed = prices(0.2, 0.08)
        listed[(AZURE, REGION, TYPE, Capacity.REGULAR, System.WINDOWS)] = 0.4
        listed[(AZURE, REGION, TYPE, Capacity.SPOT, System.WINDOWS)] = 0.18
        windows = {OS_LABEL: "windows"}
        machines = [machine("m1", labels=windows), machine("m2", labels=windows, capacity=Capacity.SPOT)]
        today = state([pool()], machines, [])
        for system, rates in (
            (System.WINDOWS, [Rate(0.4), Rate(0.18)]),
            (System.LINUX, [Rate(0.2, spot=0.08), Rate(0.08)]),
        ):
            with self.subTest(system):
                found = rated(CLUSTER, today, listed, Costs(windows=system))
                self.assertEqual([each.rate for each in found.machines], rates)

    def test_a_machine_whose_system_is_not_known_says_why(self) -> None:
        """And has no price; one that can have none anyway keeps its own reason."""
        windows = {OS_LABEL: "windows"}
        machines = [machine(f"m{n}", labels=windows, hourly=None, note=note) for n, note in enumerate(("", "other"))]
        found = rated(
            CLUSTER, state([pool()], machines, []), prices(0.2, 0.08), Costs(windows="its licence isn't priced")
        )
        self.assertEqual(
            [(each.rate, each.note) for each in found.machines], [(None, "its licence isn't priced"), (None, "other")]
        )

    def test_a_machine_with_no_price_says_why(self) -> None:
        """Its type has none in the list, its node gave a reason, or its type or its way of buying isn't known."""
        machines = [
            machine("m1", hourly=None, machine_type=OTHER_TYPE),
            machine("m2", hourly=None, note=OTHER_SYSTEM),
            machine("m3", hourly=None, machine_type=None),
            machine("m4", hourly=None, capacity=None),
        ]
        found = rated(CLUSTER, state([pool()], machines, []), prices(0.2, 0.08), Costs())
        self.assertEqual(
            [(each.rate, each.note) for each in found.machines],
            [(None, NO_PRICE), (None, OTHER_SYSTEM), (None, ""), (None, "")],
        )


class EquippedTest(unittest.TestCase):
    """equipped gives each machine the kinds of disk its type takes."""

    def test_a_machine_takes_what_its_type_does_and_what_its_pods_use(self) -> None:
        """A type with PremiumIO gives premium disks; a type without, one not listed and one unnamed give no more."""
        types = {each.name.lower(): each for each in (kind(TYPE), kind(OTHER_TYPE, premium_io=False))}
        machines = [
            machine("m1", gives=frozenset({ULTRA})),
            machine("m2", machine_type=OTHER_TYPE),
            machine("m3", machine_type="Standard_E8s_v5", gives=frozenset({PREMIUM})),
            machine("m4", machine_type=None),
        ]
        found = equipped(state([pool()], machines, []), types)
        self.assertEqual([each.gives for each in found.machines], [{PREMIUM, ULTRA}, set(), {PREMIUM}, set()])

    def test_a_pod_with_a_premium_disk_may_move_to_a_size_that_takes_one(self) -> None:
        """db-0 (a Premium SSD) on a $0.20 machine, web-0 on a $0.10 one whose type takes premium disks: $219 to $73.

        When the types can't be read, nothing says that the $0.10 machine takes one, so web-0 joins db-0: $146.
        """
        names = {"aks-db-0": (TYPE, "db"), "aks-apps-0": (OTHER_TYPE, "apps")}
        nodes = [
            node(name, {TYPE_LABEL: machine_type, "kubernetes.azure.com/agentpool": each})
            for name, (machine_type, each) in names.items()
        ]
        storage = Storage(
            (PersistentVolumeClaim("shop", "data-db-0", "pv"),),
            (disk("pv", "Premium_LRS"),),
            tuple(CsiNode(name, {AZURE_DISK: 8}) for name in names),
            None,
        )
        pods = [api_pod("db-0", claims=("data-db-0",), node="aks-db-0"), api_pod("web-0", node="aks-apps-0")]
        source = aks_read(nodes, pods, storage=storage)
        reading = reading_of(source)
        hourly = {
            **prices(0.2, NO_SPOT_PRICE),
            (AZURE, REGION, OTHER_TYPE, Capacity.REGULAR, System.LINUX): 0.1,
        }
        types = {each.name.lower(): each for each in (kind(TYPE), kind(OTHER_TYPE))}
        found = [assess(reading, listed, hourly, Planned({}, ()), Costs()) for listed in (types, {})]
        self.assertEqual([(each.today, each.after) for each in found], [(219, 73), (219, 146)])

    def test_a_region_whose_types_were_not_read_has_none(self) -> None:
        """Types that couldn't be read, and those of a region no pool needed, add nothing."""
        types = {TYPE.lower(): kind(TYPE)}
        key = (AZURE, "sub-one", REGION)
        self.assertEqual(types_of(CLUSTER, {key: types}), types)
        self.assertEqual(types_of(CLUSTER, {key: AssessmentError("denied")}), {})
        self.assertEqual(types_of(CLUSTER, {}), {})


class OfferedTest(unittest.TestCase):
    """The spot prices of the types that a region has spot machines of."""

    def test_a_type_with_no_spot_machines_has_the_reason_in_place_of_its_spot_price(self) -> None:
        """Its regular price holds, and so do both in a region where the type has them, or whose types weren't read."""
        types = {TYPE.lower(): kind(TYPE, lacks=frozenset({SPOT_NODE})), OTHER_TYPE.lower(): kind(OTHER_TYPE)}
        before: Dict[PriceKey, Price] = {
            (AZURE, region, name, capacity, System.LINUX): hourly
            for region in (REGION, "northeurope", "eastus")
            for name in (TYPE, OTHER_TYPE)
            for capacity, hourly in ((Capacity.REGULAR, 0.2), (Capacity.SPOT, 0.05))
        }
        found = offered(
            before,
            {
                (AZURE, "sub-one", REGION): types,
                (AZURE, "sub-one", "northeurope"): {TYPE.lower(): kind(TYPE)},
                (AZURE, "sub-one", "eastus"): AssessmentError("denied"),
            },
        )
        none = f"no spot machines of {TYPE} in westeurope"
        self.assertEqual(found, {**before, (AZURE, REGION, TYPE, Capacity.SPOT, System.LINUX): none})


class AssessTest(unittest.TestCase):
    """The steps a cluster runs through."""

    def test_the_cluster_is_one_big_pool_of_todays_machines(self) -> None:
        """Pods tied to their pools: seven of 0.5 cores on a2 (8 cores, $219), four of 1.1 on b1 (8 cores, $365).

        a1 (4 cores, $73) is empty. Spare machines packs a's 3.5 cores on a1, so a2 goes: $657 to $438. In one big pool
        a2 comes back and holds all 7.9 cores, so a1 and b1 go: $219.
        """
        hourly = {"A1": 0.1, "A2": 0.3, "B1": 0.5}
        cores = {"A1": 4, "A2": 8, "B1": 8}
        agent_pool = "kubernetes.azure.com/agentpool"
        nodes = [
            replace(
                node(name.lower(), {TYPE_LABEL: name, agent_pool: name[0].lower()}),
                allocatable={"cpu": number * 1000, "memory": 16 * 2**30, "pods": 110},
            )
            for name, number in cores.items()
        ]
        pods = [api_pod(f"a-{n}", 500, node="a2", node_selector={agent_pool: "a"}) for n in range(7)]
        pods += [api_pod(f"b-{n}", 1100, node="b1", node_selector={agent_pool: "b"}) for n in range(4)]
        source = aks_read(nodes, pods)
        listed: Dict[PriceKey, Price] = {}
        for name, price in hourly.items():
            listed[(AZURE, REGION, name, Capacity.REGULAR, System.LINUX)] = price
            listed[(AZURE, REGION, name, Capacity.SPOT, System.LINUX)] = f"no spot price for {name} in westeurope"
        result = assess(reading_of(source), {}, listed, Planned({}, ()), Costs())
        figures = [(each.name, each.before, each.after) for each in result.steps if each.saving]
        self.assertEqual(figures, [("Spare machines", 657, 438), ("One big pool", 438, 219)])

    def test_each_machines_own_disk_goes_with_it_and_what_could_not_be_read_is_named(self) -> None:
        """Two machines at $0.20 with a P10 of $21.68, a pod of 1 core on each: 2 x 167.68 = $335 to $168.

        Without the disks it is $292 to $146.
        """
        nodes = [node(name, {TYPE_LABEL: TYPE, "kubernetes.azure.com/agentpool": "apps"}) for name in ("m1", "m2")]
        source = aks_read(nodes, [api_pod("x", 1000, node="m1"), api_pod("y", 1000, node="m2")])
        reading = reading_of(source)
        hourly = prices(0.2, NO_SPOT_PRICE)
        costs = Costs({TYPE: Extra(21.68)}, ("machine disks not known for 1 machine",))
        found = [assess(reading, {}, hourly, Planned({}, ()), each) for each in (costs, Costs())]
        self.assertEqual([(each.today, each.after) for each in found], [(335, 168), (292, 146)])
        spot = f"fewer than 20% of the machines on spot: {NO_SPOT_PRICE}"
        self.assertEqual([each.cost_notes for each in found], [(*costs.notes, spot), (spot,)])

    def test_windows_machines_are_in_todays_cost_and_packed_by_the_customer(self) -> None:
        """A Linux machine at $0.20, and two Windows ones at $0.40 with 1 core each: 146 + 584, which Part 1 leaves.

        The two Windows ones go to one: $292. The one whose licence isn't priced is in no cost, and the row names it.
        """
        agent_pool = "kubernetes.azure.com/agentpool"
        nodes = [node("m1", {TYPE_LABEL: TYPE, agent_pool: "apps"})]
        nodes += [node(f"w{n}", {TYPE_LABEL: TYPE, agent_pool: "win", OS_LABEL: "windows"}) for n in (1, 2)]
        pods = [api_pod(f"on-{each.name}", 1000, node=each.name) for each in nodes]
        source = aks_read(nodes, pods)
        listed = {**prices(0.2, NO_SPOT_PRICE), (AZURE, REGION, TYPE, Capacity.REGULAR, System.WINDOWS): 0.4}
        listed[(AZURE, REGION, TYPE, Capacity.SPOT, System.WINDOWS)] = NO_SPOT_PRICE
        reading = reading_of(source)
        result = assess(reading, {}, listed, Planned({}, ()), Costs())
        (row,) = [row for row in result.manual if row.row == "Spare Windows machines"]
        self.assertEqual((result.today, result.after), (730, 730))
        self.assertEqual((result.windows_machines, result.gpu_machines), (2, 0))
        self.assertEqual([(each.change, each.dollars) for each in row.items], [("2 machines to 1", 292)])
        unpriced = assess(reading, {}, listed, Planned({}, ()), Costs(windows="its licence isn't priced"))
        (row,) = [row for row in unpriced.manual if row.row == "Spare Windows machines"]
        self.assertEqual((unpriced.today, unpriced.windows_machines), (146, 0))
        self.assertEqual((row.items, row.unread), ((), ("Windows machines: their licence isn't priced",)))

    def test_a_gpu_machine_is_counted_where_it_has_a_price(self) -> None:
        """Of one on Linux, one on Windows and one with no price, two; the Windows one is no Windows machine to pack."""
        agent_pool = "kubernetes.azure.com/agentpool"
        types = {"linux": TYPE, "windows": TYPE, "unpriced": OTHER_TYPE}
        nodes = [
            replace(
                node(name, {TYPE_LABEL: each, agent_pool: name, OS_LABEL: "windows" if name == "windows" else "linux"}),
                allocatable={"cpu": 4000, "memory": 16 * 2**30, "pods": 110, "nvidia.com/gpu": 1},
            )
            for name, each in types.items()
        ]
        source = aks_read(nodes, [api_pod("train", node="linux")])
        listed = prices(0.2, 0.08)
        listed[(AZURE, REGION, TYPE, Capacity.REGULAR, System.WINDOWS)] = 0.4
        listed[(AZURE, REGION, TYPE, Capacity.SPOT, System.WINDOWS)] = 0.18
        result = assess(reading_of(source), {}, listed, Planned({}, ()), Costs())
        self.assertEqual((result.gpu_machines, result.windows_machines), (2, 0))
        (row,) = [row for row in result.manual if row.row == "Cheaper GPU machines"]
        self.assertEqual(row.unread, ("GPU machines: their GPU isn't known to be whole",))

    def test_the_machines_that_run_all_day_are_those_after_every_step(self) -> None:
        """Five machines that three cores each fill. With a spot price one of them, 20%, is on spot, and four are left.

        A cluster with no apps keeps none, unless something that tells couldn't be read, as another row counts it whole.
        Those that may be on a host are named, but not there.
        """
        nodes = [
            node(f"m{number}", {TYPE_LABEL: TYPE, "kubernetes.azure.com/agentpool": "apps"}) for number in range(5)
        ]
        web = [api_pod(f"web-{each.name}", 3000, node=each.name, controller=("StatefulSet", "web")) for each in nodes]
        dns = [replace(each, namespace="kube-system") for each in web]
        unsure, hosts = Costs(holds={APPS: Hold.UNKNOWN}), "5 machines not in the 1-year commitment: may be on a"
        read, unread = NO_VOLUMES, replace(NO_VOLUMES, reason="denied")
        for pods, storage, spot, costs, number, note in (
            (web, read, NO_SPOT_PRICE, Costs(), 5, ()),
            (web, read, 0.05, Costs(), 4, ()),
            (web, read, NO_SPOT_PRICE, unsure, 0, (f"{hosts} dedicated host",)),
            (dns, read, NO_SPOT_PRICE, Costs(), 0, ()),
            (dns, read, NO_SPOT_PRICE, unsure, 0, ()),
            (dns, unread, NO_SPOT_PRICE, Costs(), 5, ()),
        ):
            with self.subTest(number=number, spot=spot):
                source = aks_read(nodes, pods, storage=storage)
                reading = reading_of(source)
                result = assess(reading, {}, prices(0.2, spot), Planned({}, ()), costs)
                expected = AllDay(AZURE, REGION, TYPE, number, System.LINUX)
                self.assertEqual(result.all_day, (expected,) if number else ())
                self.assertEqual(tuple(each for each in result.cost_notes if "on spot" not in each), note)

    def test_a_cluster_that_isnt_production_goes_off_in_the_last_row_and_is_committed_to_no_machine(self) -> None:
        """Three machines at $146 that three cores each fill, 108 of the week's 168 hours: 438 x 108 / 168 is $282."""
        nodes = [node(f"m{n}", {TYPE_LABEL: TYPE, "kubernetes.azure.com/agentpool": "apps"}) for n in range(3)]
        started = READ_AT - timedelta(days=2)
        pods = [
            api_pod(f"web-{each.name}", 3000, node=each.name, controller=("StatefulSet", "web"), started=started)
            for each in nodes
        ]
        source = aks_read(nodes, pods, namespaces=Namespaces((Namespace("shop", {}),), None))
        for says, expected, machines in (("dev", [282], []), ("live", [], [3])):
            with self.subTest(says):
                reading = reading_of(source, says)
                result = assess(reading, {}, prices(0.2, NO_SPOT_PRICE), Planned({}, ()), Costs())
                row = result.manual[-1]
                self.assertEqual((row.row, [item.dollars for item in row.items]), (OFF_ROW, expected))
                self.assertEqual([each.count for each in result.all_day], machines)

    def test_the_big_pool_is_packed_before_the_search_and_again_after_it(self) -> None:
        """A pod on a regular machine of 4 cores at $0.20, $146, and one on a spot machine of 4 at $0.10, $73.

        Pods of 1 core each: one machine holds both, the spot one, $73, and the search moves it to two of S, 1.2 cores
        at $0.036, 52.56 a month. Of 1 and 3.9 cores, no machine holds both until the search has moved the spot one to
        L, 7.8 cores at $0.06, 43.8 a month: 146 + 44 = $190, and then L holds both, $44.
        """
        small = [("One big pool", 219, 73), ("Cheaper machine types", 73, 53)]
        self.assertEqual(self.regular_and_spot(1000, ("S", 1200, 0.036)), small)
        large = [("Cheaper machine types", 219, 190), ("One big pool", 190, 44)]
        self.assertEqual(self.regular_and_spot(3900, ("L", 7800, 0.06)), large)

    def test_start_up_containers_are_lowered_and_the_machines_packed_searched_and_packed_again(self) -> None:
        """The same two clusters with a start-up container of 16 GiB in each pod, which neither S nor L has.

        Each pod keeps a machine to itself until step 5, where it reserves the 128 MiB of its app, which it uses, and
        which saves the same at once.
        """
        setup = InitContainer("setup", {"memory": 16 * 2**30}, {}, (), False)
        lowered = "Start-up containers"
        for candidate, cpu, after in ((("S", 1200, 0.036), 1000, 53), (("L", 7800, 0.06), 3900, 44)):
            found = self.regular_and_spot(cpu, candidate, init_containers=(setup,))
            self.assertEqual(found, [(lowered, 219, after)])
            # A bare pod's start-up container can change only when the pod is created again.
            found = self.regular_and_spot(cpu, candidate, init_containers=(setup,), controller=None)
            self.assertEqual(found, [("Pods that nothing recreates", 219, after)])

    def test_the_limits_of_a_namespace_hold_its_start_up_containers(self) -> None:
        """The same cluster where a request may be no less than its limit, which is 16 GiB on the start-up container.

        So both machines stay, and nothing is saved: one of the two is on spot already.
        """
        memory = {"memory": 16 * 2**30}
        ratio = LimitRange("shop", (LimitItem("Container", {}, {}, {"memory": Fraction(1)}),))
        setup = InitContainer("setup", memory, memory, (), False)
        for changes in ({}, {"controller": None}):
            found = self.regular_and_spot(1000, ("S", 1200, 0.036), (ratio,), init_containers=(setup,), **changes)
            self.assertEqual(found, [])

    def test_pods_that_step_1_leaves_as_they_are_keep_their_start_up_containers(self) -> None:
        """X and y use 1 core each and reserve the 3 they start with, so one machine holds both once that is 1: $146.

        Without a reading nothing says that 1 will do, and the platform puts back a pod it reconciles: $292.
        """
        nodes = [node(name, {TYPE_LABEL: TYPE, "kubernetes.azure.com/agentpool": "apps"}) for name in ("m1", "m2")]
        setup = InitContainer("setup", {"cpu": 3000}, {}, (), False)
        pods = [api_pod(name, 1000, node=on, init_containers=(setup,)) for name, on in (("x", "m1"), ("y", "m2"))]
        put_back = [replace(each, labels={ADDON_MODE: "Reconcile"}) for each in pods]
        read = Usage(using(pods), None)
        sources = [
            aks_read(nodes, pods, usage=read),
            aks_read(nodes, pods, usage=Usage({}, "metrics-server is not installed")),
            aks_read(nodes, put_back, usage=read),
        ]
        readings = [reading_of(source) for source in sources]
        hourly = prices(0.2, NO_SPOT_PRICE)
        found = [assess(each, {}, hourly, Planned({}, ()), Costs()) for each in readings]
        self.assertEqual([(each.today, each.after) for each in found], [(292, 146), (292, 292), (292, 292)])

    def test_the_workload_table_goes_by_what_step_1_frees(self) -> None:
        """X and y use 1 core; y asks for 2, and x for 1 and 3 to start with. They end on one machine: $292 to $146.

        Step 1 frees a core of y's and nothing of x's, which reserves its 3 until step 5. So y has the whole share.
        """
        nodes = [node(name, {TYPE_LABEL: TYPE, "kubernetes.azure.com/agentpool": "apps"}) for name in ("m1", "m2")]
        setup = InitContainer("setup", {"cpu": 3000}, {}, (), False)
        x = api_pod("x", 1000, controller=("ReplicaSet", "x"), node="m1", init_containers=(setup,))
        y = api_pod("y", 2000, controller=("ReplicaSet", "y"), node="m2")
        source = aks_read(nodes, [x, y], usage=Usage(using([x, replace(y, containers=x.containers)]), None))
        reading = reading_of(source)
        result = assess(reading, {}, prices(0.2, NO_SPOT_PRICE), Planned({}, ()), Costs())
        self.assertEqual((result.today, result.after), (292, 146))
        found = [(each.name, each.cpu, each.memory, each.share) for each in result.workloads]
        self.assertEqual(found, [("x", 0, 0, 0), ("y", 1000, 0, 146)])

    def test_bare_pods_are_packed_searched_and_packed_again(self) -> None:
        """The same two clusters with bare pods: they keep their machines until step 6, which saves the same at once."""
        bare = "Pods that nothing recreates"
        self.assertEqual(self.regular_and_spot(1000, ("S", 1200, 0.036), controller=None), [(bare, 219, 53)])
        self.assertEqual(self.regular_and_spot(3900, ("L", 7800, 0.06), controller=None), [(bare, 219, 44)])

    def test_what_another_search_would_save_is_no_saving_of_a_broken_app(self) -> None:
        """Web's four pods are on three T4s after the steps, $350, and a second search moves them to two and a T2: $307.

        The broken app asks for nothing, so without it nothing more goes.
        """
        pods = [pod.source for pod in searched_twice(placed(api_pod("old", 0, 0), "m1")).pods]
        result = self.with_a_broken_app(pods, NO_SPOT_PRICE, {"T4": (4000, 0.16), "T2": (2000, 0.1)})
        self.assertEqual((result.after, result.manual[0].items), (350, ()))

    def test_a_search_for_the_customers_steps_is_kept_by_what_the_cluster_costs_after_it(self) -> None:
        """Two machines of 4 cores at $0.20, $0.05 on spot, hold 8 cores, 5 of them old's: 146 and 36.50, so $183.

        Without old one of them holds the rest, on spot for $37, so old's going saves 146. A T3 of 3 cores at $0.15 with
        no spot price costs less than the $146 of a regular one, but $110 after spot.
        """
        pods = [
            api_pod("a", 1000, node="m1"),
            api_pod("b", 2000, node="m2"),
            api_pod("old-1", 3000, node="m1"),
            api_pod("old-2", 2000, node="m2"),
        ]
        result = self.with_a_broken_app(pods, 0.05, {"T3": (3000, 0.15)})
        self.assertEqual((result.after, [item.dollars for item in result.manual[0].items]), (183, [146]))

    def test_apps_move_to_arm_machines_and_the_rest_is_packed_again(self) -> None:
        """A pod of 1 core on a regular machine, $146, and one of 3.9 on a spot one, $73: no machine holds both.

        An arm64 machine of 8 cores at $0.15, 109.50, takes the first, and then holds both: 219 to 110.
        """
        spot = {"kubernetes.azure.com/agentpool": "spot", "kubernetes.azure.com/scalesetpriority": "spot"}
        nodes = [node("r1", {TYPE_LABEL: TYPE, "kubernetes.azure.com/agentpool": "apps"})]
        nodes.append(node("s1", {TYPE_LABEL: TYPE, **spot}))
        pods = [api_pod("x", 1000, node="r1"), api_pod("y", 3900, node="s1")]
        result = self.with_arm(aks_read(nodes, pods), {"D8ps": (8000, 0.15)}, spot=0.1)
        self.assertEqual((result.after, self.arm(result)), (219, ((109,), ())))

    def test_the_machines_that_apps_leave_are_searched_again(self) -> None:
        """Two machines of $146 hold 3 cores that may move and 1 that asks for amd64 each.

        An arm64 machine of 6 cores at $0.19, 138.70, takes the 3 and 3, and m1 the others, $146; then these move to an
        amd64 machine of 2 cores at $0.05, 36.50. So 292 to 139 + 37 = 176.
        """
        nodes = [node(name, {TYPE_LABEL: TYPE, "kubernetes.azure.com/agentpool": "apps"}) for name in ("m1", "m2")]
        pods = [api_pod(f"any-{each.name}", 3000, node=each.name) for each in nodes]
        amd64 = {ARCH_LABEL: "amd64"}
        pods += [api_pod(f"amd-{each.name}", 1000, node=each.name, node_selector=amd64) for each in nodes]
        result = self.with_arm(aks_read(nodes, pods), {"D6ps": (6000, 0.19)}, {"D2s": (2000, 0.05)})
        self.assertEqual((result.after, self.arm(result)), (292, ((116,), ())))

    def test_a_cluster_that_takes_no_arm_machines_says_why(self) -> None:
        """One that would save $36, 146 to 110, saves none; one with no type to move to says nothing."""
        nodes = [node("m1", {TYPE_LABEL: TYPE, "kubernetes.azure.com/agentpool": "apps"})]
        source = aks_read(nodes, [api_pod("x", 3000, node="m1")])
        takes_none = replace(source, no_arm="why")
        offers = {"D4ps": (4000, 0.15)}
        self.assertEqual(self.arm(self.with_arm(source, offers)), ((36,), ()))
        self.assertEqual(self.arm(self.with_arm(takes_none, offers)), ((), ("why",)))
        self.assertEqual(self.arm(self.with_arm(takes_none, {})), ((), ()))

    def test_a_move_that_costs_more_after_the_steps_that_follow_is_not_made(self) -> None:
        """An amd64 machine is $146, or 36.50 on spot, and an arm64 one 109.50, with no spot price: x 2 cores, y 4, z 2.

        x and y are on two amd64 machines, one of them on spot after the tail, and z, of the cluster's own arm64
        machine, on a third: 146 + 37 + 110 = 293. Two arm64 machines in place of the two would be 3 x 109.50 = $329.
        But the arm64 machine has room for x, so y's goes on spot: 37 + 110 = $147.
        """
        pools = {"m1": ("amd64", TYPE), "m2": ("amd64", TYPE), "a1": ("arm64", "D4ps")}
        nodes = [
            node(name, {TYPE_LABEL: kind, ARCH_LABEL: arch, "kubernetes.azure.com/agentpool": arch})
            for name, (arch, kind) in pools.items()
        ]
        cores = {"x": ("m1", 2000), "y": ("m2", 4000), "z": ("a1", 2000)}
        pods = [api_pod(name, cpu, node=on) for name, (on, cpu) in cores.items()]
        result = self.with_arm(aks_read(nodes, pods), {"D4ps": (4000, 0.15)}, spot=0.05)
        self.assertEqual((result.after, self.arm(result)), (293, ((146,), ())))

    def arm(self, result: ClusterResult) -> Tuple[Tuple[float, ...], Tuple[str, ...]]:
        """Give what ARM machines save, and what couldn't be read for them."""
        (row,) = [row for row in result.manual if row.row == "ARM machines"]
        return tuple(item.dollars for item in row.items), row.unread

    def with_arm(
        self,
        source: ClusterRead,
        arm64: Mapping[str, Tuple[int, float]],
        amd64: Optional[Mapping[str, Tuple[int, float]]] = None,
        spot: Price = NO_SPOT_PRICE,
    ) -> ClusterResult:
        """Assess a cluster whose regular machines may move to arm64 types, and in step 4 to amd64 ones.

        Each type is given by its name, its CPU and its price, with 15 GiB and no spot price.
        """
        regular, listed = Part(Capacity.REGULAR, "amd64"), dict(prices(0.2, spot))
        found: List[Tuple[Candidate, ...]] = []
        for types in (amd64 or {}, arm64):
            candidates = []
            for name, (cpu, price) in types.items():
                listed[(AZURE, REGION, name, Capacity.REGULAR, System.LINUX)] = price
                listed[(AZURE, REGION, name, Capacity.SPOT, System.LINUX)] = f"no spot price for {name} in westeurope"
                room = TypeRoom({"cpu": cpu, "memory": 15 * GIB, "pods": 110}, {})
                candidates.append(Candidate(kind(name), room, {"zone-1": frozenset()}))
            found.append(tuple(candidates))
        planned = Planned({regular: found[0]}, (), arm={regular: found[1]})
        return assess(reading_of(source), {}, listed, planned, Costs())

    def with_a_broken_app(
        self, pods: Sequence[ApiPod], spot: Price, candidates: Mapping[str, Tuple[int, float]]
    ) -> ClusterResult:
        """Assess a cluster of m1, m2 and m3 where the pods whose names start with old crash.

        The machines may move to candidates of 8 GiB, each given by its name, its CPU and its price, with none on spot.
        """
        old = OwnerRef("StatefulSet", "old")
        ago, crashing = READ_AT - timedelta(hours=3), (Waiting(CRASHING, 40),)
        pods = [
            replace(pod, controller=old, started=ago, waiting=crashing) if pod.name.startswith("old") else pod
            for pod in pods
        ]
        agent_pool = {TYPE_LABEL: TYPE, "kubernetes.azure.com/agentpool": "apps"}
        source = aks_read([node(name, agent_pool) for name in ("m1", "m2", "m3")], pods)
        listed, planned = dict(prices(0.2, spot)), []
        for name, (cpu, price) in candidates.items():
            listed[(AZURE, REGION, name, Capacity.REGULAR, System.LINUX)] = price
            listed[(AZURE, REGION, name, Capacity.SPOT, System.LINUX)] = f"no spot price for {name} in westeurope"
            room = TypeRoom({"cpu": cpu, "memory": 8 * 2**30, "pods": 110}, {})
            planned.append(Candidate(kind(name), room, {"zone-1": frozenset()}))
        regular = Planned({Part(Capacity.REGULAR, "amd64"): tuple(planned)}, ())
        return assess(reading_of(source), {}, listed, regular, Costs())

    def regular_and_spot(
        self,
        cpu: int,
        candidate: Tuple[str, int, float],
        limit_ranges: Sequence[LimitRange] = (),
        **changes: Any,
    ) -> List[Tuple[str, int, int]]:
        """Give what each step saves on a pod of 1 core on a regular machine and one of cpu on a spot machine.

        Both use what they ask for, and have changes. The spot machine may move to candidate: its name, its CPU and its
        price.
        """
        name, cores, price = candidate
        agent_pool = "kubernetes.azure.com/agentpool"
        spot = {agent_pool: "spot", "kubernetes.azure.com/scalesetpriority": "spot"}
        nodes = [node("r1", {TYPE_LABEL: TYPE, agent_pool: "apps"}), node("s1", {TYPE_LABEL: TYPE, **spot})]
        pods = [
            api_pod("x", 1000, node="r1", **changes),
            api_pod("y", cpu, node="s1", **changes),
        ]
        source = aks_read(nodes, pods, usage=Usage(using(pods), None), limit_ranges=limit_ranges)
        listed = {**prices(0.2, 0.1), (AZURE, REGION, name, Capacity.SPOT, System.LINUX): price}
        room = TypeRoom({"cpu": cores, "memory": 15 * 2**30, "pods": 110}, {})
        planned = {Part(Capacity.SPOT, "amd64"): (Candidate(kind(name), room, {"zone-1": frozenset()}),)}
        reading = reading_of(source)
        result = assess(reading, {}, listed, Planned(planned, ()), Costs())
        return [(each.name, each.before, each.after) for each in result.steps if each.saving]


class PartOneTest(unittest.TestCase):
    """part_one gives the rows the steps count in, as values."""

    def test_each_row_has_the_clusters_it_saves_on_and_the_rows_add_up(self) -> None:
        """Packing saves 30 + 20 = $50 on one and $80 on two, spot $5 on one: 55 + 80 = $135, as before less after.

        The largest comes first in a row, a cluster the row saves nothing on isn't in it, and a row that saves nothing
        has no items.
        """
        one = cluster_result(
            ClusterId(AZURE, "sub-one", "westeurope", "cluster-one"),
            StepResult("Spare machines", "packing", "any pool", DIRECT, 100, 70),
            StepResult("Cheaper machine types", "types", "", DIRECT, 70, 70),
            StepResult("One big pool", "packing", "any pool", DIRECT, 70, 50),
            StepResult("Spot", "spot", "12 hours", INDIRECT, 50, 45),
        )
        two = cluster_result(
            ClusterId(AWS, "acct-two", "eu-west-1", "cluster-two"),
            StepResult("Spare machines", "packing", "any pool", DIRECT, 200, 120),
            StepResult("Cheaper machine types", "types", "", DIRECT, 120, 120),
            StepResult("One big pool", "packing", "any pool", DIRECT, 120, 120),
            StepResult("Spot", "spot", "12 hours", INDIRECT, 120, 120),
        )
        first = Place(AZURE, "sub-one", "westeurope")
        second = Place(AWS, "acct-two", "eu-west-1")
        savings = part_one(KubernetesResult((one, two), (), (), {}))
        self.assertEqual(
            savings,
            (
                Saving(
                    "packing",
                    "any pool",
                    DIRECT,
                    (
                        Item(Kind.CLUSTER, "cluster-two", second, "", 80),
                        Item(Kind.CLUSTER, "cluster-one", first, "", 50),
                    ),
                ),
                Saving("types", "", DIRECT, ()),
                Saving("spot", "12 hours", INDIRECT, (Item(Kind.CLUSTER, "cluster-one", first, "", 5),)),
            ),
        )
        self.assertEqual(sum(each.month for each in savings), 135)

    def test_without_a_cluster_there_is_no_row(self) -> None:
        """No cluster was assessed, so no step ran."""
        self.assertEqual(part_one(KubernetesResult((), (), (), {})), ())


class ManualTest(unittest.TestCase):
    """What the customer can save with steps of their own, over every cluster."""

    def test_a_row_is_one_over_every_cluster(self) -> None:
        """$146 and $73 of broken pods are one row of $219, and what both clusters lack is named once."""
        place = Place(AZURE, "sub-one", REGION, "cluster-one", "shop")
        rows = [
            Saving("broken pods", "", "Delete them.", (Item(Kind.WORKLOAD, name, place, "", dollars),), ("not read",))
            for name, dollars in (("a", 73), ("b", 146))
        ]
        result = KubernetesResult(tuple(replace(cluster_result(CLUSTER), manual=(row,)) for row in rows), (), (), {})
        self.assertEqual(
            result.manual,
            (Saving("broken pods", "", "Delete them.", (*rows[1].items, *rows[0].items), ("not read",)),),
        )


class MayHavePricesTest(unittest.TestCase):
    """Whether a region's machine types are read for a cluster."""

    def test_one_machine_that_may_have_a_price_is_enough(self) -> None:
        """A Linux and a Windows machine each may; one of another system can't, so with it alone they aren't read."""
        for systems, may in ((("linux",), True), (("plan9", "windows"), True), (("plan9",), False), ((), False)):
            with self.subTest(systems):
                agent_pool = "kubernetes.azure.com/agentpool"
                labels = [{TYPE_LABEL: TYPE, OS_LABEL: each, agent_pool: each} for each in systems]
                source = aks_read([node(each[agent_pool], each) for each in labels])
                self.assertEqual(may_have_prices(reading_of(source)), may)


class LineResultsTest(unittest.TestCase):
    """A pool's lines, of machines of one type bought one way."""

    def test_a_pools_lines_are_todays_then_those_the_steps_add(self) -> None:
        """Apps runs E today and D after, which comes second, though D comes first by name."""
        today = state([pool()], [machine("m1", hourly=0.1, machine_type=OTHER_TYPE)], [])
        after = replace(today, machines=(machine("m2"),))
        lines = line_results(today, after)
        self.assertEqual(
            [(each.machine_type, each.today, each.after, each.cost_today, each.cost_after) for each in lines],
            [(OTHER_TYPE, 1, 0, 73, 0), (TYPE, 0, 1, 0, 146)],
        )


class NotOnSpotTest(unittest.TestCase):
    """Why fewer machines run on spot than step 10 moves there."""

    def test_each_reason_is_given_once(self) -> None:
        """Of ten machines of two types with no spot price, two would move: one of each type, here."""
        types = [OTHER_TYPE, *[TYPE] * 9]
        machines = [machine(f"m{number}", machine_type=each) for number, each in enumerate(types)]
        after = state([pool()], machines, [])
        self.assertEqual(
            not_on_spot(CLUSTER, after, prices(0.2, NO_SPOT_PRICE)),
            (f"fewer than 20% of the machines on spot: {NO_PRICE}; {NO_SPOT_PRICE}",),
        )

    def test_nothing_is_said_when_enough_run_on_spot(self) -> None:
        """One of the three runs there."""
        machines = [machine("m1", capacity=Capacity.SPOT), machine("m2"), machine("m3")]
        self.assertEqual(not_on_spot(CLUSTER, state([pool()], machines, []), prices(0.2, NO_SPOT_PRICE)), ())
