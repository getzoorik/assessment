"""What the Kubernetes part prices a cluster's machines at."""

import unittest
from typing import Dict

from tests.unit.fleet import TYPE, machine, pool, state
from zoorik.cloud.keys import AZURE
from zoorik.kubernetes.assessment import Price, PriceKey, rated
from zoorik.kubernetes.model import ClusterId, Rate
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
