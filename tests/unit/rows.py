"""Made-up savings for the report's tests, the parts they make, and the text the report draws of them."""

from datetime import date
from typing import Callable, List, Optional, Sequence, Tuple

from tests.replay.golden import text
from zoorik.cloud.keys import AZURE
from zoorik.report.blocks import Report, Section
from zoorik.report.parts import Discount, Parts, gather
from zoorik.savings import DIRECT, Item, Kind, Place, Saving

PLACE = Place(AZURE, "sub-one", "westeurope")
FIRST, LAST = date(2026, 10, 14), date(2026, 11, 12)


def saving(row: str, *dollars: float, assumption: str = "", todo: str = DIRECT, unread: Sequence[str] = ()) -> Saving:
    """Give a saving with an item for each amount, called a, b and so on."""
    items = tuple(Item(Kind.RESOURCE, chr(ord("a") + n), PLACE, "", each) for n, each in enumerate(dollars))
    return Saving(row, assumption, todo, items, tuple(unread))


def parts_of(
    today: Tuple[int, int] = (730, 200),
    kubernetes: Sequence[Saving] = (),
    disks: Sequence[Saving] = (),
    manual: Sequence[Saving] = (),
    discounted: Optional[int] = None,
) -> Parts:
    """Gather parts from savings; discounted is what the saving is worth at the prices the customer pays."""
    discount = None if discounted is None else Discount(discounted, FIRST, LAST)
    return gather(today, kubernetes, disks, manual, discount)


def drawn(add: Callable[[Report], None]) -> str:
    """Give the text that add draws on a report's pages, its words parted by one space."""
    return " ".join(word for page in pages(add) for word in page)


def pages(add: Callable[[Report], None], above: int = 0) -> List[List[str]]:
    """Give the text of each page that add draws under above headings of 19.5 points each."""
    report = Report("Title", "Subtitle", "5 January 2026", "Footer")
    for number in range(above):
        report.add(Section(number, "Above"))
    add(report)
    return text(report.pdf())


def apart(add: Callable[[Report], None], title: str, row: str) -> List[int]:
    """Give how many headings above put title and the first word of its first row on two pages, of 0 to 44.

    44 headings are 858 points, more than a page of 842, so title stands at every height of one.
    """
    return [above for above in range(45) if not any({title, row} <= set(page) for page in pages(add, above))]
