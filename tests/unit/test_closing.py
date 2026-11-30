"""Not in the saving yet: what couldn't be read for a saving, with the rows that lack it."""

import unittest

from tests.unit.rows import parts_of, saving
from zoorik.report.closing import LeftOut, unread_rows
from zoorik.report.names import Names

PLAIN = Names("0123456789abcdef", anonymize=False)
HIDDEN = Names("0123456789abcdef", anonymize=True)


class UnreadRowsTest(unittest.TestCase):
    """unread_rows, on the parts' savings."""

    def test_what_two_savings_lack_has_one_row(self) -> None:
        """Two steps of a cluster lack the same read: one row names both, with no place and no cost.

        A name holds commas of its own, so a semicolon parts the two.
        """
        why = "scheduled jobs: cronjobs not readable"
        parts = parts_of(
            manual=[
                saving("autoscalers in Git, Helm or KEDA", 73, unread=[why]),
                saving("broken pods, and jobs for the hours they run", unread=[why]),
            ]
        )
        name = "Autoscalers in Git, Helm or KEDA; Broken pods, and jobs for the hours they run"
        self.assertEqual(unread_rows(parts.unread, PLAIN), [LeftOut(name, "", why, None)])

    def test_each_thing_a_saving_lacks_has_its_row(self) -> None:
        """One saving, two reasons: two rows, in the order the saving gives them."""
        parts = parts_of(manual=[saving("cheaper disk types", unread=["no price for A", "no price for B"])])
        rows = unread_rows(parts.unread, PLAIN)
        self.assertEqual(
            [(row.name, row.why) for row in rows],
            [
                ("Cheaper disk types", "no price for A"),
                ("Cheaper disk types", "no price for B"),
            ],
        )

    def test_a_name_in_it_is_hidden_under_anonymize(self) -> None:
        """A load balancer's name in double quotes is a hash; the row's title and the rest of the text stay."""
        parts = parts_of(
            manual=[saving("shared load balancer", unread=['rules of "shop-web" not read: access denied'])]
        )
        [row] = unread_rows(parts.unread, HIDDEN)
        self.assertRegex(row.why, "^rules of res-[0-9a-f]{8} not read: access denied$")
        self.assertEqual(row.name, "Shared load balancer")
