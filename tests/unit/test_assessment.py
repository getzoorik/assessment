"""What the Kubernetes part prices a cluster's machines at, the kinds of disk their types take, and a pool's lines."""

import unittest
from dataclasses import replace
from datetime import timedelta
from fractions import Fraction
from typing import Any, Dict, List, Mapping, Sequence, Tuple

from tests.replay.clusters import READ_AT
from tests.unit.fleet import APPS, TYPE, Costs, api_pod, disk, machine, placed, pool, state
from tests.unit.test_broken_apps import searched_twice
from tests.unit.test_cheaper_types import kind
from tests.unit.test_collect import NO_VOLUMES, TYPE_LABEL, aks_read, node
from zoorik.cloud.keys import AWS, AZURE
from zoorik.errors import AssessmentError
from zoorik.kubectl.api import Storage
from zoorik.kubectl.objects import (
    ADDON_MODE,
    CsiNode,
    InitContainer,
    LimitItem,
    LimitRange,
    OwnerRef,
    PersistentVolumeClaim,
    Waiting,
)
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.kubectl.usage import ContainerKey, Peak, Usage
from zoorik.kubernetes.allocatable import TypeRoom
from zoorik.kubernetes.assessment import (
    Price,
    PriceKey,
    Reading,
    assess,
    equipped,
    line_results,
    not_on_spot,
    offered,
    part_one,
    rated,
    types_of,
)
from zoorik.kubernetes.catalogue import AZURE_DISK, PREMIUM, SPOT_NODE, ULTRA
from zoorik.kubernetes.collect import collect
from zoorik.kubernetes.extras import Extra
from zoorik.kubernetes.model import ClusterId, ClusterResult, Hold, KubernetesResult, Rate, StepResult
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
WINDOWS = "only Linux machines are priced"


def prices(regular: Price, spot: Price) -> Dict[PriceKey, Price]:
    """Price the default type, and the other type at nothing."""
    return {
        (AZURE, REGION, TYPE, Capacity.REGULAR): regular,
        (AZURE, REGION, TYPE, Capacity.SPOT): spot,
        (AZURE, REGION, OTHER_TYPE, Capacity.REGULAR): NO_PRICE,
        (AZURE, REGION, OTHER_TYPE, Capacity.SPOT): NO_PRICE,
    }


