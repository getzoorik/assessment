"""The report's second part: what the customer can save with a few manual steps, line by line, then item by item.

The table has a line for each saving, with what the customer does for it, and its lines add up to a total of its own.
The pages after it name every item each saving counts, the largest first, and leave none out.
"""

from typing import List, Mapping

from zoorik.format import cents, count
from zoorik.report.blocks import (
    CARD_GAP,
    GAP,
    SECTION_GAP,
    Card,
    Cell,
    Column,
    Name,
    Report,
    Row,
    Section,
    Table,
    text,
)
from zoorik.report.figures import assumption, less, saving_cell, titled, to_the_cent
from zoorik.report.names import Names
from zoorik.report.parts import APART, Parts
from zoorik.report.pdf import MUTED, Style
from zoorik.savings import Item, Saving

TITLE = "What you can save with a few manual steps"
ITEMS_TITLE = "The manual steps, item by item"
COLUMNS = (Column(0.44), Column(0.42), Column(0.14, "r"))
ITEM_COLUMNS = (Column(0.52), Column(0.34), Column(0.14, "r"))
# An item table's columns when no item has a change to give.
NAME_COLUMNS = (Column(0.86), Column(0.14, "r"))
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


def items_section(report: Report, number: int, parts: Parts, subscriptions: Mapping[str, str], names: Names) -> None:
    """Add every item of the manual steps, numbered number: a card for each saving, the largest item first."""
    report.add(Section(number, ITEMS_TITLE), GAP, keep=True)
    for index, row in enumerate(parts.manual):
        report.add(items_card(row, subscriptions, names), CARD_GAP if index else SECTION_GAP)


def items_card(saving: Saving, subscriptions: Mapping[str, str], names: Names) -> Card:
    """Give a saving's items: each one's name over its place, what changes when one says so, and its dollars a month."""
    changes = any(item.change for item in saving.items)
    rows = [item_row(item, subscriptions, names, changes=changes) for item in saving.items]
    total = None
    if len(rows) > 1:
        total = ["Total", *[""] * changes, to_the_cent(sum(cents(item.dollars) for item in saving.items))]
    head = ["Name", *["Change"] * changes, "A month"]
    heading = Name(titled(saving.row), count(len(rows), "item"), f"{less(saving.month)} a month")
    return Card.of(Table(ITEM_COLUMNS if changes else NAME_COLUMNS, head, rows, total), heading)


def item_row(item: Item, subscriptions: Mapping[str, str], names: Names, *, changes: bool) -> Row:
    """Give an item's row, with a cell for its change in a table that has them."""
    change = [names.text(item.change)] if changes else []
    return [Cell(names.item(item), names.place(item, subscriptions), True), *change, to_the_cent(item.dollars)]
