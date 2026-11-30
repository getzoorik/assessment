"""Page 1, and the report's first part: what the products save.

Page 1 has the headline, under it what the saving is worth with the customer's own discounts, then the cost today, the
cost after, the saving and its share of the cost it is worked out on. What the customer can save with a few manual
steps stands under these, apart and smaller. The table has a line for each saving, and its lines add up to the headline.
"""

from datetime import date
from typing import List

from zoorik.format import usd
from zoorik.report.blocks import (
    GAP,
    SECTION_GAP,
    Card,
    Cell,
    Column,
    Kpi,
    Kpis,
    Report,
    Row,
    Section,
    Table,
    headline,
    text,
)
from zoorik.report.figures import assumption, less, percent, saving_cell, titled
from zoorik.report.parts import APART, Discount, Parts
from zoorik.report.pdf import GREEN_INK, MM, MUTED, Span, Spans, Style
from zoorik.savings import COMES_WITH_IT, DIRECT

# The product that makes the saving on clusters, and the one that makes it on disks.
KUBERNETES_BY, DISKS_BY = "Coral", "Amoeba"
# What each way a row is saved means, for the ways the rows have.
HOW = {
    DIRECT: "Direct: the product makes the change.",
    COMES_WITH_IT: "Comes with it: the cost goes when that change is made.",
}
NONE_FOUND = "No saving found yet"
SAME_DISCOUNT = "the discount stays the same on what is left"
MONTHS_A_YEAR = 12
NO_BREAK = "\u00a0"
COLUMNS = (Column(0.68), Column(0.18), Column(0.14, "r"))
LINE = Style(12)
NOTE = Style(8.25, MUTED)


def page_one(report: Report, parts: Parts, disclosed: str) -> None:
    """Add page 1's top: the headline, the discounts, the figures, what the manual steps save, and what is counted."""
    report.add(headline(heading(parts)))
    if parts.discount is not None:
        report.add(text(["With your current discounts: ", a_month(parts.discount.month), "."], LINE, 1.5), 3 * MM)
        report.add(text(discount_note(parts.discount, parts.saving), NOTE, 1.5))
    if parts.today > 0:
        report.add(Kpis(kpis(parts)), 6 * MM)
    if parts.saving > 0 and parts.manual_saving > 0:
        manual: Spans = [
            "With a few manual steps you can save ",
            a_month(parts.manual_saving),
            ". ",
            Span(APART, color=MUTED),
        ]
        report.add(text(manual, LINE, 1.5), 4 * MM)
    report.add(text(disclosed, NOTE, 1.5), 3 * MM)


def heading(parts: Parts) -> Spans:
    """Give the headline: what the products save; with no saving of theirs, what the manual steps save, if they do."""
    if parts.saving > 0:
        saving = a_month(parts.saving, f" ({parts.share}%)")
        return [f"{products(parts)} you ", saving, "" if parts.discount is None else " at list prices"]
    if parts.manual_saving > 0:
        return ["You can save ", a_month(parts.manual_saving), " with a few manual steps"]
    return [NONE_FOUND]


def products(parts: Parts) -> str:
    """Name the products that save something, with their verb, such as A saves, or A and B save."""
    names = [name for name, rows in ((KUBERNETES_BY, parts.kubernetes), (DISKS_BY, parts.disks)) if rows]
    return f"{' and '.join(names)} {'save' if len(names) > 1 else 'saves'}"


def a_month(dollars: int, more: str = "") -> Span:
    """Write a saving a month inside a sentence, and what follows it, on one line."""
    return Span(f"{usd(dollars)} a month{more}".replace(" ", NO_BREAK), True, GREEN_INK)


def discount_note(discount: Discount, saving: int) -> str:
    """Say what the customer pays for each dollar of list price, when, and what the line takes for granted."""
    cents = percent(discount.month, saving)
    bill = f"{day(discount.first)} to {day(discount.last)}"
    return f"You pay {cents} cents for each dollar of list price ({bill}). {assumption(SAME_DISCOUNT)}."


def day(when: date) -> str:
    """Write a day, such as 5 Jan 2026."""
    return f"{when.day} {when:%b %Y}"


def kpis(parts: Parts) -> List[Kpi]:
    """Give the figures: the cost today, and with a saving the cost after, the saving and its share of that cost."""
    costs = (("Kubernetes", parts.kubernetes_today), ("disk", parts.disks_today))
    cost = " and ".join(name for name, today in costs if today > 0)
    if parts.saving == 0:
        return [Kpi(usd(parts.today), f"{cost} cost a month, today")]
    return [
        Kpi(usd(parts.today), "cost a month,\ntoday"),
        Kpi(usd(parts.after), "cost a month,\nafter"),
        Kpi(less(parts.saving), f"saving a month,\nabout {usd(MONTHS_A_YEAR * parts.saving)} a year", GREEN_INK),
        Kpi(f"{parts.share}%", f"of today's\n{cost} cost", GREEN_INK),
    ]


def saved_section(report: Report, number: int, parts: Parts) -> None:
    """Add the table of what the products save, numbered number: a line for each saving, then their total."""
    by = [(KUBERNETES_BY, row) for row in parts.kubernetes] + [(DISKS_BY, row) for row in parts.disks]
    rows: List[Row] = [
        [Cell(titled(row.row), assumption(row.assumption), True), f"{product}, {row.todo}", saving_cell(row.month)]
        for product, row in by
    ]
    table = Table(COLUMNS, ["Saving", "How", "A month"], rows, ["Total", "", saving_cell(parts.saving)])
    report.add(Section(number, f"What {products(parts)}"), GAP, keep=True)
    ways = {row.todo for _, row in by}
    report.add(text(" ".join(HOW[way] for way in HOW if way in ways), NOTE, 1.5), SECTION_GAP, keep=True)
    report.add(Card.of(table), SECTION_GAP)