def using(pods: Sequence[ApiPod]) -> Mapping[ContainerKey, Peak]:
    """Give each pod's app the peak that its request holds: the request / 1.1, rounded down."""
    return {
        ContainerKey(pod.namespace, pod.name, app.name): Peak(
            app.requests["cpu"] * 10 // 11, app.requests["memory"] * 10 // 11
        )
        for pod in pods
        for app in pod.containers
    }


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

    def test_a_machine_with_no_price_says_why(self) -> None:
        """Its type has none in the list, its node gave a reason, or its type or its way of buying isn't known."""
        machines = [
            machine("m1", hourly=None, machine_type=OTHER_TYPE),
            machine("m2", hourly=None, note=WINDOWS),
            machine("m3", hourly=None, machine_type=None),
            machine("m4", hourly=None, capacity=None),
        ]
        found = rated(CLUSTER, state([pool()], machines, []), prices(0.2, 0.08), Costs())
        self.assertEqual(
            [(each.rate, each.note) for each in found.machines],
            [(None, NO_PRICE), (None, WINDOWS), (None, ""), (None, "")],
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
        reading = Reading(CLUSTER, source, collect(CLUSTER, source))
        hourly = {
            **prices(0.2, NO_SPOT_PRICE),
            (AZURE, REGION, OTHER_TYPE, Capacity.REGULAR): 0.1,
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
            (AZURE, region, name, capacity): hourly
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
        self.assertEqual(found, {**before, (AZURE, REGION, TYPE, Capacity.SPOT): none})


class AssessTest(unittest.TestCase):
    """The steps a cluster runs through."""

    def test_the_cluster_is_one_big_pool_of_todays_machines(self) -> None:
        """Pods tied to their pools: seven of 0.5 cores on a2 (8 cores, $219), four of 1.1 on b1 (8 cores, $365).

        a1 (4 cores, $73) is empty. Spare machines packs a's 3.5 cores on a1, so a2 goes: $657 to $438. In one big pool
        a2 comes back for what a1 doesn't hold of all 7.9 cores, and b1 goes: $292.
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
            listed[(AZURE, REGION, name, Capacity.REGULAR)] = price
            listed[(AZURE, REGION, name, Capacity.SPOT)] = f"no spot price for {name} in westeurope"
        result = assess(Reading(CLUSTER, source, collect(CLUSTER, source)), {}, listed, Planned({}, ()), Costs())
        figures = [(each.name, each.before, each.after) for each in result.steps if each.saving]
        self.assertEqual(figures, [("Spare machines", 657, 438), ("One big pool", 438, 292)])

    def test_each_machines_own_disk_goes_with_it_and_what_could_not_be_read_is_named(self) -> None:
        """Two machines at $0.20 with a P10 of $21.68, a pod of 1 core on each: 2 x 167.68 = $335 to $168.

        Without the disks it is $292 to $146.
        """
        nodes = [node(name, {TYPE_LABEL: TYPE, "kubernetes.azure.com/agentpool": "apps"}) for name in ("m1", "m2")]
        source = aks_read(nodes, [api_pod("x", 1000, node="m1"), api_pod("y", 1000, node="m2")])
        reading = Reading(CLUSTER, source, collect(CLUSTER, source))
        hourly = prices(0.2, NO_SPOT_PRICE)
        costs = Costs({TYPE: Extra(21.68)}, ("machine disks not known for 1 machine",))
        found = [assess(reading, {}, hourly, Planned({}, ()), each) for each in (costs, Costs())]
        self.assertEqual([(each.today, each.after) for each in found], [(335, 168), (292, 146)])
        spot = f"fewer than 20% of the machines on spot: {NO_SPOT_PRICE}"
        self.assertEqual([each.cost_notes for each in found], [(*costs.notes, spot), (spot,)])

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
                reading = Reading(CLUSTER, source, collect(CLUSTER, source))
                result = assess(reading, {}, prices(0.2, spot), Planned({}, ()), costs)
                expected = AllDay(AZURE, REGION, TYPE, number, System.LINUX)
                self.assertEqual(result.all_day, (expected,) if number else ())
                self.assertEqual(tuple(each for each in result.cost_notes if "on spot" not in each), note)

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
        readings = [Reading(CLUSTER, source, collect(CLUSTER, source)) for source in sources]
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
        reading = Reading(CLUSTER, source, collect(CLUSTER, source))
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
            listed[(AZURE, REGION, name, Capacity.REGULAR)] = price
            listed[(AZURE, REGION, name, Capacity.SPOT)] = f"no spot price for {name} in westeurope"
            room = TypeRoom({"cpu": cpu, "memory": 8 * 2**30, "pods": 110}, {})
            planned.append(Candidate(kind(name), room, {"zone-1": frozenset()}))
        regular = Planned({Part(Capacity.REGULAR, "amd64"): tuple(planned)}, ())
        return assess(Reading(CLUSTER, source, collect(CLUSTER, source)), {}, listed, regular, Costs())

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
        listed = {**prices(0.2, 0.1), (AZURE, REGION, name, Capacity.SPOT): price}
        room = TypeRoom({"cpu": cores, "memory": 15 * 2**30, "pods": 110}, {})
        planned = {Part(Capacity.SPOT, "amd64"): (Candidate(kind(name), room, {"zone-1": frozenset()}),)}
        reading = Reading(CLUSTER, source, collect(CLUSTER, source))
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


def cluster_result(where: ClusterId, *steps: StepResult) -> ClusterResult:
    """Give what the part found on a cluster that went through steps, and nothing else of it."""
    return ClusterResult(where, (), steps, (), (), 0, 0, None, None, (), None, (), (), ())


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
