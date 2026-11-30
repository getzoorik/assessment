"""What the Kubernetes part prices a cluster's machines at, and the kinds of disk their types take."""

import unittest
from typing import Dict

from tests.unit.fleet import TYPE, api_pod, disk, machine, pool, state
from tests.unit.test_cheaper_types import kind
from tests.unit.test_collect import TYPE_LABEL, aks_read, node
from zoorik.cloud.keys import AZURE
from zoorik.errors import AssessmentError
from zoorik.kubectl.api import Storage
from zoorik.kubectl.objects import CsiNode, PersistentVolumeClaim
from zoorik.kubernetes.assessment import Price, PriceKey, Reading, assess, equipped, rated, types_of
from zoorik.kubernetes.catalogue import AZURE_DISK, PREMIUM, ULTRA
from zoorik.kubernetes.collect import collect
from zoorik.kubernetes.model import ClusterId, Rate
from zoorik.kubernetes.steps.cheaper_types import Planned
from zoorik.pricing.machines import Capacity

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


class RatedTest(unittest.TestCase):
    """rated gives each machine what it costs, or why it has no price."""

    def test_a_machine_costs_its_list_price_and_a_regular_one_may_run_at_its_spot_price(self) -> None:
        """At $0.20 regular and $0.08 spot: a regular machine may run spot, and one on spot costs $0.08 as it is."""
        machines = [machine("m1", hourly=None), machine("m2", hourly=None, capacity=Capacity.SPOT)]
        found = rated(CLUSTER, state([pool()], machines, []), prices(0.2, 0.08))
        self.assertEqual([each.rate for each in found.machines], [Rate(0.2, spot=0.08), Rate(0.08)])

    def test_a_type_with_no_spot_price_has_its_list_price_alone(self) -> None:
        """Nothing is spot for it, and nothing is wrong with its price."""
        found = rated(CLUSTER, state([pool()], [machine("m1", hourly=None)], []), prices(0.2, NO_SPOT_PRICE))
        self.assertEqual([(each.rate, each.note) for each in found.machines], [(Rate(0.2), "")])

    def test_a_machine_with_no_price_says_why(self) -> None:
        """Its type has none in the list, its node gave a reason, or its type or its way of buying isn't known."""
        machines = [
            machine("m1", hourly=None, machine_type=OTHER_TYPE),
            machine("m2", hourly=None, note=WINDOWS),
            machine("m3", hourly=None, machine_type=None),
            machine("m4", hourly=None, capacity=None),
        ]
        found = rated(CLUSTER, state([pool()], machines, []), prices(0.2, 0.08))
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
        found = [assess(reading, listed, hourly, Planned({}, ())) for listed in (types, {})]
        self.assertEqual([(each.today, each.after) for each in found], [(219, 73), (219, 146)])

    def test_a_region_whose_types_were_not_read_has_none(self) -> None:
        """Types that couldn't be read, and those of a region no pool needed, add nothing."""
        types = {TYPE.lower(): kind(TYPE)}
        key = (AZURE, "sub-one", REGION)
        self.assertEqual(types_of(CLUSTER, {key: types}), types)
        self.assertEqual(types_of(CLUSTER, {key: AssessmentError("denied")}), {})
        self.assertEqual(types_of(CLUSTER, {}), {})
