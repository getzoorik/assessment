"""The values every saving ends as: the row the report draws for it, and the things it counts."""

from dataclasses import dataclass, replace
from enum import Enum
from typing import Dict, Iterable, List, Tuple

from zoorik.format import cents, half_up

# How a row of the first part is saved, as its todo says: a product makes the change, or the cost goes with that change.
DIRECT, INDIRECT = "direct", "indirect"


class Kind(Enum):
    """A kind of name the report shows, by the prefix its hash takes."""

    SUBSCRIPTION = "sub-"
    ACCOUNT = "acct-"
    CLUSTER = "cluster-"
    POOL = "pool-"
    NAMESPACE = "ns-"
    WORKLOAD = "wl-"
    VM = "vm-"
    DISK = "disk-"
    RESOURCE = "res-"
    MOUNT = "mount-"
    # A machine or disk type: a name of the cloud's, which the report never hides.
    TYPE = ""


@dataclass(frozen=True)
class Place:
    """Where a thing is: its cloud, subscription or account and region, then its cluster and namespace ("" for none)."""

    cloud: str
    account: str
    region: str
    cluster: str = ""
    namespace: str = ""


@dataclass(frozen=True)
class Item:
    """One thing a saving counts: what it is, where, what changes ("" for nothing to add), and its dollars a month."""

    kind: Kind
    name: str
    place: Place
    change: str
    dollars: float


@dataclass(frozen=True)
class Saving:
    """A saving: its row, what it assumes ("" for nothing), what to do for it, its items, and what it lacks.

    In the first part, what to do is how it is saved: DIRECT or INDIRECT.
    """

    row: str
    assumption: str
    todo: str
    items: Tuple[Item, ...]
    # What couldn't be read for it, each once.
    unread: Tuple[str, ...] = ()

    @property
    def month(self) -> int:
        """Give the saving a month in whole dollars: its items added to the cent, then rounded half up."""
        # Adding thousands of cents in floats drifts, and by how much depends on Python's version.
        return half_up(cents(sum(cents(item.dollars) for item in self.items)))


def counted(items: Iterable[Item]) -> Tuple[Item, ...]:
    """Give the items that save a cent or more, the largest first, then by name."""
    worth = [item for item in items if cents(item.dollars) > 0]
    return tuple(sorted(worth, key=lambda item: (-item.dollars, item.name)))


def joined(savings: Iterable[Saving]) -> Tuple[Saving, ...]:
    """Give savings with one for each row, in the rows' order: the items of all of them, and what each lacks once."""
    rows: Dict[str, List[Saving]] = {}
    for saving in savings:
        rows.setdefault(saving.row, []).append(saving)
    return tuple(
        replace(
            group[0],
            items=counted(item for each in group for item in each.items),
            unread=tuple(dict.fromkeys(reason for each in group for reason in each.unread)),
        )
        for group in rows.values()
    )
