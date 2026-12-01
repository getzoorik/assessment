"""What the cost today on page 1 holds: the machines and disks in it, the prices they are at, and the usage read.

The cost today is the priced machines of every assessed cluster plus every priced VM data disk, each counted once.
"""

from datetime import datetime
from typing import List

from zoorik.disks.model import DisksResult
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


def disclosure(kubernetes: KubernetesResult, disks: DisksResult, started: datetime, minutes: int) -> str:
    """Say what the cost today holds and the list prices it is at, and, when clusters count in it, the usage window."""
    held: List[str] = []
    if kubernetes.today > 0:
        clusters = sum(1 for cluster in kubernetes.clusters if cluster.today > 0)
        held.append(f"the priced machines of {of_all(clusters, kubernetes)} ({usd(kubernetes.today)})")
    if disks.today > 0:
        held.append(f"the priced data disks of {count(len(disks.vms), 'VM')} ({usd(disks.today)})")
    parts = [f"Cost today: {' and '.join(held)}, each cost counted once."] if held else []
    parts.append(LIST_PRICES)
    if kubernetes.today > 0:
        parts.append(f"Usage: peaks from {window(minutes)}, {started.day} {started:%B %Y %H:%M} UTC.")
    return " ".join(parts)
