"""Step 9, machine disks on gp3: the figures worked out by hand, in every hour of the week."""

import unittest
from dataclasses import replace

from tests.unit.fleet import machine, pool, state
from zoorik.kubernetes.model import ClusterState, Phase, Rate
from zoorik.kubernetes.steps import Pipeline, month
from zoorik.kubernetes.steps.gp3_disks import ROW, Gp3Disks
from zoorik.savings import INDIRECT

# An m5.large with a root of 100 GiB gp2: 70.08 a month and $10, 8.12 as gp3.
ON_GP2 = Rate(0.096, disk=10.0, spot=0.04, cheaper_disk=8.12)


def fleet(number: int, rate: Rate) -> ClusterState:
    """Make a pool of machines at rate."""
    return state([pool()], [machine(f"m{index}", rate=rate) for index in range(number)], [])


class Gp3DisksTest(unittest.TestCase):
    """What the machines' own disks cost on gp3."""

    def test_ten_machines_with_100_gib_of_gp2_save_19_dollars(self) -> None:
        """10 x (70.08 + 10) = 800.80, $801, to 10 x (70.08 + 8.12) = $782."""
        after, (result,) = Pipeline([Gp3Disks()]).run(fleet(10, ON_GP2))
        self.assertEqual((result.before, result.after, result.saving), (801, 782, 19))
        self.assertEqual({each.rate for each in after.machines}, {Rate(0.096, disk=8.12, spot=0.04)})
        self.assertEqual((result.name, result.row), ("Machine disks on gp3", "machine disks on gp3"))
        self.assertEqual((result.row, result.assumption, result.todo), (ROW, "", INDIRECT))

    def test_a_phases_machines_change_too(self) -> None:
        """Ten machines, of which four run for half the week, with their disks, which are cheaper then too.

        7 x 80.08 = 560.56, $561, to 7 x 78.20 = 547.40, $547.
        """
        ten = fleet(10, ON_GP2)
        before = replace(ten, phases=(Phase(84, ten.machines[:4], ()),))
        after = Gp3Disks().apply(before)
        self.assertEqual((month(before), month(after)), (561, 547))

    def test_a_stopped_machine_whose_disk_stays_has_a_cheaper_one(self) -> None:
        """Ten machines off for half the week: (10 x 80.08 + 10 x 10) / 2 = 450.40, $450, to (782 + 81.20) / 2, $432."""
        ten = fleet(10, ON_GP2)
        stopped = replace(ON_GP2, hourly=0.0, spot=None)
        off = Phase(84, tuple(replace(each, rate=stopped) for each in ten.machines), ())
        before = replace(ten, phases=(off,))
        self.assertEqual((month(before), month(Gp3Disks().apply(before))), (450, 432))

    def test_a_disk_that_gp3_makes_no_cheaper_and_a_machine_with_no_price_stay(self) -> None:
        """A disk that stays as it is, and a machine that isn't priced."""
        machines = [machine("m1", rate=Rate(0.096, disk=4.0)), machine("m2", hourly=None, note="no list price")]
        before = state([pool()], machines, [])
        self.assertEqual(Gp3Disks().apply(before), before)
