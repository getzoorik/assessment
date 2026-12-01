"""What reading an account has in common on both clouds: what couldn't be read, and what is new."""

from collections import Counter
from typing import Callable, FrozenSet, Iterable, List, Mapping, Optional, Tuple, TypeVar

from zoorik.cloud.cli import TO_THE_SECOND
from zoorik.cloud.fields import Unreadable
from zoorik.errors import AssessmentError
from zoorik.format import count

Value = TypeVar("Value")
# What isn't counted of a thing, or not in full, and why.
Left = Tuple[str, str]
# What is in a key of the tags that the tools of Kubernetes and Amazon ECS give the VMs they schedule on.
SCHEDULER_TAGS = ("kubernetes.io", "k8s.io", "AmazonECSManaged")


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


def said(what: str, left: Iterable[Left]) -> Tuple[str, ...]:
    """Say what isn't counted, or not in full, with how many things, called what, each reason has."""
    return tuple(f"{count(n, what)} {kept}: {why}" for (kept, why), n in sorted(Counter(left).items()))


def unreadable(what: str, rows: Iterable[Unreadable], where: str = "") -> Tuple[str, ...]:
    """Say how many things' rows can't be read, by the reason."""
    return left_out_each(what, (row.reason for row in rows), where)


def made_since(created: str, start: str) -> bool:
    """Tell whether a resource was created since start, or may have been; both times are in UTC."""
    return not created or created[:TO_THE_SECOND] >= start[:TO_THE_SECOND]


def lowercase(ids: Iterable[str]) -> FrozenSet[str]:
    """Give ids in lowercase, as a cloud's records don't write one the same way everywhere."""
    return frozenset(each.lower() for each in ids)


def scheduled_on(tags: Mapping[str, str]) -> bool:
    """Tell whether a VM's tags say that a scheduler fills it by its size, whatever it uses."""
    return any(part in key for key in tags for part in SCHEDULER_TAGS)


def claim_of(tags: Mapping[str, str], namespace_tag: str, name_tag: str) -> str:
    """Name the Kubernetes volume claim that a disk's tags say it was made for; "" for none."""
    namespace, name = tags.get(namespace_tag, ""), tags.get(name_tag, "")
    return f"{namespace}/{name}" if namespace and name else ""
