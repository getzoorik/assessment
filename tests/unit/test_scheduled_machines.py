"""The non-production VMs that run at nights and weekends."""

import unittest

from tests.unit.account import EASTUS
from tests.unit.vms import D8S, machine
from zoorik.account.model import Stays
from zoorik.account.running import Running
from zoorik.account.scheduled_machines import scheduled_machines
from zoorik.savings import Item, Kind, Saving


def runs(name: str, hourly: float, hours: float, *stays: Stays, non_production: bool = True) -> Running:
    """Make a VM that ran some of the window's 336 hours."""
    made = machine(name, stays=frozenset(stays), non_production=non_production)
    return Running(made, D8S, hourly, hours)


class ScheduledMachinesTest(unittest.TestCase):
    """scheduled_machines."""

    def test_what_a_vm_costs_outside_the_schedule(self) -> None:
        """A month has 730 h, and the schedule 730 x 60 / 168 = 260.7143 of them.

        At $0.154 a VM that ran all 336 hours saves 469.2857 x 0.154 = $72.27; half of them, 365 h a month,
        104.2857 x 0.154 = $16.06. 120 hours are 260.7143 a month, and those the schedule leaves it: $0. 72.27 + 16.06
        is $88.
        """
        row = scheduled_machines([runs("half", 0.154, 168), runs("all", 0.154, 336), runs("weekdays", 0.154, 120)])
        items = (
            Item(Kind.VM, "all", EASTUS, "on 730 h a month, 261 h with the schedule", 72.27),
            Item(Kind.VM, "half", EASTUS, "on 365 h a month, 261 h with the schedule", 16.06),
        )
        expected = Saving(
            "Non-production VMs off at nights and weekends",
            "nobody uses them outside 12 hours on weekdays",
            "A start and stop schedule: 12 hours, Monday to Friday.",
            items,
        )
        self.assertEqual(row, expected)
        self.assertEqual(row.month, 88)

    def test_a_vm_that_ran_less_than_the_schedule_adds_nothing(self) -> None:
        """Nor does it take anything from the others."""
        row = scheduled_machines([runs("rare", 100.0, 20), runs("all", 0.154, 336)])
        self.assertEqual([item.dollars for item in row.items], [72.27])

    def test_production_stays_on(self) -> None:
        """At any price."""
        self.assertEqual(scheduled_machines([runs("one", 1.0, 336, non_production=False)]).items, ())

    def test_what_is_charged_for_while_it_is_off_or_would_end_stays_on(self) -> None:
        """Its host, its capacity, another service's VM, an OS disk on the host and a one-time spot request."""
        stays_on = {stay for stay in Stays if not scheduled_machines([runs("one", 0.154, 336, stay)]).items}
        charged = {Stays.HOST, Stays.RESERVATION, Stays.OWN_PRICE, Stays.SERVICE}
        expected = charged | {Stays.OS_ON_HOST, Stays.ENDS}
        self.assertEqual(stays_on, expected)

    def test_a_local_disk_is_named(self) -> None:
        """Turning the VM off empties it."""
        (item,) = scheduled_machines([runs("one", 0.154, 336, Stays.LOCAL_DISK)]).items
        text = "on 730 h a month, 261 h with the schedule; a local disk is emptied"
        self.assertEqual(item.change, text)

    def test_hours_are_said_in_whole_ones(self) -> None:
        """200.5 of 336 hours are 435.6 a month: (435.6101 - 260.7143) x 0.1 = $17.49."""
        (item,) = scheduled_machines([runs("one", 0.1, 200.5)]).items
        self.assertEqual((item.change, item.dollars), ("on 436 h a month, 261 h with the schedule", 17.49))
