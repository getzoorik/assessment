"""What reading an account has in common on both clouds: what couldn't be read, and what is new."""

from collections import Counter
from typing import Callable, Iterable, List, Optional, Tuple, TypeVar

from zoorik.cloud.fields import Unreadable
from zoorik.errors import AssessmentError
from zoorik.format import count

Value = TypeVar("Value")


class Unread:
    """What couldn't be read, for the disks and for the VMs, each once."""

    def __init__(self) -> None:
        """Start with everything read."""
        self.disks: List[str] = []
        self.machines: List[str] = []

    def attempt(self, what: str, read: Callable[[], Value], *lists: List[str]) -> Optional[Value]:
        """Give what read gives; when it fails, None, and why in each of the lists."""
        try:
            return read()
        except AssessmentError as error:
            for each in lists:
                each.append(f"{what} not read: {error}")
            return None


def left_out(what: str, n: int, reason: str, where: str = "") -> Tuple[str, ...]:
    """Say how many things aren't counted, where (such as " in eu-west-1") and why; nothing when there are none."""
    return (f"{count(n, what)}{where} not counted: {reason}",) if n else ()


def left_out_each(what: str, reasons: Iterable[str], where: str = "") -> Tuple[str, ...]:
    """Say how many things aren't counted, by the reason; reasons has one for each thing."""
    found = sorted(Counter(reasons).items())
    return tuple(text for reason, n in found for text in left_out(what, n, reason, where))


def unreadable(what: str, rows: Iterable[Unreadable], where: str = "") -> Tuple[str, ...]:
    """Say how many things' rows can't be read, by the reason."""
    return left_out_each(what, (row.reason for row in rows), where)


def made_since(created: str, start: str) -> bool:
    """Tell whether a resource was created since start, or may have been; both times are in UTC."""
    seconds = len("2026-01-05T09:00:00")
    return not created or created[:seconds] >= start[:seconds]
