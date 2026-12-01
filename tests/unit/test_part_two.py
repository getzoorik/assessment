"""The second part: the manual steps' rows with their own total, and every item each row counts."""

import re
import unittest
from functools import partial
from typing import Mapping, Optional

from tests.unit.rows import PLACE, apart, drawn, parts_of, saving
from zoorik.cloud.keys import AWS
from zoorik.report.names import Names
from zoorik.report.part_two import ITEMS_TITLE, TITLE, items_section, manual_section
from zoorik.report.parts import Parts
from zoorik.savings import Item, Kind, Place, Saving

SUBSCRIPTIONS: Mapping[str, str] = {"sub-one": "subscription-one"}
PLAIN = Names("0123456789abcdef", anonymize=False)
HIDDEN = Names("0123456789abcdef", anonymize=True)
STOPPED = saving("stopped VMs", 137.24, todo="Deallocate them.")
FEES = saving("cluster fees", 73, assumption="the Free control plane is enough", todo="Change the cluster's tier.")
SET_APART = "Worked out on what is left after the saving above, with its own total. Not added to the saving."


def table_of(parts: Parts) -> str:
    """Give the text of the table of the manual steps."""
    return drawn(lambda report: manual_section(report, 2, parts))


def items_of(*items: Item, names: Optional[Names] = None) -> str:
    """Give the text of the items of one saving that holds items."""
    parts = parts_of(manual=[Saving("disks attached to nothing", "", "Delete them.", items)])
    return drawn(lambda report: items_section(report, 5, parts, SUBSCRIPTIONS, names or PLAIN))


def disk(name: str, dollars: float, change: str = "", place: Place = PLACE) -> Item:
    """Give a disk item."""
    return Item(Kind.DISK, name, place, change, dollars)


class ManualTest(unittest.TestCase):
    """manual_section: a line for each saving, then their own total."""

    def test_each_line_has_its_assumption_and_what_to_do(self) -> None:
        """A line is the saving and its assumption, what the customer does, and its dollars."""
        text = table_of(parts_of(manual=[STOPPED, FEES]))
        self.assertIn("2 What you can save with a few manual steps", text)
        self.assertIn("Stopped VMs Deallocate them. \u2212$137", text)
        fees = "Cluster fees Assumption: the Free control plane is enough Change the cluster's tier. \u2212$73"
        self.assertIn(fees, text)

    def test_the_lines_add_up_to_their_own_total(self) -> None:
        """137 + 73 = $210, and nothing of the products' $66."""
        self.assertIn(
            "\u2212$73 Total \u2212$210", table_of(parts_of(kubernetes=[saving("spot", 66)], manual=[STOPPED, FEES]))
        )

    def test_the_total_is_said_to_be_apart_when_there_is_something_to_add_it_to(self) -> None:
        """With a saving of the products, the table says it is worked out after it and not added; without, nothing."""
        self.assertIn(SET_APART, table_of(parts_of(kubernetes=[saving("spot", 66)], manual=[FEES])))
        self.assertNotIn("added", table_of(parts_of(manual=[FEES])))

    def test_the_title_stays_on_the_page_where_its_table_starts(self) -> None:
        """Wherever the title falls on a page, its first line is under it, with what sets the total apart between."""
        parts = parts_of(kubernetes=[saving("spot", 66)], manual=[STOPPED])
        self.assertEqual(apart(lambda report: manual_section(report, 2, parts), TITLE, "Stopped"), [])


class ItemsTest(unittest.TestCase):
    """items_section: a card for each saving, with every item it counts."""

    def test_an_item_has_its_name_place_change_and_dollars(self) -> None:
        """Its place is its subscription's name and its region; the column of changes is there when one has it."""
        text = items_of(disk("disk 1", 135.17, "128 GB Premium"), disk("disk 2", 3.65))
        self.assertIn("5 The manual steps, item by item", text)
        self.assertIn("\u2212$139 a month Disks attached to nothing 2 items Name Change A month", text)
        self.assertIn("disk 1 subscription- one \xb7 westeurope 128 GB Premium \u2212$135.17", text)
        self.assertIn("disk 2 subscription- one \xb7 westeurope \u2212$3.65", text)

    def test_without_a_change_there_is_no_column_for_it(self) -> None:
        """An item table has a change's column only when an item has one."""
        self.assertIn("Name A month", items_of(disk("disk 1", 1)))

    def test_the_total_adds_the_cents_the_items_print(self) -> None:
        """Three of $3.654 print $3.65 each: 3 x 3.65 = $10.95, where 3 x 3.654 = 10.962 would print $10.96."""
        items = [disk(f"disk {n}", 3.654) for n in range(3)]
        self.assertIn("\u2212$3.65 Total \u2212$10.95", items_of(*items))

    def test_one_item_needs_no_total(self) -> None:
        """The card's one item and its heading give the sum already."""
        text = items_of(disk("disk 1", 1))
        self.assertIn("1 item ", text)
        self.assertNotIn("Total", text)

    def test_each_saving_has_its_card_in_order(self) -> None:
        """A card for each row of the table, in the table's order, whatever they save."""
        parts = parts_of(manual=[FEES, STOPPED])
        text = drawn(lambda report: items_section(report, 5, parts, SUBSCRIPTIONS, PLAIN))
        self.assertLess(text.index("Cluster fees 1 item"), text.index("Stopped VMs 1 item"))

    def test_the_title_stays_on_the_page_where_its_first_card_starts(self) -> None:
        """Wherever the title falls on a page, the first saving's first item is under it."""
        parts = parts_of(manual=[STOPPED])
        add = partial(items_section, number=5, parts=parts, subscriptions=SUBSCRIPTIONS, names=PLAIN)
        self.assertEqual(apart(add, ITEMS_TITLE, "a"), [])

    def test_every_item_is_printed_the_largest_first(self) -> None:
        """400 disks of $1.01 to $5.00, over many pages: each once, from $5.00 down to $1.01."""
        items = [disk(f"d{n:03d}", 1.01 + n / 100) for n in range(400)]
        text = items_of(*items)
        self.assertEqual(re.findall(r"\bd\d{3}\b", text), [f"d{n:03d}" for n in reversed(range(400))])
        # 1.01 to 5.00, added up: 400 x (1.01 + 5.00) / 2 = 1,202.00.
        self.assertIn("Total \u2212$1,202.00", text)

    def test_every_name_is_hidden_under_anonymize(self) -> None:
        """A disk, its account, its cluster, its namespace and the names in its change are hashes; its region stays."""
        place = Place(AWS, "123456789012", "region", "cluster1", "shop")
        items = [disk("disk1", 5, "made for the volume claim shop/data", place), disk("disk2", 4, 'was on "vm1"')]
        shown, hidden = items_of(*items), items_of(*items, names=HIDDEN)
        for name in ("disk1", "disk2", "123456789012", "cluster1", "shop", "data", "vm1", "subscription"):
            self.assertIn(name, shown)
            self.assertNotIn(name, hidden)
        self.assertIn("region", hidden)
        self.assertIn("made for the volume claim res-", hidden)
