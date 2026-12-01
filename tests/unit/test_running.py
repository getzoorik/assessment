"""The VMs that run, with their prices and what they did."""

import unittest
from typing import Dict, Union

from tests.replay.fake_cloud import CapturingConsole
from tests.unit.vms import D8S, WINDOW, Prices, Types, VmUses, cloud, machine, use
from zoorik.account.model import Machine, Power, Stays
from zoorik.account.running import Fleet, Running, read_fleet
from zoorik.errors import AssessmentError, CommandFailed, PriceListUnreachable
from zoorik.metrics.model import MachineUse
from zoorik.pricing.machines import Capacity

PRICES = Prices({D8S: 0.384, f"spot {D8S}": 0.077, f"Windows {D8S}": 0.752})


def fleet(*machines: Machine, prices: Prices = PRICES, **uses: Union[MachineUse, AssessmentError]) -> Fleet:
    """Read VMs whose names are keywords of what each did; one that isn't named was busy for all of the window."""
    named: Dict[str, Union[MachineUse, AssessmentError]] = {each.name: use() for each in machines}
    found = cloud(Types(), prices, VmUses({**named, **uses}))
    return read_fleet(machines, found, WINDOW, CapturingConsole().part("Account"))


class SavedTest(unittest.TestCase):
    """Running.saved."""

    def test_a_vm_saves_for_as_long_as_it_runs(self) -> None:
        """(0.384 - 0.172) x 730 = $154.76; half of the hours, half of that; none, nothing."""
        for hours, dollars in ((336, 154.76), (168, 77.38), (0, 0.0)):
            with self.subTest(hours):
                self.assertEqual(Running(machine(), D8S, 0.384, hours).saved(0.172), dollars)


class FleetTest(unittest.TestCase):
    """read_fleet."""

    def test_the_vms_that_run_with_their_price_and_hours(self) -> None:
        """At their own price: regular, spot or with Windows."""
        one, spot = machine("one"), machine("spot", capacity=Capacity.SPOT)
        windows = machine("windows", windows=True, linux=False)
        found = fleet(one, spot, windows, spot=use(hours=100.5))
        expected = (Running(one, D8S, 0.384, 336), Running(spot, D8S, 0.077, 100.5), Running(windows, D8S, 0.752, 336))
        self.assertEqual((found.running, found.unread), (expected, ()))

    def test_no_vm_runs_longer_than_the_window(self) -> None:
        """14 days are 336 hours; a metric may count one more."""
        (one,) = fleet(machine("one"), one=use(hours=337)).running
        self.assertEqual(one.hours, 336)

    def test_a_vm_that_is_off_is_not_read(self) -> None:
        """Nothing is paid for it, or the row of stopped VMs counts it."""
        machines = [machine("off", power=Power.OFF), machine("stopped", power=Power.STOPPED)]
        self.assertEqual(fleet(*machines), Fleet((), {}, ()))

    def test_what_is_charged_for_with_something_else_is_left_out(self) -> None:
        """A VM of another service, one on a dedicated host, and one of capacity with a price of its own."""
        stays = (Stays.SERVICE, Stays.HOST, Stays.OWN_PRICE)
        machines = [machine("one", stays=frozenset((stay,))) for stay in stays]
        self.assertEqual(fleet(*machines), Fleet((), {}, ()))

    def test_of_a_group_with_a_vm_that_runs_the_others_are_read_too(self) -> None:
        """They take the same type. The VMs of a group that is off aren't read."""
        on, off = machine("on", group="one"), machine("off", group="one", power=Power.OFF)
        other = machine("other", group="two", power=Power.OFF)
        found = fleet(on, off, other)
        self.assertEqual([each.machine for each in found.running], [on])
        self.assertEqual(set(found.uses), {on.key, off.key})

    def test_a_vm_whose_metrics_cannot_be_read_is_named(self) -> None:
        """Each reason once, with how many VMs have it; what they did isn't known."""
        failed = CommandFailed("Azure Monitor gave no metrics")
        found = fleet(machine("one"), machine("two"), one=failed, two=failed)
        self.assertEqual(found.running, ())
        self.assertEqual(list(found.uses.values()), [None, None])
        self.assertEqual(found.unread, ("2 VMs not counted: Azure Monitor gave no metrics",))

    def test_a_vm_without_cpu_metrics_is_named(self) -> None:
        """Nothing says how long it ran."""
        found = fleet(machine("one"), one=use(cpu=None))
        self.assertEqual((found.running, found.uses), ((), {}))
        self.assertEqual(found.unread, ("1 VM not counted: no CPU metrics in the last 14 days",))

    def test_a_vm_that_is_off_is_never_named(self) -> None:
        """It isn't counted in any case."""
        failed = CommandFailed("Azure Monitor gave no metrics")
        on, off = machine("on", group="one"), machine("off", group="one", power=Power.OFF)
        self.assertEqual(fleet(on, off, off=failed).unread, ())
        self.assertEqual(fleet(on, off, off=use(cpu=None)).unread, ())

    def test_a_vm_without_a_price_is_named(self) -> None:
        """Its type has none, or the region's price list can't be read; what it did is known all the same."""
        found = fleet(machine("one", kind="Standard_X"))
        self.assertEqual(found.unread, ("1 VM not counted: no list price for Standard_X in eastus",))
        self.assertEqual(len(found.uses), 1)
        failing = Prices({}, failing=PriceListUnreachable("no answer"))
        text = "1 VM not counted: price list not readable for eastus: no answer"
        self.assertEqual(fleet(machine("one"), prices=failing).unread, (text,))
