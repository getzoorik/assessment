"""The zoorik command: zoorik assess reads every signed-in cloud and writes one report.

run() is the whole command on a Runtime, which tests replace, and main() runs it on this computer. It reads what each
cloud's CLI covers, runs the Kubernetes, Disks and Account parts side by side, counts what can be saved on what they
leave, writes the report and says what it found. A stop signal ends the run at once, with a note of what had started in
the user's cloud. Nothing imports this module.
"""

import argparse
import os
import shutil
import sys
import textwrap
import traceback
from concurrent import futures
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from typing import Any, Callable, Dict, FrozenSet, List, NoReturn, Optional, Sequence, Tuple, TypeVar, Union, overload

from zoorik import CONTACT, __version__
from zoorik.account.assessment import (
    AccountAssessment,
    AccountCloud,
    AccountRead,
    AccountRows,
    aws_account,
    azure_account,
)
from zoorik.account.aws_billing import AwsBills
from zoorik.account.aws_unused import AwsUnused
from zoorik.account.azure_billing import AzureBills
from zoorik.account.azure_unused import AzureUnused
from zoorik.account.billing import BillReader, Bills, bill_days, read_bills, with_discounts
from zoorik.account.unused import Found, unused_resources
from zoorik.cloud.aws import AwsCli, AwsScope
from zoorik.cloud.azure import AzureCli, AzureScope, OtherDirectory
from zoorik.cloud.cli import Host, Window
from zoorik.cloud.shell import CloudShell, cloud_shell
from zoorik.cloud.started import StartedCommands
from zoorik.console import Console, ConsolePart
from zoorik.disks.assessment import SCOPE_WORDS, DiskCloud, DisksAssessment, aws_disks, azure_disks
from zoorik.disks.model import DisksResult
from zoorik.errors import AssessmentError, ReportNotWritable, ToolNotInstalled
from zoorik.format import count, usd
from zoorik.kubectl.direct import DirectKubeApi
from zoorik.kubectl.invoke import InvokeKubeApi
from zoorik.kubectl.usage import DEFAULT_SAMPLE_MINUTES, SampleWindow
from zoorik.kubernetes.assessment import (
    ClusterCloud,
    KubernetesAssessment,
    PriceLists,
    aws_clusters,
    azure_clusters,
    part_one,
)
from zoorik.kubernetes.aws_balancers import AwsBalancers
from zoorik.kubernetes.discovery import Readers
from zoorik.kubernetes.model import ClusterResult, KubernetesResult, LineResult
from zoorik.kubernetes.steps.gp3_disks import ROW as GP3_ROW
from zoorik.metrics.aws import AwsUse
from zoorik.metrics.azure import AzureUse
from zoorik.metrics.model import metric_window
from zoorik.output import report_folder, write_report
from zoorik.pricing.aws_ebs import AwsEbsPrices
from zoorik.pricing.azure_disks import AzureDiskPrices
from zoorik.pricing.balancer_prices import BalancerPrices
from zoorik.pricing.fees import AwsFees, AzureFees
from zoorik.pricing.http import UrllibHttpClient
from zoorik.pricing.machines import AwsMachinePrices, AzureMachinePrices, Capacity, System
from zoorik.pricing.price_list import PriceList
from zoorik.pricing.unused_prices import AwsUnusedPrices, AzureUnusedPrices
from zoorik.report.closing import CloudUnread
from zoorik.report.document import Run, report
from zoorik.report.figures import titled
from zoorik.report.names import Names
from zoorik.report.parts import Discount, Parts, disks_saving, gather
from zoorik.savings import DIRECT, Place, Saving
from zoorik.system.clock import SystemClock
from zoorik.system.runtime import Runtime, real_runtime

