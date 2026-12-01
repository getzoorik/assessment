"""Page 1 and the first part: the headline, the figures, the manual steps apart, and the products' rows."""

import unittest
from typing import List

from tests.unit.rows import FIRST, LAST, apart, drawn, parts_of, saving
from zoorik.report.blocks import Kpi
from zoorik.report.part_one import (
    DISKS_BY,
    HOW,
    KUBERNETES_BY,
    NONE_FOUND,
    discount_note,
    heading,
    kpis,
    page_one,
    products,
    saved_section,
)
from zoorik.report.parts import APART, Discount, Parts
from zoorik.report.pdf import GREEN_INK, Span
from zoorik.savings import DIRECT, INDIRECT

SPARE = saving("spare machines", 292)
SPOT = saving("spot", 66, assumption="20% of the machines run on spot", todo=INDIRECT)
POOL = saving("VM data disks into one pool", 176)
MANUAL = saving("stopped VMs", 137.24, todo="Deallocate them.")
BOTH = f"{KUBERNETES_BY} and {DISKS_BY}"


def headline_of(parts: Parts) -> str:
    """Give the headline's text, with its no-break spaces."""
    return "".join(piece.text if isinstance(piece, Span) else piece for piece in heading(parts))


def page_of(parts: Parts) -> str:
    """Give the text of page 1's top, its no-break spaces as spaces."""
    return drawn(lambda report: page_one(report, parts, "What is counted.")).replace("\u00a0", " ")


def table_of(parts: Parts) -> str:
    """Give the text of the table of what the products save."""
    return drawn(lambda report: saved_section(report, 1, parts))


class HeadlineTest(unittest.TestCase):
    """heading: what the products save, in dollars and percent."""

    def test_both_products_save(self) -> None:
        """292 + 66 + 176 = $534 of 730 + 200 = $930, 57%; the figure stays on one line."""
        self.assertEqual(
            headline_of(parts_of(kubernetes=[SPARE, SPOT], disks=[POOL])),
            f"{BOTH} save you $534\u00a0a\u00a0month\u00a0(57%)",
        )

    def test_only_the_product_that_saves_is_named(self) -> None:
        """Clusters alone save 292 of 930, 31% (31.4); disks alone 176, 19% (18.9)."""
        clusters = headline_of(parts_of(kubernetes=[SPARE], disks=[saving("VM data disks into one pool")]))
        self.assertEqual(clusters, f"{KUBERNETES_BY} saves you $292\u00a0a\u00a0month\u00a0(31%)")
        disks = headline_of(parts_of(disks=[POOL]))
        self.assertEqual(disks, f"{DISKS_BY} saves you $176\u00a0a\u00a0month\u00a0(19%)")

    def test_with_a_discount_it_says_the_prices_are_list_prices(self) -> None:
        """The discount's own line gives the other figure, so the headline says which it is."""
        headline = headline_of(parts_of(kubernetes=[SPARE], discounted=206))
        self.assertEqual(headline, f"{KUBERNETES_BY} saves you $292\u00a0a\u00a0month\u00a0(31%) at list prices")

    def test_with_no_saving_of_the_products_the_manual_steps_are_the_headline(self) -> None:
        """Only a VM to deallocate, $137.24: $137, and no product is named."""
        headline = headline_of(parts_of(manual=[MANUAL]))
        self.assertEqual(headline, "You can save $137\u00a0a\u00a0month with a few manual steps")

    def test_with_no_saving_at_all_it_says_so(self) -> None:
        """No row in either part."""
        self.assertEqual(headline_of(parts_of()), NONE_FOUND)
        self.assertEqual(NONE_FOUND, "No saving found yet")


