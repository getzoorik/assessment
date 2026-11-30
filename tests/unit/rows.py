"""Made-up savings for the report's tests, and the parts they make."""

from datetime import date
from typing import Optional, Sequence, Tuple

from zoorik.cloud.keys import AZURE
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
