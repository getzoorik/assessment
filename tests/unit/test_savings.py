"""The values every saving ends as: items to the cent, the row to the dollar."""

import unittest

from zoorik.savings import Item, Kind, Place, Saving, counted, joined

PLACE = Place("azure", "sub-1", "westeurope")


def item(name: str, dollars: float) -> Item:
    """Give an item of one resource."""
    return Item(Kind.RESOURCE, name, PLACE, "", dollars)


class SavingTest(unittest.TestCase):
    """A row's month."""

    def test_the_row_rounds_once(self) -> None:
        """1,000 addresses at $3.65 are $3,650.00, not 1,000 x $4."""
        items = tuple(item(f"ip-{i}", 3.65) for i in range(1000))
        self.assertEqual(Saving("Unused", "", "Delete them.", items).month, 3650)

    def test_the_row_adds_the_cents_its_items_print(self) -> None:
        """1,000 addresses at $3.654 print $3.65 each, so their row is 1,000 x 3.65 = $3,650, not $3,654."""
        items = tuple(item(f"ip-{i}", 3.654) for i in range(1000))
        self.assertEqual(Saving("Unused", "", "Delete them.", items).month, 3650)

    def test_many_items_dont_drift_below_a_half(self) -> None:
        """2,050 disks at $9.71 are $19,905.50, so $19,906, where floats add up to 19,905.499999999."""
        items = tuple(item(f"disk-{i}", 9.71) for i in range(2050))
        self.assertEqual(Saving("Unused", "", "Delete them.", items).month, 19906)

    def test_halves_go_up(self) -> None:
        """0.25 + 0.25 = 0.50, which is $1."""
        self.assertEqual(Saving("Unused", "", "", (item("a", 0.25), item("b", 0.25))).month, 1)

    def test_no_item_is_nothing(self) -> None:
        """A saving that counts nothing is $0."""
        self.assertEqual(Saving("Unused", "", "", ()).month, 0)


class CountedTest(unittest.TestCase):
    """The items a saving keeps."""

    def test_the_largest_comes_first_then_the_name(self) -> None:
        """$5 before the two of $2, which go by name."""
        found = counted([item("b", 2.0), item("a", 2.0), item("c", 5.0)])
        self.assertEqual([each.name for each in found], ["c", "a", "b"])

    def test_less_than_a_cent_is_left_out(self) -> None:
        """$0.004 is $0.00, $0.006 is $0.01, and a cost isn't a saving."""
        found = counted([item("less", 0.004), item("cent", 0.006), item("cost", -1.0), item("none", 0.0)])
        self.assertEqual([each.name for each in found], ["cent"])


class JoinedTest(unittest.TestCase):
    """Savings of the same row as one."""

    def test_a_row_has_the_items_of_all_its_savings_and_each_reason_once(self) -> None:
        """Unused comes first, as it does in the list, with $5 before $2, and what both lack is named once."""
        savings = [
            Saving("Unused", "", "Delete them.", (item("a", 2.0),), ("access denied",)),
            Saving("Stopped", "they stay off", "Deallocate them.", ()),
            Saving("Unused", "", "Delete them.", (item("b", 5.0),), ("access denied", "timed out")),
        ]
        self.assertEqual(
            joined(savings),
            (
                Saving("Unused", "", "Delete them.", (item("b", 5.0), item("a", 2.0)), ("access denied", "timed out")),
                Saving("Stopped", "they stay off", "Deallocate them.", ()),
            ),
        )

    def test_no_saving_is_no_row(self) -> None:
        """Nothing was read, so nothing is said."""
        self.assertEqual(joined([]), ())


if __name__ == "__main__":
    unittest.main()
