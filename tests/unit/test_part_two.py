"""The second part: the manual steps' rows with their own total."""

import unittest

from tests.unit.rows import drawn, parts_of, saving
from zoorik.report.part_two import manual_section
from zoorik.report.parts import Parts

STOPPED = saving("stopped VMs", 137.24, todo="Deallocate them.")
FEES = saving("cluster fees", 73, assumption="the Free control plane is enough", todo="Change the cluster's tier.")
SET_APART = "Worked out on what is left after the saving above, with its own total. Not added to the saving."


def table_of(parts: Parts) -> str:
    """Give the text of the table of the manual steps."""
    return drawn(lambda report: manual_section(report, 2, parts))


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
