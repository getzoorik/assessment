"""The formats the pages share: an item's dollars to the cent, and a row's text as its title."""

import unittest

from zoorik.report.figures import titled, to_the_cent


class FiguresTest(unittest.TestCase):
    """to_the_cent and titled."""

    def test_an_items_dollars_have_two_decimals(self) -> None:
        """$1,234.5 has both its decimals, and $3.655 goes up to the next cent, as every half does."""
        self.assertEqual(to_the_cent(1234.5), "\u2212$1,234.50")
        self.assertEqual(to_the_cent(3.655), "\u2212$3.66")

    def test_a_title_starts_with_a_capital(self) -> None:
        """Only the first letter changes: EC2 and VM keep theirs."""
        self.assertEqual(titled("stopped VMs"), "Stopped VMs")
        self.assertEqual(titled("VM data disks into one pool"), "VM data disks into one pool")

    def test_a_first_word_with_a_digit_is_a_name_that_stays(self) -> None:
        """gp3 is written so wherever it stands."""
        self.assertEqual(titled("gp3 machine disks"), "gp3 machine disks")
