"""What VMs and disks did: the metric window, and the figures of one hour."""

import unittest
from typing import Dict

from tests.replay.disks import END, HOUR_ONE, START
from tests.replay.fake_cloud import VirtualClock
from tests.replay.scenarios import FACTS
from zoorik.cloud.cli import utc_text
from zoorik.cloud.keys import AWS, AZURE
from zoorik.metrics.model import MEGABYTE, Load, add_hour, metric_window, parts, peak_of


class WindowTest(unittest.TestCase):
    """metric_window, add_hour and parts."""

    def test_the_window_is_the_14_days_to_the_start_of_this_hour(self) -> None:
        """A run at 09:30 reads from 09:00 fourteen days before to 09:00 today."""
        window = metric_window(VirtualClock(FACTS.started))
        self.assertEqual((utc_text(window.start), utc_text(window.end)), (START, END))

    def test_a_figure_adds_to_its_hours_operations_or_bytes_and_writes_to_the_write_figure(self) -> None:
        """Reads add to the IOPS or the throughput; writes add to the write figure as well."""
        hours: Dict[str, Load] = {}
        add_hour(hours, HOUR_ONE, True, False, 300)
        add_hour(hours, HOUR_ONE, True, True, 200)
        add_hour(hours, HOUR_ONE, False, True, 10e6)
        self.assertEqual(hours, {HOUR_ONE: Load(500, 10e6, 200, 10e6)})

    def test_two_loads_add_up_figure_by_figure(self) -> None:
        """1 + 10, 2 + 20, 3 + 30 and 4 + 40."""
        self.assertEqual(Load(1, 2, 3, 4).plus(Load(10, 20, 30, 40)), Load(11, 22, 33, 44))

    def test_items_are_cut_in_parts_of_at_most_the_size_in_their_order(self) -> None:
        """45 in parts of 20 are 20, 20 and 5; none give no part."""
        items = [f"vm-{number:02}" for number in range(45)]
        cut = parts(items, 20)
        self.assertEqual([len(part) for part in cut], [20, 20, 5])
        self.assertEqual([item for part in cut for item in part], items)
        self.assertEqual(parts([], 20), [])


class PeakTest(unittest.TestCase):
    """peak_of."""

    def test_disks_are_added_hour_by_hour_then_each_figure_takes_its_busiest_hour(self) -> None:
        """Two disks' hours add up; the busiest IOPS and the busiest throughput may come from different hours."""
        one = {"10:00": Load(300, 20e6, 200, 10e6), "11:00": Load(100, 40e6, 50, 30e6)}
        two = {"10:00": Load(300, 2e6, 50, 2e6)}
        self.assertEqual(peak_of([one, two], MEGABYTE[AZURE]), Load(600, 40, 250, 30))
        self.assertEqual(peak_of([{"10:00": Load(1, 2**20, 1, 2**20)}], MEGABYTE[AWS]), Load(1, 1, 1, 1))