KUBERNETES = "Kubernetes"
DISKS = "Disks"
ACCOUNT = "Account"
# What the account's part reads, on the status line.
BALANCERS, UNUSED = "load balancers", "resource lists"
# A run a signal stops exits with 128 plus the signal's number, as a shell reports it: Ctrl-C gives 130.
SIGNAL_EXIT = 128
# How often the main thread wakes while it waits, so a stop signal's handler runs at once on every system.
WAIT_SECONDS = 0.25
PACKAGE = os.path.dirname(os.path.abspath(__file__))
DESCRIPTION = (
    "Zoorik's free cloud cost assessment. It reads the AKS and EKS clusters and the VM data disks of every Azure and "
    f"AWS account the az and aws CLIs are signed in to, and writes one PDF report for you to email to {CONTACT}."
)
ASSESS = "read every signed-in Azure and AWS account and write the report"
# What the parts count, below the options of assess --help.
STEPS = (
    "The Kubernetes saving, step by step, each step on what the one before left:\n"
    "  1. smaller pods: each container's request becomes its peak use x 1.1\n"
    "  2. spare machines: each pool's pods on as few of its machines as hold them\n"
    "  3. one big pool: each app on any of the cluster's machines, again after 4\n"
    "  4. cheaper machine types: the cheapest mix of types that holds every app\n"
    "  5. start-up containers: no more reserved than the app needs once it runs\n"
    "  6. pods that nothing recreates: moved too, so their machines can go\n"
    "  7. fewer copies at quiet times: each app with 3 or more copies and no\n"
    "     autoscaler runs 2 for 12 hours a day\n"
    "  8. autoscalers at quiet times: those that nothing else sets go to a minimum\n"
    "     of 2 for 12 hours a day\n"
    "  9. machine disks on gp3 (EKS): where that costs less than gp2\n"
    " 10. spot: 20% of the machines, rounded up, all month\n"
    "\n"
    "What you can save yourself, counted apart from that:\n"
    "  - non-production off at nights and weekends\n"
    "  - a 1-year commitment for the machines that run all day\n"
    "  - cluster fees and support fees: a control plane on a cheaper tier, and a\n"
    "    Kubernetes version in standard support\n"
    "  - shared load balancers (EKS): one for the Ingresses that can share one\n"
    "  - machines that never joined their cluster, and clusters with no apps\n"
    "  - disks attached to nothing, and cheaper types for the others\n"
    "  - stopped VMs that are still billed\n"
    "  - cheaper VM types, and ARM ones\n"
    "  - unused resources, such as public IPs and load balancers"
)
# argparse's own width on an 80-column terminal, which the description is wrapped to by hand beside the steps.
HELP_WIDTH = 78
START = "Zoorik cloud cost assessment {version}. It sends nothing to Zoorik; you send the report yourself."
IDLE = (
    "Cloud Shell closes a session after 20 minutes without a key press, so press Enter now and then until the "
    "report's path appears. If the run asks about disks first, answer it y or N: Enter alone answers N."
)
NO_CLI = (
    "This needs the Azure CLI (az) or the AWS CLI (aws), signed in. Open Azure Cloud Shell (shell.azure.com) or AWS "
    "CloudShell and run it there."
)
# How the report names what isn't known of the bills.
DISCOUNTS = "Your current discounts"
NOTHING = "Nothing to report: the run found no cluster machine or VM data disk with a list price, and no other saving."
STOPPED = "Stopped."
DOWNLOAD: Dict[Optional[CloudShell], Tuple[str, ...]] = {
    None: (),
    CloudShell.AZURE: ("Download it: Cloud Shell toolbar > Manage files > Download, then enter {path}",),
    CloudShell.AWS: (
        "Download it: Actions > Download file, then enter {path}",
        "(Download needs the full CloudShell page; if Actions is missing, open CloudShell in a new tab.)",
    ),
}

Scope = TypeVar("Scope")
First = TypeVar("First")
Second = TypeVar("Second")
Third = TypeVar("Third")


@dataclass(frozen=True)
class Options:
    """What zoorik assess was asked for."""

    out: Optional[str]
    sample_minutes: int
    no_invoke: bool
    anonymize: bool


