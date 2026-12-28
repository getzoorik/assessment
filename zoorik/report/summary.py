"""What the cost today on page 1 holds: the machines in it, the prices they are at, and the usage read.

The cost today is the priced machines of every assessed cluster, each counted once.
"""

from datetime import datetime

from zoorik.format import count, usd
from zoorik.kubernetes.model import KubernetesResult

LIST_PRICES = "Public list prices, pay-as-you-go, USD, before any discount or commitment."


def window(minutes: int) -> str:
    """Name the usage sample window: the minutes of samples, or the one sample that 0 minutes takes."""
    return "one sample" if minutes == 0 else f"{count(minutes, 'minute')} of samples"


def missed(kubernetes: KubernetesResult) -> int:
    """Give how many clusters run that weren't read."""
    return sum(1 for cluster in kubernetes.not_assessed if cluster.runs)


def of_all(clusters: int, kubernetes: KubernetesResult) -> str:
    """Count clusters, such as 2 clusters, or 2 of 3 clusters where one that runs wasn't read."""
    total = count(len(kubernetes.clusters) + missed(kubernetes), "cluster")
    return f"{clusters} of {total}" if missed(kubernetes) else count(clusters, "cluster")


def disclosure(kubernetes: KubernetesResult, started: datetime, minutes: int) -> str:
    """Say what the cost today holds and the list prices it is at, and, when clusters count in it, the usage window."""
    if kubernetes.today == 0:
        return LIST_PRICES
    clusters = sum(1 for cluster in kubernetes.clusters if cluster.today > 0)
    held = f"the priced machines of {of_all(clusters, kubernetes)} ({usd(kubernetes.today)})"
    usage = f"Usage: peaks from {window(minutes)}, {started.day} {started:%B %Y %H:%M} UTC."
    return " ".join((f"Cost today: {held}, each cost counted once.", LIST_PRICES, usage))
