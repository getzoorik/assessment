"""The report's two parts as rows: what Zoorik saves, and what the customer saves with a few manual steps.

Savings with the same row are one row, and a row that counts nothing is left out. The first part's rows add up to the
saving in the headline. The second part's add up to a total of its own, which is added to nothing.
"""

from dataclasses import dataclass, replace
from datetime import date
from typing import Dict, List, Optional, Sequence, Tuple

from zoorik.report.figures import percent
from zoorik.savings import Saving, counted

# What the report says beside the second part's total, so nobody adds it to the headline.
APART = "Not added to the saving."


@dataclass(frozen=True)
class Discount:
    """What the saving is worth a month at the prices the customer pays, and the first and last day of the bill read."""

    month: int
    first: date
    last: date


@dataclass(frozen=True)
class Unread:
    """Something that couldn't be read for a saving: the rows that lack it, and what and why."""

    rows: Tuple[str, ...]
    why: str


@dataclass(frozen=True)
class Parts:
    """Both parts' rows, the cost a month today the first part is worked out on, and what couldn't be read."""

    # The Kubernetes cost a month today.
    today: int
    # The first part's rows: those of the clusters.
    kubernetes: Tuple[Saving, ...]
    # The second part's rows.
    manual: Tuple[Saving, ...]
    # None when the customer pays list prices, or the discount changes no whole dollar of the saving.
    discount: Optional[Discount]
    unread: Tuple[Unread, ...]

    @property
    def saving(self) -> int:
        """Give what Zoorik saves a month: the first part's rows, added up."""
        return month(self.kubernetes)

    @property
    def after(self) -> int:
        """Give the cost a month after Zoorik's saving."""
        return self.today - self.saving

    @property
    def share(self) -> int:
        """Give Zoorik's saving in percent of the cost it is worked out on, halves up."""
        return percent(self.saving, self.today)

    @property
    def manual_saving(self) -> int:
        """Give what the customer saves a month with the manual steps: the second part's rows, added up."""
        return month(self.manual)


def month(rows: Sequence[Saving]) -> int:
    """Add up what rows save a month, in whole dollars."""
    return sum(row.month for row in rows)


def gather(today: int, kubernetes: Sequence[Saving], manual: Sequence[Saving], discount: Optional[Discount]) -> Parts:
    """Gather both parts from their savings; today is the cost a month of the clusters."""
    parts = Parts(today, merged(kubernetes), merged(manual), discount, unread([*kubernetes, *manual]))
    if discount is not None and discount.month == parts.saving:
        return replace(parts, discount=None)
    return parts


def merged(savings: Sequence[Saving]) -> Tuple[Saving, ...]:
    """Give the rows of savings, in order: those with the same row as one, and none for a row that counts nothing."""
    groups: Dict[str, List[Saving]] = {}
    for saving in savings:
        if counted(saving.items):
            groups.setdefault(saving.row, []).append(saving)
    return tuple(one_row(row, group) for row, group in groups.items())


def one_row(row: str, group: Sequence[Saving]) -> Saving:
    """Give a row's savings as one: the items all of them count, and each assumption and each thing to do once."""
    assumptions = dict.fromkeys(saving.assumption for saving in group if saving.assumption)
    todo = dict.fromkeys(saving.todo for saving in group)
    return Saving(row, "; ".join(assumptions), " ".join(todo), counted(item for each in group for item in each.items))


def unread(savings: Sequence[Saving]) -> Tuple[Unread, ...]:
    """Give what couldn't be read for savings, each once, with the rows that lack it."""
    rows: Dict[str, Dict[str, None]] = {}
    for saving in savings:
        for why in saving.unread:
            rows.setdefault(why, {})[saving.row] = None
    return tuple(Unread(tuple(lacking), why) for why, lacking in rows.items())
