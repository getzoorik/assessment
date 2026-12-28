"""The report's end: "Not in the saving yet", then "Next steps", which names the product.

"Not in the saving yet" names everything the run couldn't read or count, each with its reason: a cloud, another Azure
directory, a subscription or region whose clusters weren't listed, a cluster not assessed, a cluster's machines with no
list price, its GPU and Windows machines, why its usage or its volumes weren't read, its workloads kept at today's
requests, its nodes that are not machines, its cheaper machine types and its quiet times when they can't be counted,
its machines with no spot price, and what a saving of either part couldn't read.
"""

from dataclasses import dataclass, replace
from typing import List, Sequence, Union

from zoorik import CONTACT
from zoorik.cloud.azure import OtherDirectory
from zoorik.cloud.keys import AZURE, CLOUD_NAMES, PLATFORMS
from zoorik.format import count
from zoorik.kubernetes.model import ClusterResult, KubernetesResult
from zoorik.report.blocks import GAP, SECTION_GAP, Card, Cell, Column, NextSteps, Report, Row, Section, Table, fine
from zoorik.report.figures import DOT, sentence, titled
from zoorik.report.names import Names
from zoorik.report.parts import Unread
from zoorik.report.pdf import WHITE, Span
from zoorik.savings import Kind

BOOKING = "cal.com/zoorik/talk"
FINE_PRINT = "An estimate, not a quote. The run read your accounts and sent nothing."
# Why another directory's subscriptions are not read.
OTHER = "the run reads the directory az is signed in to"
# Why some nodes are not counted.
NOT_MACHINES = "Fargate, virtual and AKS-hosted nodes, and nodes that give pods no room, are not machines"
COLUMNS = (Column(0.2115), Column(0.7885))


@dataclass(frozen=True)
class CloudUnread:
    """A cloud whose CLI is installed but couldn't read, and why."""

    cloud: str
    reason: str


@dataclass(frozen=True)
class LeftOut:
    """A row of "Not in the saving yet": what was left out, a muted line under it, and why."""

    name: str
    meta: str
    why: str


def left_out(
    kubernetes: KubernetesResult, clouds: Sequence[CloudUnread], elsewhere: Sequence[OtherDirectory], names: Names
) -> List[LeftOut]:
    """Give the rows of "Not in the saving yet": the clouds, the scopes, then the clusters.

    Under --anonymize the names in their reasons are hidden, what a program printed with them.
    """
    rows = [LeftOut(cloud.cloud, "", cloud.reason) for cloud in clouds]
    rows += [
        LeftOut("Azure", "another directory", f"{count(len(other.subscriptions), 'subscription')} not read: {OTHER}")
        for other in elsewhere
    ]
    rows += [
        scope_row(scope.cloud, scope.name, f"clusters not listed: {scope.reason}", names) for scope in kubernetes.unread
    ]
    rows += [
        cluster_row(cluster.cloud, cluster.region, cluster.name, cluster.reason, names)
        for cluster in kubernetes.not_assessed
    ]
    for cluster in kubernetes.clusters:
        issues = cluster_issues(cluster)
        if issues:
            where = cluster.cluster
            rows.append(cluster_row(where.cloud, where.region, where.name, issues, names))
    return [replace(row, why=names.text(row.why)) for row in rows]


def scope_row(cloud: str, name: str, why: str, names: Names) -> LeftOut:
    """Give the row of a subscription or region whose clusters couldn't be listed."""
    if cloud == AZURE:
        return LeftOut(names.name(Kind.SUBSCRIPTION, name), "Azure subscription", why)
    return LeftOut(name, f"{CLOUD_NAMES[cloud]} region", why)


def cluster_row(cloud: str, region: str, name: str, why: str, names: Names) -> LeftOut:
    """Give a cluster's row, with its platform and its region, when its record gives one, under its name."""
    return LeftOut(names.name(Kind.CLUSTER, name), DOT.join(filter(None, (PLATFORMS[cloud], region))), why)


def cluster_issues(cluster: ClusterResult) -> str:
    """Say what of an assessed cluster the saving leaves out, and why; empty when nothing is."""
    issues = [*closed_machines(cluster), *cluster.cost_notes]
    if cluster.usage is not None:
        issues.append(f"usage not read, so its pods keep today's requests: {cluster.usage}")
    if cluster.volumes is not None:
        issues.append(f"pods with volume claims left in place: {cluster.volumes}")
    held = sum(1 for workload in cluster.workloads if workload.held)
    if held:
        them = "it" if held == 1 else "them"
        issues.append(f"{count(held, 'workload')} kept at today's requests: the machines have no room to raise {them}")
    if cluster.not_machines:
        issues.append(f"{count(cluster.not_machines, 'node')} not counted: {NOT_MACHINES}")
    if cluster.cheaper_types:
        issues.append(f"cheaper machine types not counted: {'; '.join(cluster.cheaper_types)}")
    if cluster.fewer_copies is not None:
        issues.append(f"fewer copies and autoscalers at quiet times not counted: {cluster.fewer_copies}")
    return "; ".join(issues)


def closed_machines(cluster: ClusterResult) -> List[str]:
    """Say which of a cluster's machines stay as they are, and why: those with no price, with a GPU and on Windows."""
    issues: List[str] = []
    unpriced = [line for line in cluster.lines if line.hourly is None]
    if unpriced:
        notes = "; ".join(sorted({line.note for line in unpriced}))
        issues.append(f"{count(sum(line.today for line in unpriced), 'machine')} not priced: {notes}")
    for machines, kind in ((cluster.gpu_machines, "GPU"), (cluster.windows_machines, "Windows")):
        if machines:
            them = "it is" if machines == 1 else "they are"
            issues.append(f"{count(machines, f'{kind} machine')} left as {them}")
    return issues


def unread_rows(unread: Sequence[Unread], names: Names) -> List[LeftOut]:
    """Give the row of each thing that couldn't be read for a saving: the savings that lack it, and why."""
    # A saving's name can hold commas, so they don't part the names.
    return [LeftOut("; ".join(map(titled, each.rows)), "", names.text(each.why)) for each in unread]


def closing(report: Report, number: int, rows: Sequence[LeftOut], kubernetes: KubernetesResult) -> None:
    """Add "Not in the saving yet", numbered number, if anything was left out; then "Next steps" and the fine print."""
    if rows:
        table = Table(COLUMNS, ["Name", "Why"], [left_out_cells(row) for row in rows])
        report.add(Section(number, "Not in the saving yet"), GAP, keep=True)
        report.add(Card.of(table), SECTION_GAP)
    report.add(NextSteps("Next steps", next_steps(kubernetes)), GAP, keep=True)
    report.add(fine(FINE_PRINT), SECTION_GAP)


def left_out_cells(row: LeftOut) -> Row:
    """Give a row's cells: its name over its muted line, and why as a sentence."""
    return [Cell(row.name, row.meta, True), sentence(row.why)]


def next_steps(kubernetes: KubernetesResult) -> List[Union[str, Span]]:
    """Give what to do next: email the PDF, book a call; then, with a Kubernetes cost, what Zoorik does."""
    spans: List[Union[str, Span]] = [
        "1. Email this PDF to ",
        Span(CONTACT, True, WHITE, f"mailto:{CONTACT}"),
        ".\u00a0\u00a02. Book 30 minutes: ",
        Span(BOOKING, True, WHITE, f"https://{BOOKING}"),
        ".",
    ]
    if kubernetes.today > 0:
        spans.append("\nZoorik rebalances pods and machines.")
    return spans