@dataclass(frozen=True)
class Clouds:
    """The two cloud CLIs, and what each one covers or why it couldn't be read, such as not being installed."""

    azure: AzureCli
    aws: AwsCli
    azure_scope: Union[AzureScope, AssessmentError]
    aws_scope: Union[AwsScope, AssessmentError]

    @property
    def installed(self) -> bool:
        """Tell whether either CLI is installed."""
        return not all(isinstance(scope, ToolNotInstalled) for scope in (self.azure_scope, self.aws_scope))

    @property
    def read(self) -> Tuple[str, ...]:
        """Name the clouds whose CLI read what it covers."""
        found = ((self.azure.cloud, self.azure_scope), (self.aws.cloud, self.aws_scope))
        return tuple(cloud for cloud, scope in found if not isinstance(scope, AssessmentError))

    @property
    def unread(self) -> Tuple[CloudUnread, ...]:
        """Name each cloud whose CLI is installed but couldn't read, with why."""
        found = ((self.azure.cloud, self.azure_scope), (self.aws.cloud, self.aws_scope))
        return tuple(
            CloudUnread(cloud, str(scope))
            for cloud, scope in found
            if isinstance(scope, AssessmentError) and not isinstance(scope, ToolNotInstalled)
        )

    @property
    def elsewhere(self) -> Tuple[OtherDirectory, ...]:
        """Give the Azure directories the signed-in account reaches but the run doesn't read."""
        return self.azure_scope.elsewhere if isinstance(self.azure_scope, AzureScope) else ()

    def lines(self) -> List[str]:
        """Say what each installed CLI covers, or why it couldn't be read."""
        lines: List[str] = []
        if isinstance(self.azure_scope, AzureScope):
            subscriptions = count(len(self.azure_scope.subscriptions), "enabled subscription")
            lines.append(f"{self.azure.cloud}: {self.azure_scope.label}, {subscriptions}")
            lines += [f"{self.azure.cloud}: {other.note}" for other in self.azure_scope.elsewhere]
        if isinstance(self.aws_scope, AwsScope):
            regions = count(len(self.aws_scope.regions), "enabled region")
            lines.append(f"{self.aws.cloud}: account {self.aws_scope.account}, {regions}")
        return lines + [f"{cloud.cloud}: {cloud.reason}" for cloud in self.unread]


@dataclass(frozen=True)
class Resources:
    """What a cloud charges for beside machines and disks: the load balancers that clusters can share, and the rest."""

    shared: Tuple[Saving, ...]
    unused: Found


# Reads a cloud's resources, with the clusters whose Ingresses may share a load balancer and the metric window.
ResourceReader = Callable[[Sequence[Place], Window, ConsolePart], Resources]


@dataclass(frozen=True)
class CloudParts:
    """One cloud as each part of the run reads it, and what reads its bills and its other resources."""

    clusters: ClusterCloud
    disks: DiskCloud
    account: AccountCloud
    bills: BillReader
    resources: ResourceReader


@dataclass(frozen=True)
class Results:
    """What the parts found: the clusters, the VMs' disks, what the customer can save, row by row, and the bills."""

    kubernetes: KubernetesResult
    disks: DisksResult
    manual: Tuple[Saving, ...]
    bills: Bills

    @property
    def parts(self) -> Parts:
        """Give the report's two parts, with what the first is worth at the prices the customer pays."""
        rows, pools = part_one(self.kubernetes), disks_saving(self.disks)
        machines = [row for row in rows if row.row != GP3_ROW]
        found = with_discounts(machines, [*(row for row in rows if row.row == GP3_ROW), pools], self.bills)
        discount = None
        if found.month is not None:
            discount = Discount(found.month, self.bills.days.start.date(), self.bills.last.date())
        unread = Saving(DISCOUNTS, "", DIRECT, (), found.unread)
        today = (self.kubernetes.today, self.disks.today)
        return gather(today, rows, [pools], [*self.manual, unread], discount)


def main() -> None:
    """Run the zoorik command on this computer, and exit with its code."""
    sys.exit(run(sys.argv[1:], real_runtime(UrllibHttpClient(SystemClock()))))


def run(argv: Sequence[str], runtime: Runtime) -> int:
    """Run the zoorik command with argv on runtime, and give its exit code."""
    try:
        chosen = options(argv)
    except SystemExit:
        # --help, --version and a usage error end the run here, and its temporary folder goes with it.
        remove_temp(runtime.temp_root)
        raise
    started = StartedCommands()
    runtime.install_stop(lambda signum: end(runtime, started, STOPPED, SIGNAL_EXIT + signum))
    try:
        code = assess(chosen, runtime, started)
    # The one catch-all: anything else is a defect, which ends the run with a line to send to Zoorik.
    except Exception as error:
        end(runtime, started, f"Stopped by an unexpected error ({location(error)}).", 1, contact=True)
    unremoved = remove_temp(runtime.temp_root)
    if unremoved is not None:
        runtime.console.line(unremoved)
    return code


