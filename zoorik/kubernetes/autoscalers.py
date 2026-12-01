"""Who sets an autoscaler's minimum: a person by hand, or something else that would set it again.

A tool, a file or a controller that writes an autoscaler puts its own minimum back, so there it changes only at its
source. The API server records which programs wrote an autoscaler, and the tools leave marks on it. Where the record
names a program the run doesn't know, or none for the minimum, something else counts as setting it.
"""

from dataclasses import dataclass
from typing import Dict, Iterable

from zoorik.kubectl.objects import Autoscaler, Writer
from zoorik.kubernetes.model import Workload

# The label on the autoscalers Zoorik makes, and the start of the names it writes under.
OURS = "zoorik"
OUR_WRITERS = "zoorik-"
# What writes for a person: the commands of kubectl that change an object once (its versions before 1.19 write all of
# them under the program's file name), the Kubernetes Dashboard, and a console that writes under its browser's name.
# kubectl apply and kubectl replace write what a file says.
BY_HAND = frozenset(
    {
        "dashboard",
        "kubectl",
        "kubectl-annotate",
        "kubectl-autoscale",
        "kubectl-create",
        "kubectl-edit",
        "kubectl-label",
        "kubectl-patch",
        "kubectl.exe",
        "Mozilla",
    }
)
# Headlamp, a console too, writes under its name and its version, such as Headlamp 0.38.0 (linux.
HEADLAMP = "Headlamp "
UPDATE = "Update"
# The control plane writes an autoscaler's status, never its minimum.
CONTROL_PLANE = "kube-controller-manager"
# The metrics Kubernetes takes from the pods. An autoscaler on any other, such as a queue's length, is left to whoever
# gives it that metric.
POD_METRICS = ("Resource", "ContainerResource")


@dataclass(frozen=True)
class Autoscaled:
    """How an app's autoscalers hold it: the fewest copies they keep, and whether something else sets that."""

    minimum: int
    managed: bool


def managed(autoscaler: Autoscaler) -> bool:
    """Tell whether something else sets an autoscaler's minimum, or may: anything but a person, by hand, or Zoorik.

    One told never to scale down counts too: a lower minimum leaves its copies, until whoever told it so lets it.
    """
    if any(metric not in POD_METRICS for metric in autoscaler.metrics) or not autoscaler.scales_down:
        return True
    if autoscaler.managed_by == OURS:
        return False
    writers = [each for each in autoscaler.writers if each.name != CONTROL_PLANE]
    return (
        autoscaler.managed_by != ""
        or autoscaler.owned
        or autoscaler.marked
        or not all(by_hand(each) for each in writers)
        or not any(each.minimum for each in writers)
    )


def by_hand(writer: Writer) -> bool:
    """Tell whether a program wrote an autoscaler for a person, at a command or in a console, or is Zoorik's."""
    known = writer.name in BY_HAND or writer.name.startswith(HEADLAMP)
    return writer.name.startswith(OUR_WRITERS) or (known and writer.operation == UPDATE)


def autoscaled(autoscalers: Iterable[Autoscaler]) -> Dict[Workload, Autoscaled]:
    """Give each app's autoscalers as one: the smallest of their minimums, and whether something else sets it.

    Kubernetes scales no app that two of them hold, so a person has to leave it one first.
    """
    found: Dict[Workload, Autoscaled] = {}
    for each in autoscalers:
        app = Workload(each.kind, each.namespace, each.name)
        other = found.get(app)
        if other is None:
            found[app] = Autoscaled(each.minimum, managed(each))
        else:
            found[app] = Autoscaled(min(other.minimum, each.minimum), True)
    return found
