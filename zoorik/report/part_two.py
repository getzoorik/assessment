"""The report's second part: what the customer can save with a few manual steps.

The table has a line for each saving, with what the customer does for it, and its lines add up to a total of its own.
"""

from typing import List

from zoorik.report.blocks import (
    GAP,
    SECTION_GAP,
    Card,
    Cell,
    Column,
    Report,
    Row,
    Section,
    Table,
    text,
)
from zoorik.report.figures import assumption, saving_cell, titled
from zoorik.report.parts import APART, Parts
from zoorik.report.pdf import MUTED, Style

TITLE = "What you can save with a few manual steps"
COLUMNS = (Column(0.44), Column(0.42), Column(0.14, "r"))
LEFT = "Worked out on what is left after the saving above, with its own total."
NOTE = Style(8.25, MUTED)


def manual_section(report: Report, number: int, parts: Parts) -> None:
    """Add the table of the manual steps, numbered number: a line for each saving, then their total."""
    rows: List[Row] = [
        [Cell(titled(row.row), assumption(row.assumption), True), row.todo, saving_cell(row.month)]
        for row in parts.manual
    ]
    table = Table(COLUMNS, ["Saving", "What you do", "A month"], rows, ["Total", "", saving_cell(parts.manual_saving)])
    report.add(Section(number, TITLE), GAP, keep=True)
    if parts.saving > 0:
        report.add(text(f"{LEFT} {APART}", NOTE, 1.5), SECTION_GAP, keep=True)
    report.add(Card.of(table), SECTION_GAP)