class PageOneTest(unittest.TestCase):
    """page_one: the figures, the discounts, and the manual steps apart."""

    def test_the_figures_are_today_after_the_saving_and_its_share(self) -> None:
        """$930 today, 930 - 534 = $396 after, 534 x 12 = $6,408 a year, 57% of the Kubernetes and disk cost."""
        self.assertEqual(
            kpis(parts_of(kubernetes=[SPARE, SPOT], disks=[POOL])),
            [
                Kpi("$930", "cost a month,\ntoday"),
                Kpi("$396", "cost a month,\nafter"),
                Kpi("\u2212$534", "saving a month,\nabout $6,408 a year", GREEN_INK),
                Kpi("57%", "of today's\nKubernetes and disk cost", GREEN_INK),
            ],
        )

    def test_the_share_names_only_a_cost_there_is(self) -> None:
        """Disks alone, 176 of 200: 88% of the disk cost; clusters alone, 66 of 730: 9% of the Kubernetes cost."""
        self.assertEqual(kpis(parts_of((0, 200), disks=[POOL]))[-1].label, "of today's\ndisk cost")
        self.assertEqual(kpis(parts_of((730, 0), kubernetes=[SPOT]))[-1].label, "of today's\nKubernetes cost")

    def test_with_no_saving_the_cost_today_stands_alone(self) -> None:
        """No after, no saving and no share of nothing."""
        self.assertEqual(kpis(parts_of((730, 200))), [Kpi("$930", "Kubernetes and disk cost a month, today")])

    def test_the_manual_steps_stand_apart_in_their_own_dollars(self) -> None:
        """$137 that is not in the $358, and five words say it isn't added."""
        page = page_of(parts_of(kubernetes=[SPARE, SPOT], manual=[MANUAL]))
        self.assertIn("With a few manual steps you can save $137 a month . Not added to the saving.", page)
        self.assertIn("\u2212$358 saving a month,", page)
        self.assertEqual(len(APART.split()), 5)

    def test_without_both_parts_there_is_nothing_to_set_apart(self) -> None:
        """With only one part's saving, the headline gives it, and the page says nothing of adding."""
        for parts in (parts_of(kubernetes=[SPARE]), parts_of(manual=[MANUAL])):
            page = page_of(parts)
            self.assertNotIn("With a few manual steps you can save", page)
            self.assertNotIn("added", page)

    def test_with_no_cost_today_there_are_no_figures(self) -> None:
        """An account with no cluster and no data disk has no cost to show a share of."""
        page = page_of(parts_of((0, 0), manual=[MANUAL]))
        self.assertNotIn("cost a month", page)
        self.assertIn("What is counted.", page)

    def test_the_discounts_have_a_line_with_what_they_rest_on(self) -> None:
        """$206 at their own prices of the $292, at the prices of the bill's days, with no figure the bill doesn't give.

        206 of 292 is 71 cents for a dollar, but that mixes clusters at one price with disks at another, and $2 of $3
        is 67 cents where the bill pays 50: no line says what they pay for each dollar.
        """
        page = page_of(parts_of(kubernetes=[SPARE], discounted=206))
        self.assertIn("With your current discounts: $206 a month . At the prices you paid from", page)
        self.assertNotIn("cents", page)

    def test_the_discounts_note_says_the_days_and_the_assumption(self) -> None:
        """The bill's first and last day, and that the discount stays the same on what is left."""
        self.assertEqual(
            discount_note(Discount(206, FIRST, LAST)),
            "At the prices you paid from 14 Oct 2026 to 12 Nov 2026. "
            "Assumption: the discount stays the same on what is left.",
        )

    def test_without_a_discount_there_is_no_line_of_it(self) -> None:
        """The customer pays list prices."""
        self.assertNotIn("discounts", page_of(parts_of(kubernetes=[SPARE])))


class SavedTest(unittest.TestCase):
    """saved_section: a line for each saving, then their total."""

    def test_each_line_has_its_assumption_its_product_and_how(self) -> None:
        """A line is the saving and its assumption, who makes it and how, and its dollars."""
        text = table_of(parts_of(kubernetes=[SPARE, SPOT], disks=[POOL]))
        assumption = "Assumption: 20% of the machines run on spot"
        self.assertIn(f"Spare machines {KUBERNETES_BY}, direct \u2212$292", text)
        self.assertIn(f"Spot {assumption} {KUBERNETES_BY}, indirect \u2212$66", text)
        self.assertIn(f"VM data disks into one pool {DISKS_BY}, direct \u2212$176", text)

    def test_the_lines_add_up_to_the_headline(self) -> None:
        """292 + 66 + 176 = $534, the headline's saving."""
        parts = parts_of(kubernetes=[SPARE, SPOT], disks=[POOL])
        self.assertIn(f"{DISKS_BY}, direct \u2212$176 Total \u2212$534", table_of(parts))
        self.assertEqual(parts.saving, 534)

    def test_the_title_names_the_products_that_save(self) -> None:
        """The table's title and the headline name the same products."""
        self.assertIn(f"1 What {BOTH} save ", table_of(parts_of(kubernetes=[SPARE], disks=[POOL])))
        self.assertIn(f"1 What {KUBERNETES_BY} saves ", table_of(parts_of(kubernetes=[SPARE])))
        self.assertEqual(products(parts_of(disks=[POOL])), f"{DISKS_BY} saves")

    def test_the_title_stays_on_the_page_where_its_table_starts(self) -> None:
        """Wherever the title falls on a page, its first line is under it."""
        parts = parts_of(kubernetes=[SPARE])
        title = f"What {KUBERNETES_BY} saves"
        self.assertEqual(apart(lambda report: saved_section(report, 1, parts), title, "Spare"), [])

    def test_what_direct_and_indirect_mean_is_said_when_a_line_has_it(self) -> None:
        """Both ways are explained when both are there, else the one that is."""
        direct, indirect = HOW[DIRECT], HOW[INDIRECT]
        self.assertEqual(direct, "Direct: the product makes the change.")
        self.assertEqual(indirect, "Indirect: the cost goes with a change the product makes.")
        said: List[str] = [table_of(parts_of(kubernetes=rows)) for rows in ([SPARE, SPOT], [SPARE], [SPOT])]
        self.assertIn(f"{direct} {indirect}", said[0])
        self.assertEqual([direct in each for each in said], [True, True, False])
        self.assertEqual([indirect in each for each in said], [True, False, True])
