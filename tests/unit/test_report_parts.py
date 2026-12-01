"""The report's two parts: savings become rows, the rows add up, and what couldn't be read is said once."""

import unittest
from dataclasses import replace

from tests.replay.test_disks import result_of as disks_of
from tests.unit.rows import FIRST, LAST, parts_of, saving
from zoorik.cloud.keys import AZURE
from zoorik.disks.model import tally
from zoorik.report.parts import DISKS_ROW, Discount, Unread, disks_saving, merged, unread
from zoorik.savings import DIRECT, Kind, Place


class RowsTest(unittest.TestCase):
    """merged: the rows a part draws."""

    def test_savings_with_the_same_row_are_one(self) -> None:
        """Namespaces' $94.10 and clusters' $281.20 + $0.40 are one row of 94.10 + 281.20 + 0.40 = $375.70, or $376."""
        namespaces = saving("off at night", 94.10, assumption="nobody works at night", todo="Set a schedule.")
        clusters = saving("off at night", 281.20, 0.40, assumption="nobody works at night", todo="Set a schedule.")
        [row] = merged([namespaces, clusters])
        self.assertEqual((row.month, row.assumption, row.todo), (376, "nobody works at night", "Set a schedule."))
        self.assertEqual([item.dollars for item in row.items], [281.20, 94.10, 0.40])

    def test_what_two_savings_of_a_row_say_is_said_once_each(self) -> None:
        """Two assumptions are parted by a semicolon, two things to do by a space, and no assumption adds nothing."""
        one = saving("commitment", 2, assumption="they run all year", todo="Buy it.")
        two = saving("commitment", 1, assumption="nothing upfront", todo="Ask for it.")
        [row] = merged([one, two, saving("commitment", 3, todo="Buy it.")])
        self.assertEqual((row.assumption, row.todo), ("they run all year; nothing upfront", "Buy it. Ask for it."))

    def test_the_rows_keep_the_order_they_were_given_in(self) -> None:
        """A row stands where its first saving does, whatever the rows save."""
        found = merged([saving("b", 1), saving("a", 5), saving("b", 9)])
        self.assertEqual([row.row for row in found], ["b", "a"])

    def test_a_row_that_counts_nothing_is_left_out(self) -> None:
        """No item, and an item of less than a cent, are no row; a cent is."""
        found = merged([saving("no item"), saving("less than a cent", 0.004), saving("a cent", 0.01, 0.004)])
        self.assertEqual([(row.row, len(row.items)) for row in found], [("a cent", 1)])


class UnreadTest(unittest.TestCase):
    """unread: what couldn't be read, once each."""

    def test_a_text_two_rows_give_is_said_once_with_both(self) -> None:
        """Two rows lack the same metrics: one line names both, and a row that says it twice is named once."""
        why, other = "metrics of eu-west-1 not read: access denied", "no list price for UltraSSD_LRS in westus"
        found = unread(
            [
                saving("disk types", 1, unread=[why, why]),
                saving("VM types", 1, unread=[why]),
                saving("x", unread=[other]),
            ]
        )
        self.assertEqual(found, (Unread(("disk types", "VM types"), why), Unread(("x",), other)))

    def test_a_saving_that_counts_nothing_still_says_what_it_lacks(self) -> None:
        """The clusters' savings, the disks' and the manual steps' are all asked, those that have no row too."""
        spot, pool, stopped = (saving(row, unread=[f"why not {row}"]) for row in ("spot", "one pool", "stopped VMs"))
        parts = parts_of(kubernetes=[spot], disks=[pool], manual=[stopped])
        said = [Unread((row,), f"why not {row}") for row in ("spot", "one pool", "stopped VMs")]
        self.assertEqual(list(parts.unread), said)
        self.assertEqual((parts.kubernetes, parts.disks, parts.manual), ((), (), ()))


class TotalsTest(unittest.TestCase):
    """Parts: today, the saving, after and the share, and the manual steps' own total."""

    def test_the_rows_add_up_to_the_saving(self) -> None:
        """Today $730 + $200 = $930; the rows save 292 + 66 + 176 = $534, 57% (57.4); after, 930 - 534 = $396."""
        parts = parts_of((730, 200), [saving("spare machines", 292), saving("spot", 66)], [saving(DISKS_ROW, 176)])
        self.assertEqual((parts.today, parts.saving, parts.after, parts.share), (930, 534, 396, 57))

    def test_the_total_adds_the_dollars_its_rows_print(self) -> None:
        """Two rows of $1.60 print $2 each, so the saving is 2 + 2 = $4, not $3.20."""
        self.assertEqual(parts_of(kubernetes=[saving("a", 1.60), saving("b", 1.60)]).saving, 4)

    def test_the_manual_steps_add_nothing_to_the_saving(self) -> None:
        """The manual rows add up to 40 + 2 = $42 of their own; the saving stays $66 and the cost after $864."""
        parts = parts_of(kubernetes=[saving("spot", 66)], manual=[saving("a", 40), saving("b", 2)])
        self.assertEqual((parts.saving, parts.after, parts.manual_saving), (66, 864, 42))

    def test_the_share_rounds_halves_up(self) -> None:
        """$1 of $8 is 12.5%, written 13%; rounding halves to even would write 12%."""
        self.assertEqual(parts_of((8, 0), [saving("spot", 1)]).share, 13)


class DiscountTest(unittest.TestCase):
    """The saving at the prices the customer pays, when they are other prices."""

    def test_a_discount_that_changes_the_saving_is_kept(self) -> None:
        """$47 for the $66 at list prices."""
        parts = parts_of(kubernetes=[saving("spot", 66)], discounted=47)
        self.assertEqual(parts.discount, Discount(47, FIRST, LAST))

    def test_a_discount_that_changes_no_whole_dollar_is_dropped(self) -> None:
        """The same $66 twice would say nothing."""
        self.assertIsNone(parts_of(kubernetes=[saving("spot", 66)], discounted=66).discount)


class DisksTest(unittest.TestCase):
    """disks_saving: the disk part's row."""

    def test_it_saves_what_the_disk_pages_add_up_to(self) -> None:
        """Each VM in the saving, at whole dollars: linux-vm's row is the $176 its page's tiles and VM line give."""
        disks = disks_of("linux-vm")
        row = disks_saving(disks)
        self.assertEqual((row.row, row.todo, row.month, tally(disks.in_saving).saving), (DISKS_ROW, DIRECT, 176, 176))
        self.assertEqual([(item.kind, item.name) for item in row.items], [(Kind.VM, "vm-one")])

    def test_a_vm_saves_its_rounded_costs_difference(self) -> None:
        """$100.50 today and a $60.40 pool are $101 and $60 on its page: 101 - 60 = $41, where 40.10 would be $40."""
        disks = disks_of("linux-vm")
        [vm] = disks.in_saving
        assert vm.saving is not None
        costs = replace(vm.saving, today=100.5, pool_cost=60.4, staying_cost=0.0)
        [item] = disks_saving(replace(disks, vms=(replace(vm, saving=costs),))).items
        self.assertEqual((item.dollars, item.place), (41, Place(AZURE, vm.vm.account, "westeurope")))

    def test_every_estate_adds_up(self) -> None:
        """The row is the Disks pages' saving to the dollar, on each made-up estate with VMs, also with no saving."""
        for estate in ("ebs-types", "priced-and-unpriced", "declined", "windows"):
            with self.subTest(estate):
                disks = disks_of(estate)
                row = disks_saving(disks)
                self.assertEqual(row.month, tally(disks.in_saving).saving)
                self.assertEqual([item.name for item in row.items], [each.vm.name for each in disks.in_saving])