def options(argv: Sequence[str]) -> Options:
    """Read the command line; argparse exits on --help, --version and a usage error."""
    command = argparse.ArgumentParser(prog="zoorik", description=DESCRIPTION, allow_abbrev=False)
    command.add_argument("--version", action="version", version=f"zoorik {__version__}")
    commands = command.add_subparsers(dest="command", required=True, metavar="assess", help=ASSESS)
    assess_command = commands.add_parser(
        "assess",
        description=textwrap.fill(DESCRIPTION, HELP_WIDTH),
        epilog=STEPS,
        # The steps keep their lines, so the description is wrapped above.
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    assess_command.add_argument(
        "--out", metavar="PATH", help="the folder for the report, made if missing (default: the current folder)"
    )
    assess_command.add_argument(
        "--sample-minutes",
        metavar="N",
        type=minutes,
        default=DEFAULT_SAMPLE_MINUTES,
        help=f"how long to sample the clusters' usage (default {DEFAULT_SAMPLE_MINUTES}; 0 takes one sample)",
    )
    assess_command.add_argument(
        "--no-invoke",
        action="store_true",
        help="name the AKS clusters that only az aks command invoke can read as not assessed, instead of reading them",
    )
    assess_command.add_argument("--anonymize", action="store_true", help="hide every name the report shows")
    args = command.parse_args(argv)
    return Options(args.out, args.sample_minutes, args.no_invoke, args.anonymize)


def minutes(text: str) -> int:
    """Read --sample-minutes: a whole number of minutes, 0 or more."""
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("the sample window can't be negative")
    return value


def assess(chosen: Options, runtime: Runtime, started: StartedCommands) -> int:
    """Read every signed-in cloud, run both parts and write the report; give the exit code."""
    console = runtime.console
    try:
        folder = report_folder(chosen.out)
    except ReportNotWritable as error:
        console.line(f"Cannot write the report: {error}")
        return 1
    begun = runtime.clock.now()
    host = Host(runtime.runner, runtime.clock, runtime.temp_root, runtime.windows)
    clouds = read_clouds(host, started)
    if not clouds.installed:
        console.line(NO_CLI)
        return 0
    if not clouds.read:
        for line in clouds.lines():
            console.line(line)
        return 1
    shell = cloud_shell(runtime.env)
    for line in start_lines(clouds, shell):
        console.line(line)
    found = cloud_parts(clouds, chosen, runtime, host)
    results = run_parts(found, SampleWindow(chosen.sample_minutes), runtime)
    kubernetes, disks = results.kubernetes, results.disks
    console.clear_status()
    parts = results.parts
    if parts.today == 0 and not parts.manual:
        return nothing_found(console, clouds, kubernetes, disks, parts)
    facts = Run(begun, chosen.sample_minutes, clouds.read, clouds.unread, clouds.elsewhere)
    data = report(kubernetes, disks, parts, facts, Names(runtime.salt, anonymize=chosen.anonymize))
    try:
        path = write_report(folder, data, runtime.clock.now())
    except ReportNotWritable as error:
        console.line(f"Cannot write the report: {error}")
        return 1
    for line in end_lines(parts, path, shell):
        console.line(line)
    return 0


def read_clouds(host: Host, started: StartedCommands) -> Clouds:
    """Read what both cloud CLIs cover, side by side."""
    azure, aws = AzureCli(host, started), AwsCli(host, started)
    azure_scope, aws_scope = side_by_side(lambda: attempt(azure.scope), lambda: attempt(aws.scope))
    return Clouds(azure, aws, azure_scope, aws_scope)


def attempt(read: Callable[[], Scope]) -> Union[Scope, AssessmentError]:
    """Read a cloud's scope; a typed failure, such as a CLI that isn't installed, is the result instead."""
    try:
        return read()
    except AssessmentError as error:
        return error


def start_lines(clouds: Clouds, shell: Optional[CloudShell]) -> List[str]:
    """Give the lines that open a run: what it is, in Cloud Shell the idle warning, and what each CLI covers."""
    idle = [] if shell is None else [IDLE]
    return [START.format(version=__version__), *idle, *clouds.lines()]


def azure_parts(cli: AzureCli, scope: AzureScope, readers: Readers, runtime: Runtime) -> CloudParts:
    """Make the parts of the subscriptions of scope, which keep each price list and each metric they read."""
    machines, disks = AzureMachinePrices(runtime.http), AzureDiskPrices(runtime.http)
    prices, use = PriceLists(machines, disks, AzureFees(runtime.http)), AzureUse(cli, scope)
    hourly = partial(machines.hourly, capacity=Capacity.REGULAR, system=System.LINUX)
    subscriptions = tuple(subscription.id for subscription in scope.subscriptions)
    unused = AzureUnused(cli, AzureUnusedPrices(runtime.http, hourly), subscriptions)
    return CloudParts(
        clusters=azure_clusters(cli, scope, prices, readers, runtime.clock),
        disks=azure_disks(cli, scope, disks, use),
        account=azure_account(cli, scope, disks, machines, use),
        bills=AzureBills(cli, machines, disks),
        # An AKS cluster's Ingresses share a load balancer by themselves.
        resources=lambda _clusters, _window, part: Resources((), unused.read(part.progress(UNUSED))),
    )


def aws_parts(cli: AwsCli, scope: AwsScope, readers: Readers, runtime: Runtime) -> CloudParts:
    """Make the parts of the account of scope, which keep each price list and each metric they read."""
    machines, disks, clock = AwsMachinePrices(cli, runtime.clock), AwsEbsPrices(cli), runtime.clock
    prices, use, listed = PriceLists(machines, disks, AwsFees(cli)), AwsUse(cli), PriceList(cli)
    balancers = AwsBalancers(cli, BalancerPrices(listed), clock.now())

    def resources(with_apps: Sequence[Place], window: Window, part: ConsolePart) -> Resources:
        """Read the load balancers first: those that are to be shared are not unused."""
        shared = balancers.shared(with_apps, part.progress(BALANCERS))
        unused = AwsUnused(cli, AwsUnusedPrices(listed), scope, window, shared.taken)
        return Resources(shared.savings, unused.read(part.progress(UNUSED)))

    return CloudParts(
        clusters=aws_clusters(cli, scope, prices, readers, clock),
        disks=aws_disks(cli, scope, disks, use, clock),
        account=aws_account(cli, scope, disks, machines, use),
        bills=AwsBills(cli, machines, disks),
        resources=resources,
    )


def cloud_parts(clouds: Clouds, chosen: Options, runtime: Runtime, host: Host) -> List[CloudParts]:
    """Make the parts of each cloud whose CLI read what it covers."""
    invoke = None if chosen.no_invoke else partial(InvokeKubeApi, clouds.azure)
    readers = Readers(partial(DirectKubeApi, host), invoke)
    parts: List[CloudParts] = []
    if isinstance(clouds.azure_scope, AzureScope):
        parts.append(azure_parts(clouds.azure, clouds.azure_scope, readers, runtime))
    if isinstance(clouds.aws_scope, AwsScope):
        parts.append(aws_parts(clouds.aws, clouds.aws_scope, readers, runtime))
    return parts


def run_parts(clouds: Sequence[CloudParts], window: SampleWindow, runtime: Runtime) -> Results:
    """Read every part side by side, then count what the customer can save on what the first two leave."""
    console, clock = runtime.console, runtime.clock
    # One window for every metric, however long the run takes.
    measured = metric_window(clock)
    kubernetes = KubernetesAssessment([cloud.clusters for cloud in clouds], window, console.part(KUBERNETES))
    disks = DisksAssessment([cloud.disks for cloud in clouds], measured, runtime.prompt, console.part(DISKS))
    part = console.part(ACCOUNT)
    account = AccountAssessment([cloud.account for cloud in clouds], measured, part)
    clusters, pools, estate = side_by_side(kubernetes.run, disks.run, account.read)
    nodes = cluster_machines(clusters, pools, estate)
    pools, estate = pools.without(nodes), estate.without(nodes)
    readers = {cloud.account.key: cloud.bills for cloud in clouds}
    rows, bills, resources = side_by_side(
        lambda: account.count(estate, pools.taken, pools.pooled_vms),
        lambda: read_bills(readers, *billed(clusters, pools, estate), bill_days(clock.now())),
        lambda: read_resources(clouds, clusters, measured, part),
    )
    commitment = account.commitment(estate, (*clusters.all_day, *rows.all_day), bills)
    return Results(clusters, pools, manual_rows(clusters, rows, commitment, resources), bills)


def cluster_machines(clusters: KubernetesResult, pools: DisksResult, estate: AccountRead) -> FrozenSet[str]:
    """Name the VMs that are clusters' machines by their nodes alone: nothing in their cloud's records says so."""
    machines = (machine.id for each in estate.estates for machine in each.machines)
    return frozenset(each for each in (*(result.vm.id for result in pools.vms), *machines) if clusters.runs_on(each))


def billed(clusters: KubernetesResult, pools: DisksResult, estate: AccountRead) -> Tuple[List[Place], List[Place]]:
    """Give where every machine and every disk is whose bill says what is paid for it."""
    vms = [Place(result.vm.cloud, result.vm.account, result.vm.region) for result in pools.vms]
    machines = [machine.place for each in estate.estates for machine in each.machines]
    disks = [disk.place for each in estate.estates for disk in each.disks]
    return [*clusters.places, *vms, *machines], [*clusters.places, *vms, *disks]


def read_resources(
    clouds: Sequence[CloudParts], clusters: KubernetesResult, window: Window, part: ConsolePart
) -> Tuple[Resources, ...]:
    """Read every cloud's load balancers and unused resources, side by side; a load balancer counts in one of them."""
    places = [[place for place in clusters.with_apps if place.cloud == cloud.account.key] for cloud in clouds]
    return side_by_side(*(partial(cloud.resources, each, window, part) for cloud, each in zip(clouds, places)))


@overload
def side_by_side(first: Callable[[], First], second: Callable[[], Second], /) -> Tuple[First, Second]: ...


@overload
def side_by_side(
    first: Callable[[], First], second: Callable[[], Second], third: Callable[[], Third], /
) -> Tuple[First, Second, Third]: ...


@overload
def side_by_side(*calls: Callable[[], First]) -> Tuple[First, ...]: ...


def side_by_side(*calls: Callable[[], Any]) -> Tuple[Any, ...]:
    """Run calls in a thread each and give their results; a failure in any is raised at once.

    The main thread only waits, waking every WAIT_SECONDS. A stop signal's handler runs in it, so it must hold no lock
    the handler takes, and the short waits let the handler run at once on Windows too.
    """
    executor = ThreadPoolExecutor(len(calls))
    try:
        started = [executor.submit(call) for call in calls]
        waiting = set(started)
        while waiting:
            done, waiting = futures.wait(waiting, WAIT_SECONDS, futures.FIRST_EXCEPTION)
            for future in done:
                # A thread's failure is raised as soon as it is done, whether or not the others are.
                future.result()
        return tuple(future.result() for future in started)
    finally:
        # A thread still running when another fails is not waited for: the run is ending.
        executor.shutdown(wait=False)


def manual_rows(
    kubernetes: KubernetesResult, account: AccountRows, commitment: Saving, resources: Sequence[Resources]
) -> Tuple[Saving, ...]:
    """Give what the customer can save with steps of their own, row by row, in the order the report gives them."""
    return (
        account.scheduled,
        commitment,
        *kubernetes.fees,
        *(row for each in resources for row in each.shared),
        *kubernetes.unused,
        *account.disks,
        *account.machines,
        unused_resources(each.unused for each in resources),
    )


def nothing_found(
    console: Console, clouds: Clouds, kubernetes: KubernetesResult, disks: DisksResult, parts: Parts
) -> int:
    """Say why there is nothing to report; give 1 when something couldn't be read or priced, else 0."""
    for cluster in kubernetes.clusters:
        notes = "; ".join(sorted({line.note for line in unpriced(cluster)}))
        where = cluster.cluster
        console.line(f"Cluster {where.name} ({where.region}): {f'not priced, {notes}' if notes else 'no machines'}")
    vms: Dict[Tuple[str, str], int] = {}
    for result in disks.vms:
        if result.current is None:
            key = (result.vm.cloud, result.price_note)
            vms[key] = vms.get(key, 0) + 1
    for (cloud, note), number in vms.items():
        console.line(f"{count(number, SCOPE_WORDS[cloud][1])} not priced, {note}")
    for lacking in parts.unread:
        console.line(f"{'; '.join(map(titled, lacking.rows))}: {lacking.why}")
    console.line(NOTHING)
    return 1 if parts.unread or something_left_out(clouds, kubernetes, disks) else 0


def something_left_out(clouds: Clouds, kubernetes: KubernetesResult, disks: DisksResult) -> bool:
    """Tell whether anything couldn't be read or priced: a cloud, a scope, a cluster, a machine or a VM."""
    unread = clouds.unread or kubernetes.unread or kubernetes.not_assessed or disks.unread or disks.not_assessed
    machines = any(unpriced(cluster) for cluster in kubernetes.clusters)
    vms = any(result.current is None for result in disks.vms)
    return bool(unread) or machines or vms


def unpriced(cluster: ClusterResult) -> List[LineResult]:
    """Give a cluster's lines whose machines have no list price; a line with no machines today needs none."""
    return [line for line in cluster.lines if line.hourly is None and line.today > 0]


def end_lines(parts: Parts, path: str, shell: Optional[CloudShell]) -> List[str]:
    """Give the lines that end a run with a report: both parts' figures, where the report is and what next."""
    return [
        "",
        *figures(parts),
        f"Report: {path}",
        *(line.format(path=path) for line in DOWNLOAD[shell]),
        f"Please email it to {CONTACT}.",
    ]


def figures(parts: Parts) -> List[str]:
    """Give the lines of both parts' figures: the cost today and the saving, then what the manual steps save.

    A saving that the customer's discounts make smaller has a line of its own for what it is worth with them.
    """
    manual = [f"With a few manual steps: {usd(parts.manual_saving)} a month"] if parts.manual_saving > 0 else []
    if parts.today == 0:
        return manual
    discount = [] if parts.discount is None else [f"With your current discounts: {usd(parts.discount.month)} a month"]
    return [
        f"Cost today: {usd(parts.today)} a month, at list prices",
        f"Saving: {usd(parts.saving)} a month ({parts.share}%)",
        *discount,
        *(f"{line}, not added to the saving" for line in manual),
    ]


def end(runtime: Runtime, started: StartedCommands, opening: str, code: int, *, contact: bool = False) -> NoReturn:
    """End the run at once: end its programs, remove its temporary folder, write the note and exit with code.

    The note says what had started in the user's cloud, so the user knows what to look for in its logs.
    """
    runtime.runner.end_children()
    parts = [opening, started.note()]
    unremoved = remove_temp(runtime.temp_root)
    if unremoved is not None:
        parts.append(unremoved)
    if contact:
        parts.append(f"Please send this line to {CONTACT}.")
    runtime.console.note(" ".join(parts))
    runtime.exit_now(code)


def remove_temp(folder: str) -> Optional[str]:
    """Remove the run's temporary folder; give why it couldn't be removed, or None."""
    # A stop can come after the run has removed the folder itself.
    if not os.path.exists(folder):
        return None
    try:
        shutil.rmtree(folder)
    except OSError as error:
        return f"The temporary folder {folder} could not be removed ({error.strerror}); remove it yourself."
    return None


def location(error: BaseException) -> str:
    """Name an error's type and the innermost line of the package it passed through, such as zoorik/cli.py:120."""
    frames = [frame for frame in traceback.extract_tb(error.__traceback__) if frame.filename.startswith(PACKAGE)]
    # run() itself is the outermost frame, so there is always one in the package.
    frame = frames[-1]
    path = os.path.relpath(frame.filename, os.path.dirname(PACKAGE)).replace(os.sep, "/")
    return f"{type(error).__name__} at {path}:{frame.lineno}"


if __name__ == "__main__":
    main()
