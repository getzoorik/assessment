"""The one report of a run: page 1, both parts' tables, the clusters, every manual step, then the closing."""

import itertools
from dataclasses import dataclass
from datetime import datetime
from typing import Tuple

from zoorik.cloud.azure import OtherDirectory
from zoorik.format import count
from zoorik.kubernetes.model import KubernetesResult
from zoorik.report.blocks import Report
from zoorik.report.closing import CloudUnread, closing, left_out, unread_rows
from zoorik.report.figures import DOT
from zoorik.report.kubernetes_pages import kubernetes_pages
from zoorik.report.names import Names
from zoorik.report.part_one import page_one, saved_section
from zoorik.report.part_two import items_section, manual_section
from zoorik.report.parts import Parts
from zoorik.report.summary import disclosure, missed, of_all

TITLE = "Cloud cost assessment"


@dataclass(frozen=True)
class Run:
    """What the report says of the run itself: its start, its usage sample window, and the clouds it read or not."""

    started: datetime
    sample_minutes: int
    # The clouds read, by name, such as Azure and AWS.
    clouds: Tuple[str, ...]
    unread: Tuple[CloudUnread, ...]
    elsewhere: Tuple[OtherDirectory, ...]


def report(kubernetes: KubernetesResult, parts: Parts, run: Run, names: Names) -> bytes:
    """Write the report of both parts as one PDF, the names in it as names gives them."""
    date = f"{run.started.day} {run.started:%B %Y}"
    read = [" and ".join(run.clouds)]
    if missed(kubernetes):
        read.append(f"{of_all(len(kubernetes.clusters), kubernetes)} read")
    elif kubernetes.clusters:
        read.append(count(len(kubernetes.clusters), "cluster"))
    document = Report(TITLE, DOT.join([*read, date]), date, DOT.join(["Zoorik cloud cost assessment", date]))
    page_one(document, parts, disclosure(kubernetes, run.started, run.sample_minutes))
    numbers = itertools.count(1)
    if parts.saving > 0:
        saved_section(document, next(numbers), parts)
    if parts.manual:
        manual_section(document, next(numbers), parts)
    if kubernetes.today > 0:
        kubernetes_pages(document, next(numbers), kubernetes, names)
    if parts.manual:
        items_section(document, next(numbers), parts, kubernetes.subscriptions, names)
    rows = [*left_out(kubernetes, run.unread, run.elsewhere, names), *unread_rows(parts.unread, names)]
    closing(document, next(numbers), rows, kubernetes)
    return document.pdf()
