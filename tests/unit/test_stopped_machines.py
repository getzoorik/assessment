"""The VMs that are stopped and still charged for."""

import unittest

from tests.replay.fake_cloud import CapturingConsole
from tests.unit.account import EASTUS
from tests.unit.vms import D8S, Prices, Types, VmUses, cloud, machine
from zoorik.account.model import Machine, Power, Stays
from zoorik.account.stopped_machines import stopped_machines
from zoorik.errors import PriceListUnreachable
from zoorik.pricing.machines import Capacity
from zoorik.savings import Item, Kind, Saving

D2S = "Standard_D2s_v5"
PRICES = Prices({D2S: 0.096, f"Windows {D2S}": 0.188, f"spot {D2S}": 0.019, D8S: 0.384})


def counted(*machines: Machine, prices: Prices = PRICES) -> Saving:
    """Give the row of VMs, at East US's list prices."""
    return stopped_machines(machines, cloud(Types(), prices, VmUses({})), CapturingConsole().part("Account"))


def stopped(name: str, kind: str = D2S, *stays: Stays, windows: bool = False, spot: bool = False) -> Machine:
    """Make a VM that was shut down from the inside."""
    capacity = Capacity.SPOT if spot else Capacity.REGULAR
    return machine(
        name, kind, power=Power.STOPPED, stays=frozenset(stays), windows=windows, linux=not windows, capacity=capacity
    )


class StoppedMachinesTest(unittest.TestCase):
    """stopped_machines."""

    def test_a_stopped_vm_saves_its_whole_list_price(self) -> None:
        """Windows' D2s v5 is 0.188 x 730 = $137.24, and D8s v5 0.384 x 730 = $280.32, the largest first: $418."""
        row = counted(stopped("windows", windows=True), stopped("large", D8S))
        items = (Item(Kind.VM, "large", EASTUS, "", 280.32), Item(Kind.VM, "windows", EASTUS, "", 137.24))
        text = (
            "Deallocate them (Stop in the portal, az vm deallocate, or az vmss deallocate for a scale set's): shutting "
            "down from inside keeps the bill."
        )
        self.assertEqual(row, Saving("Stopped VMs still billed", "", text, items, unread=()))
        self.assertEqual(row.month, 418)

    def test_one_on_spot_saves_its_spot_price(self) -> None:
        """0.019 x 730 = $13.87."""
        row = counted(stopped("spot", D2S, Stays.SPOT, spot=True))
        self.assertEqual([item.dollars for item in row.items], [13.87])

    def test_one_that_runs_or_is_deallocated_is_not_counted(self) -> None:
        """The first works, and nothing is charged for the second."""
        self.assertEqual(counted(machine("on"), machine("off", power=Power.OFF)).items, ())

    def test_one_that_is_charged_for_all_the_same_or_cannot_be_deallocated_is_not_counted(self) -> None:
        """Its host or its reserved capacity is paid for, it is another service's, or its host has its OS disk."""
        not_counted = {
            stay for stay in Stays if not counted(stopped("one", D2S, stay), prices=Prices({D2S: 0.096})).items
        }
        charged = {Stays.HOST, Stays.RESERVATION, Stays.OWN_PRICE, Stays.SERVICE}
        self.assertEqual(not_counted, charged | {Stays.OS_ON_HOST, Stays.ENDS})

    def test_a_local_disk_is_named(self) -> None:
        """What is on it is lost: 0.096 x 730 = $70.08."""
        row = counted(stopped("one", D2S, Stays.LOCAL_DISK))
        self.assertEqual(row.items, (Item(Kind.VM, "one", EASTUS, "a local disk is emptied", 70.08),))

    def test_one_without_a_price_is_named(self) -> None:
        """Its type has none, or the region's price list can't be read."""
        row = counted(stopped("one", "Standard_X"), stopped("two", "Standard_X"), stopped("three"))
        self.assertEqual(row.unread, ("2 stopped VMs not counted: no list price for Standard_X in eastus",))
        self.assertEqual([item.name for item in row.items], ["three"])
        failing = Prices({}, failing=PriceListUnreachable("no answer"))
        text = "1 stopped VM not counted: price list not readable for eastus: no answer"
        self.assertEqual(counted(stopped("one"), prices=failing).unread, (text,))
