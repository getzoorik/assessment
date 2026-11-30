"""The formats the pages share: a row's text as its title."""

import unittest

from zoorik.report.figures import titled


class FiguresTest(unittest.TestCase):
    """titled."""

    def test_a_title_starts_with_a_capital(self) -> None:
        """Only the first letter changes: EC2 and VM keep theirs."""
        self.assertEqual(titled("stopped VMs"), "Stopped VMs")
        self.assertEqual(titled("VM data disks into one pool"), "VM data disks into one pool")

    def test_a_first_word_with_a_digit_is_a_name_that_stays(self) -> None:
        """gp3 is written so wherever it stands."""
        self.assertEqual(titled("gp3 machine disks"), "gp3 machine disks")
