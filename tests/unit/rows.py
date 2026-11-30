"""Made-up savings for the report's tests, the parts they make, and the text the report draws of them."""

from datetime import date
from typing import Callable, Optional, Sequence, Tuple

from tests.replay.golden import text
from zoorik.cloud.keys import AZURE
from zoorik.report.blocks import Report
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
    report = Report("Title", "Subtitle", "5 January 2026", "Footer")
    add(report)
    return " ".join(word for page in text(report.pdf()) for word in page)
