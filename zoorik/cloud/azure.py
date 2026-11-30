"""Azure through az: the account, AKS, Resource Graph, Azure Monitor, Run Command and the Compute SKUs.

AzureCli is the only class that builds az commands. Each answer is parsed into the dataclasses below, with a field
Optional only where Azure documents that it may leave it out or send null.
"""

import json
import math
import re
import urllib.parse
from dataclasses import dataclass
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

from zoorik.cloud.cli import DEFAULT_TIMEOUT, CloudCli, Host, Reason, Tool, Window, kubeconfig_file, utc_text
from zoorik.cloud.fields import Listed, Record, listed, records_of
from zoorik.cloud.started import StartedCommands
from zoorik.errors import (
    AccessDenied,
    CommandFailed,
    CommandTimedOut,
    NotSignedIn,
    Throttled,
    UnexpectedResponse,
)
from zoorik.format import count
from zoorik.system.memo import Memo

# Rows are tried in order and the first match wins, so the specific rows come before the general ones. Throttling
# comes first: a throttled call is tried again whatever else its error says.
AZURE_REASONS = (
    Reason(
        r"too ?many ?requests|throttl|rate exceeded|\b429\b", Throttled, "Azure is throttling requests; try again later"
    ),
    Reason(
        r"runcommand/action",
        AccessDenied,
        "no permission to use Run Command (Microsoft.Compute/virtualMachines/runCommand/action)",
    ),
    Reason(
        r"failed to connect to msi|msi token audience",
        NotSignedIn,
        "Cloud Shell sign-in issue; run az login, then run this again",
    ),
    Reason(r"aadsts", NotSignedIn, "Entra ID sign-in failed; run az login, then run this again"),
    Reason(r"please run 'az login'", NotSignedIn, "not signed in to Azure; run az login"),
    Reason(r"az login", NotSignedIn, "Azure sign-in has expired; run az login"),
    Reason(r"authorizationfailed|forbidden", AccessDenied, "access denied"),
    Reason(r"execution is in progress", CommandFailed, "another Run Command is already running on this VM"),
    Reason(r"vmagentstatuscommunicationerror", CommandFailed, "the VM agent is not reporting"),
    Reason(r"vm agent", CommandFailed, "the VM agent is not ready"),
    Reason(r"deallocat", CommandFailed, "the VM is not running"),
    Reason(
        r"vmextensionprovisioning|vmextensionhandler",
        CommandFailed,
        "Azure could not start its Run Command extension on the VM",
    ),
    Reason(r"subscriptionnotfound", CommandFailed, "subscription not found"),
    Reason(r"resourcenotfound", CommandFailed, "not found"),
    Reason(r"timed out", CommandTimedOut, "no answer in time"),
)

AZURE = Tool(
    cloud="Azure",
    output=("-o", "json", "--only-show-errors"),
    # az's own usage telemetry is off for the run's calls.
    overrides={"AZURE_CORE_COLLECT_TELEMETRY": "false"},
    reasons=AZURE_REASONS,
    cmd_script=True,
)

# az aks list answers slowly in subscriptions with many clusters; Run Command and the Compute SKUs take minutes.
CLUSTERS_TIMEOUT = 180.0
RUN_COMMAND_TIMEOUT = 300.0
SKUS_TIMEOUT = 300.0
# How often the result of a command invoke is read while the command runs, and the states it ends in.
COMMAND_POLL_SECONDS = 10.0
COMMAND_ENDED = ("Succeeded", "Failed", "Canceled")
COMMAND_RESULTS_API = "2025-07-01"
GRAPH_URL = "/providers/Microsoft.ResourceGraph/resources?api-version=2022-10-01"
# Resource Graph takes at most 1,000 subscriptions in one query, and gives at most 1,000 rows a page.
GRAPH_BATCH = 1000
SKUS_API = "2021-07-01"
METRICS_API = "2023-10-01"
# Where each Azure cloud, by its name in az, answers Azure Monitor's batch reads, a region's name before it.
METRICS_HOSTS = {
    "AzureCloud": "metrics.monitor.azure.com",
    "AzureUSGovernment": "metrics.monitor.azure.us",
    "AzureChinaCloud": "metrics.monitor.azure.cn",
}
# The most series of one metric that Azure Monitor gives of one resource; a VM has at most 64 data disks.
SERIES_A_RESOURCE = 500
# Run Command's answer marks where the script's output starts and where its errors start.
STDOUT_MARK = "[stdout]"
STDERR_MARK = "[stderr]"
# The provider id of a cluster's node opens with its VM's subscription.
NODE_SUBSCRIPTION = re.compile(r"azure:///subscriptions/([^/]+)/", re.IGNORECASE)
# Azure's burstable sizes are the B-series, whose families all start so.
BURSTABLE_FAMILY = "standardb"
# Azure's GPU sizes are the N-series, whose names all start so; some of them list no GPUs.
GPU_SERIES = "standard_n"

SUBSCRIPTIONS_QUERY = "resourcecontainers | where type =~ 'microsoft.resources/subscriptions' | project subscriptionId"
VM_QUERY = """resources
| where type =~ 'microsoft.compute/virtualmachines'
| project id, name, resourceGroup, subscriptionId, location, zones,
    size = tostring(properties.hardwareProfile.vmSize),
    osType = tostring(properties.storageProfile.osDisk.osType),
    power = tostring(properties.extended.instanceView.powerState.code),
    availabilitySet = tostring(properties.availabilitySet.id),
    dataDisks = properties.storageProfile.dataDisks
| order by id asc"""
# A true or false is read as a text: Resource Graph gives one it made itself as 1 or 0.
DISK_QUERY = """resources
| where type =~ 'microsoft.compute/disks'
| project id, subscriptionId, location, sku = tostring(sku.name), tier = tostring(properties.tier),
    sizeGb = toint(properties.diskSizeGB),
    iops = tolong(properties.diskIOPSReadWrite), mbps = tolong(properties.diskMBpsReadWrite),
    ade = tostring(properties.encryptionSettingsCollection.enabled), maxShares = toint(properties.maxShares)
| order by id asc"""
# Resource Graph keeps each change of a resource's properties for 14 days.
CHANGES_QUERY = """resourcechanges
| extend changed = properties.changes, kind = tolower(tostring(properties.targetResourceType))
| where (kind == 'microsoft.compute/disks' and isnotnull(changed['managedBy']))
    or (kind == 'microsoft.compute/virtualmachines' and isnotnull(changed['properties.hardwareProfile.vmSize']))
    or (kind == 'microsoft.compute/virtualmachinescalesets' and isnotnull(changed['sku.name']))
| project id = tolower(tostring(properties.targetResourceId)), heldBy = tostring(changed['managedBy'].previousValue)
| distinct id, heldBy
| order by id asc, heldBy asc"""
MANAGED_GROUPS_QUERY = """resourcecontainers
| where type =~ 'microsoft.resources/subscriptions/resourcegroups' and isnotempty(managedBy)
| project subscriptionId, name, managedBy
| order by subscriptionId asc, name asc"""


@dataclass(frozen=True)
class Subscription:
    """An enabled subscription, and the directory (tenant) it belongs to."""

    id: str
    name: str
    tenant: str


@dataclass(frozen=True)
class OtherDirectory:
    """A directory the signed-in account reaches but the run doesn't read, with its enabled subscriptions."""

    tenant: str
    subscriptions: Tuple[Subscription, ...]

    @property
    def note(self) -> str:
        """Say why the directory's subscriptions are not read, and how to include them."""
        them = "it" if len(self.subscriptions) == 1 else "them"
        return (
            f"{count(len(self.subscriptions), 'subscription')} in another Azure directory; to include {them}, "
            f"run az login --tenant {self.tenant} and run this again"
        )


@dataclass(frozen=True)
class AzureScope:
    """What the run reads of Azure: the signed-in directory and its enabled subscriptions."""

    # The directory's name and domain, or its id where az gives neither.
    label: str
    subscriptions: Tuple[Subscription, ...]
    elsewhere: Tuple[OtherDirectory, ...]


@dataclass(frozen=True)
class AccessProfile:
    """How a cluster's API server may be reached (apiServerAccessProfile); each setting None when not set."""

    private_cluster: Optional[bool]
    authorized_ip_ranges: Optional[Tuple[str, ...]]
    run_command_disabled: Optional[bool]


@dataclass(frozen=True)
class AksCluster:
    """One AKS cluster's record: what says how it is read. Its pools come from its machines."""

    subscription: str
    name: str
    resource_group: str
    location: str
    # powerState.code, such as Running or Stopped; None when Azure doesn't report it.
    power: Optional[str]
    # None for a public cluster with no access settings.
    access: Optional[AccessProfile]
    # aadProfile is set, so users sign in through Entra ID.
    entra_id: bool


@dataclass(frozen=True)
class DataDiskRef:
    """A data disk as a VM's record lists it."""

    lun: int
    # managedDisk.id, empty when the record leaves it out; None for an unmanaged (VHD) disk.
    managed_disk: Optional[str]
    # diskSizeGB as the VM record has it, which only an unmanaged disk needs.
    size_gb: Optional[int]


@dataclass(frozen=True)
class VmRecord:
    """One VM, as Resource Graph gives it."""

    id: str
    name: str
    resource_group: str
    subscription: str
    location: str
    # None for a VM in no availability zone.
    zones: Optional[Tuple[str, ...]]
    # In an availability set.
    in_set: bool
    size: str
    os_type: str
    # Such as PowerState/running; empty when Azure doesn't report it.
    power: str
    data_disks: Tuple[DataDiskRef, ...]


@dataclass(frozen=True)
class DiskRecord:
    """One managed disk, as Resource Graph gives it; the performance figures are None where the disk has none."""

    id: str
    subscription: str
    location: str
    sku: str
    tier: str
    # Azure documents diskSizeGB as optional on a disk being created from another source.
    size_gb: Optional[int]
    iops: Optional[int]
    mbps: Optional[int]
    # Azure Disk Encryption is on (encryptionSettingsCollection.enabled).
    ade: bool
    # None for a disk that is not shared.
    max_shares: Optional[int]


@dataclass(frozen=True)
class ManagedGroup:
    """A resource group that another Azure resource manages, such as an AKS cluster's node group."""

    subscription: str
    name: str
    managed_by: str


@dataclass(frozen=True)
class Changes:
    """What changed in the last 14 days, by the resources' ids in lowercase."""

    # Disks attached or detached, and VMs and scale sets that took another size.
    changed: FrozenSet[str]
    # The disks among them that a VM let go.
    detached: FrozenSet[str]


@dataclass(frozen=True)
class MetricBatch:
    """One read of Azure Monitor: metrics of up to 50 resources of one subscription, region and type."""

    subscription: str
    region: str
    # The resource type, such as Microsoft.Compute/virtualMachines.
    namespace: str
    # The resources' ids, which Azure Monitor takes in lowercase.
    resources: Tuple[str, ...]
    metrics: Tuple[str, ...]
    aggregations: Tuple[str, ...]
    # How long each point is, such as PT1H.
    interval: str
    # The dimension whose values come apart; empty for metrics that have none.
    dimension: str


@dataclass(frozen=True)
class MetricPoint:
    """One point of an Azure Monitor metric; a figure is None where it wasn't asked for, or there is no data."""

    stamp: str
    maximum: Optional[float]
    minimum: Optional[float]
    average: Optional[float]
    count: Optional[float]


@dataclass(frozen=True)
class MetricSeries:
    """An Azure Monitor metric's points of one resource, for one value of the dimension asked ("" without one)."""

    metric: str
    value: str
    points: Tuple[MetricPoint, ...]


@dataclass(frozen=True)
class ResourceMetrics:
    """What Azure Monitor gave of one resource, and the code of the failure where it couldn't give a metric."""

    series: Tuple[MetricSeries, ...]
    error: str


@dataclass(frozen=True)
class ComputeSku:
    """One VM size or disk type in a region, as offered to one subscription."""

    resource_type: str
    name: str
    family: Optional[str]
    capabilities: Mapping[str, str]
    # The zones it is offered in to the subscription; empty in a region without zones.
    zones: FrozenSet[str]
    # False when the subscription may not use it anywhere in the region.
    offered: bool
    # The zones that offer it with Ultra Disk (UltraSSDAvailable in its zone details).
    ultra_ssd_zones: FrozenSet[str]

    @property
    def vcpus(self) -> Optional[int]:
        """Give the vCPUs a machine of the size runs, fewer than the vCPUs listed for a constrained size."""
        return self._integer("vCPUsAvailable")

    @property
    def memory_gb(self) -> Optional[float]:
        """Give the size's memory, in GB as Azure lists it; None when the SKU lists no such number."""
        try:
            memory = float(self.capabilities.get("MemoryGB", ""))
        except ValueError:
            return None
        return memory if math.isfinite(memory) else None

    @property
    def architecture(self) -> Optional[str]:
        """Give the size's CPU architecture, x64 or Arm64."""
        return self.capabilities.get("CpuArchitectureType")

    @property
    def premium_io(self) -> Optional[bool]:
        """Tell whether the size takes Premium SSD disks."""
        return self._flag("PremiumIO")

    @property
    def max_data_disks(self) -> Optional[int]:
        """Give how many data disks the size takes."""
        return self._integer("MaxDataDiskCount")

    @property
    def uncached_iops(self) -> Optional[int]:
        """Give the size's uncached disk IOPS limit."""
        return self._integer("UncachedDiskIOPS")

    @property
    def uncached_mbps(self) -> Optional[int]:
        """Give the size's uncached disk throughput limit, in MB/s of 10^6 bytes."""
        per_second = self._integer("UncachedDiskBytesPerSecond")
        return None if per_second is None else per_second // 1_000_000

    @property
    def gpu(self) -> bool:
        """Tell whether the size has GPUs (the N-series)."""
        return self.name.lower().startswith(GPU_SERIES)

    @property
    def burstable(self) -> bool:
        """Tell whether the size is burstable (the B-series)."""
        return self.family is not None and self.family.lower().startswith(BURSTABLE_FAMILY)

    @property
    def ultra_ssd(self) -> bool:
        """Tell whether the size takes Ultra Disk in the region outside its zones (UltraSSDAvailable of the size)."""
        return self._flag("UltraSSDAvailable") is True

    def _integer(self, name: str) -> Optional[int]:
        """Read a whole-number capability; None when the SKU lists no such number."""
        text = self.capabilities.get(name, "")
        return int(text) if text.isdecimal() else None

    def _flag(self, name: str) -> Optional[bool]:
        """Read a True or False capability; None when the SKU lists neither."""
        text = self.capabilities.get(name)
        return text == "True" if text in ("True", "False") else None


@dataclass(frozen=True)
class RegionSkus:
    """The VM sizes and disk types of one region, as offered to one subscription."""

    # By name in lowercase: AKS and the VM records may write a size's name in another case.
    vm_sizes: Mapping[str, ComputeSku]
    disk_types: Mapping[str, ComputeSku]


class AzureCli:
    """Azure, read through az."""

    cloud = "Azure"

    def __init__(self, host: Host, started: StartedCommands) -> None:
        """Run az on host; keep each command invoke and Run Command start in started."""
        self._cli = CloudCli(AZURE, host)
        self._clock = host.clock
        self._temp_root = host.temp_root
        self._started = started
        self._metrics_host: Memo[None, str] = Memo(self._read_metrics_host)
        self._readable: Memo[Tuple[str, ...], Tuple[str, ...]] = Memo(self._read_readable)
        self._vms: Memo[Tuple[str, ...], Listed[VmRecord]] = Memo(self._read_vms)
        self._changes: Memo[Tuple[str, ...], Changes] = Memo(self._read_changes)
        self._skus: Memo[Tuple[str, str], RegionSkus] = Memo(self._read_skus)

    def scope(self) -> AzureScope:
        """Read the signed-in directory and its subscriptions; those of other directories are named.

        az account list gives only enabled ones, and a directory without subscriptions as an account of its own id.
        """
        tenant = Record(self._cli.read(["az", "account", "show"]), "az account show").text("tenantId")
        accounts = records_of(self._cli.read(["az", "account", "list"]), "az account list")
        found = [sub for sub in map(_subscription, accounts) if sub.id != sub.tenant]
        subscriptions = sorted(found, key=lambda sub: (sub.name, sub.id))
        others: Dict[str, List[Subscription]] = {}
        for sub in subscriptions:
            if sub.tenant != tenant:
                others.setdefault(sub.tenant, []).append(sub)
        return AzureScope(
            label=_directory_label(tenant, accounts),
            subscriptions=tuple(sub for sub in subscriptions if sub.tenant == tenant),
            elsewhere=tuple(OtherDirectory(other, tuple(subs)) for other, subs in sorted(others.items())),
        )

    def clusters(self, subscription: str) -> Listed[AksCluster]:
        """Read the AKS clusters of one subscription, each record apart."""
        answer = self._cli.read(["az", "aks", "list", "--subscription", subscription], CLUSTERS_TIMEOUT)
        return listed(records_of(answer, "az aks list"), lambda record: _cluster(subscription, record))

    def write_kubeconfig(self, cluster: AksCluster) -> str:
        """Write the cluster's credentials to a kubeconfig in the run's temporary folder, and give its path."""
        path = kubeconfig_file(self._temp_root, ("aks", cluster.subscription, cluster.resource_group, cluster.name))
        self._cli.run(
            [
                "az",
                "aks",
                "get-credentials",
                "--subscription",
                cluster.subscription,
                "--resource-group",
                cluster.resource_group,
                "--name",
                cluster.name,
                "--file",
                path,
                "--overwrite-existing",
            ]
        )
        return path

    def invoke(self, cluster: AksCluster, script: str, timeout: float) -> str:
        """Run script inside the cluster through az aks command invoke, and give what it printed.

        az stops waiting for the command after 5 minutes, so its result is then read until the command has ended.
        """
        self._started.invoke(f"{cluster.subscription}/{cluster.resource_group}/{cluster.name}")
        argv = [
            "az",
            "aks",
            "command",
            "invoke",
            "--subscription",
            cluster.subscription,
            "--resource-group",
            cluster.resource_group,
            "--name",
            cluster.name,
            "--command",
            script,
        ]
        deadline = self._clock.monotonic() + timeout
        answer = Record(self._cli.read(argv, timeout), "az aks command invoke")
        if answer.optional_text("provisioningState") not in COMMAND_ENDED:
            answer = self._command_result(cluster, answer.text("id"), deadline)
        state = answer.text("provisioningState")
        if state != "Succeeded":
            reason = answer.optional_text("reason")
            if reason is None:
                raise CommandFailed(f"command invoke ended as {state}")
            raise self._cli.failure(reason)
        logs = answer.optional_text("logs")
        return "" if logs is None else logs

    def _command_result(self, cluster: AksCluster, command: str, deadline: float) -> Record:
        """Read the result of a command invoke, named by its id, until the command has ended; fail at deadline."""
        group, name, run = (urllib.parse.quote(part) for part in (cluster.resource_group, cluster.name, command))
        url = (
            f"/subscriptions/{cluster.subscription}/resourceGroups/{group}/providers/Microsoft.ContainerService"
            f"/managedClusters/{name}/commandResults/{run}?api-version={COMMAND_RESULTS_API}"
        )
        while self._clock.monotonic() < deadline:
            self._clock.sleep(COMMAND_POLL_SECONDS)
            answer = Record(self._rest("get", url), "az aks command invoke's result")
            result = answer.optional_record("properties")
            if result is not None and result.optional_text("provisioningState") in COMMAND_ENDED:
                return result
        raise CommandTimedOut("no answer in time")

    def readable_subscriptions(self, subscriptions: Tuple[str, ...]) -> Tuple[str, ...]:
        """Name the subscriptions Resource Graph can read, of those given and in their order; read once per run."""
        return self._readable.get(subscriptions)

    def virtual_machines(self, subscriptions: Tuple[str, ...]) -> Listed[VmRecord]:
        """Read every VM of the subscriptions, through Resource Graph, each row apart; read once per run."""
        return self._vms.get(subscriptions)

    def changes(self, subscriptions: Tuple[str, ...]) -> Changes:
        """Read what changed in the subscriptions in the last 14 days, through Resource Graph; read once per run."""
        return self._changes.get(subscriptions)

    def managed_disks(self, subscriptions: Sequence[str]) -> Listed[DiskRecord]:
        """Read every managed disk of the subscriptions, through Resource Graph, each row apart."""
        return listed(self._graph(DISK_QUERY, subscriptions), _disk)

    def managed_groups(self, subscriptions: Sequence[str]) -> List[ManagedGroup]:
        """Read the resource groups of the subscriptions that another Azure resource manages."""
        rows = self._graph(MANAGED_GROUPS_QUERY, subscriptions)
        return [ManagedGroup(row.text("subscriptionId"), row.text("name"), row.text("managedBy")) for row in rows]

    def run_shell_script(self, vm: str, script: str) -> str:
        """Run script in the VM, named by its resource id, through Run Command, and give what it printed."""
        self._started.run_command(vm)
        argv = ["az", "vm", "run-command", "invoke", "--ids", vm, "--command-id", "RunShellScript", "--scripts", script]
        answer = Record(self._cli.read(argv, RUN_COMMAND_TIMEOUT), "az vm run-command invoke")
        message = "".join(status.optional_text("message") or "" for status in _records(answer, "value"))
        if STDOUT_MARK not in message:
            raise UnexpectedResponse("unexpected answer: az vm run-command invoke gave no [stdout] part")
        return message.split(STDOUT_MARK, 1)[1].split(STDERR_MARK, 1)[0]

    def metric_batch(self, batch: MetricBatch, window: Window) -> Dict[str, ResourceMetrics]:
        """Read metrics of several resources over the window, and give each one's by its id in lowercase."""
        query = {
            "api-version": METRICS_API,
            "metricnamespace": batch.namespace,
            "metricnames": ",".join(batch.metrics),
            "starttime": utc_text(window.start),
            "endtime": utc_text(window.end),
            "interval": batch.interval,
            "aggregation": ",".join(batch.aggregations),
        }
        if batch.dimension:
            query.update({"filter": f"{batch.dimension} eq '*'", "top": str(SERIES_A_RESOURCE)})
        host = self._metrics_host.get(None)
        path = f"{batch.region}.{host}/subscriptions/{batch.subscription}/metrics:getBatch"
        url = f"https://{path}?{urllib.parse.urlencode(query, quote_via=urllib.parse.quote)}"
        body = json.dumps({"resourceids": list(batch.resources)})
        argv = ["az", "rest", "--method", "post", "--resource", f"https://{host}", "--url", url, "--body", body]
        values = Record(self._cli.read(argv), "Azure Monitor").records("values")
        return {value.text("resourceid").lower(): _resource_metrics(value, batch.dimension) for value in values}

    def compute_skus(self, subscription: str, region: str) -> RegionSkus:
        """Read the VM sizes and disk types the subscription may use in region; read once per run."""
        return self._skus.get((subscription, region))

    def _read_metrics_host(self, _: None) -> str:
        """Give where the signed-in cloud answers Azure Monitor's batch reads."""
        name = Record(self._cli.read(["az", "cloud", "show"]), "az cloud show").text("name")
        if name not in METRICS_HOSTS:
            raise CommandFailed(f"Azure Monitor's address in {name} is not known")
        return METRICS_HOSTS[name]

    def _read_readable(self, subscriptions: Tuple[str, ...]) -> Tuple[str, ...]:
        """Read which of the subscriptions Resource Graph can read."""
        readable = {row.text("subscriptionId") for row in self._graph(SUBSCRIPTIONS_QUERY, subscriptions)}
        return tuple(subscription for subscription in subscriptions if subscription in readable)

    def _read_vms(self, subscriptions: Tuple[str, ...]) -> Listed[VmRecord]:
        """Read every VM of the subscriptions, each row apart."""
        return listed(self._graph(VM_QUERY, subscriptions), _vm)

    def _read_changes(self, subscriptions: Tuple[str, ...]) -> Changes:
        """Read what changed in the subscriptions: a disk with an earlier owner was detached from it."""
        rows = [(row.text("id"), row.text("heldBy")) for row in self._graph(CHANGES_QUERY, subscriptions)]
        return Changes(frozenset(thing for thing, _ in rows), frozenset(thing for thing, holder in rows if holder))

    def _read_skus(self, key: Tuple[str, str]) -> RegionSkus:
        """Read the Compute SKUs of one subscription and region, following every page.

        A SKU that can't be read is left out, as one the region doesn't list.
        """
        subscription, region = key
        url: Optional[str] = (
            f"/subscriptions/{subscription}/providers/Microsoft.Compute/skus?api-version={SKUS_API}&%24filter="
            + urllib.parse.quote(f"location eq '{region}'")
        )
        skus: List[ComputeSku] = []
        while url:
            page = Record(self._rest("get", url, timeout=SKUS_TIMEOUT), "Compute SKUs")
            # Only VM sizes and disk types are read; the region lists other kinds of SKU too.
            items = (item for item in page.records("value") if item.known_text("resourceType") in _SKU_KINDS)
            skus.extend(listed(items, _sku).read)
            url = page.optional_text("nextLink")
        return RegionSkus(
            vm_sizes={sku.name.lower(): sku for sku in skus if sku.resource_type == "virtualMachines"},
            disk_types={sku.name: sku for sku in skus if sku.resource_type == "disks"},
        )

    def _graph(self, query: str, subscriptions: Sequence[str]) -> List[Record]:
        """Run one Resource Graph query over the subscriptions, GRAPH_BATCH at a time, following every page."""
        rows: List[Record] = []
        for start in range(0, len(subscriptions), GRAPH_BATCH):
            batch = list(subscriptions[start : start + GRAPH_BATCH])
            options: Dict[str, object] = {"$top": GRAPH_BATCH, "resultFormat": "objectArray"}
            while True:
                body = {"subscriptions": batch, "query": query, "options": options}
                page = Record(self._rest("post", GRAPH_URL, body), "Resource Graph")
                rows.extend(page.records("data"))
                token = page.optional_text("$skipToken")
                if not token:
                    break
                options = {**options, "$skipToken": token}
        return rows

    def _rest(self, method: str, url: str, body: Optional[object] = None, timeout: float = DEFAULT_TIMEOUT) -> object:
        """Make one Resource Manager call through az rest; a URL that starts with / goes to the signed-in cloud."""
        argv = ["az", "rest", "--method", method, "--url", url]
        if body is not None:
            argv += ["--body", json.dumps(body)]
        return self._cli.read(argv, timeout)


_SKU_KINDS = ("virtualMachines", "disks")


def region_of(location: str) -> str:
    """Give a location as the prices, the Compute SKUs and the nodes' zone labels write it, such as westeurope."""
    return location.replace(" ", "").lower()


def node_subscription(provider_id: str) -> Optional[str]:
    """Give the subscription, in lowercase, that holds the VM of a node; None for a provider id that names none."""
    match = NODE_SUBSCRIPTION.match(provider_id)
    return None if match is None else match.group(1).lower()


def _directory_label(tenant: str, accounts: Sequence[Record]) -> str:
    """Name the signed-in directory by its name and domain, as az account list gives them, else by its id."""
    for account in accounts:
        name = account.optional_text("tenantDisplayName")
        if account.text("tenantId") == tenant and name:
            domain = account.optional_text("tenantDefaultDomain")
            return name if not domain else f"{name} ({domain})"
    return tenant


def _subscription(account: Record) -> Subscription:
    """Read one subscription of az account list."""
    return Subscription(account.text("id"), account.text("name"), account.text("tenantId"))


def _optional_tuple(values: Optional[List[str]]) -> Optional[Tuple[str, ...]]:
    """Give an optional list of texts as a tuple, keeping None."""
    return None if values is None else tuple(values)


def _cluster(subscription: str, record: Record) -> AksCluster:
    """Read one record of az aks list."""
    access = record.optional_record("apiServerAccessProfile")
    state = record.optional_record("powerState")
    return AksCluster(
        subscription=subscription,
        name=record.text("name"),
        resource_group=record.text("resourceGroup"),
        location=region_of(record.text("location")),
        power=None if state is None else state.optional_text("code"),
        access=None if access is None else _access(access),
        entra_id=record.optional_record("aadProfile") is not None,
    )


def _access(record: Record) -> AccessProfile:
    """Read a cluster's apiServerAccessProfile."""
    return AccessProfile(
        private_cluster=record.optional_flag("enablePrivateCluster"),
        authorized_ip_ranges=_optional_tuple(record.optional_texts("authorizedIpRanges")),
        run_command_disabled=record.optional_flag("disableRunCommand"),
    )


def _vm(row: Record) -> VmRecord:
    """Read one VM row of Resource Graph."""
    return VmRecord(
        id=row.text("id"),
        name=row.text("name"),
        resource_group=row.text("resourceGroup"),
        subscription=row.text("subscriptionId"),
        location=region_of(row.text("location")),
        zones=_optional_tuple(row.optional_texts("zones")),
        in_set=row.text("availabilitySet") != "",
        size=row.text("size"),
        os_type=row.text("osType"),
        power=row.text("power"),
        data_disks=tuple(_data_disk(disk) for disk in _records(row, "dataDisks")),
    )


def _data_disk(record: Record) -> DataDiskRef:
    """Read one of a VM's data disks."""
    managed = record.optional_record("managedDisk")
    return DataDiskRef(
        lun=record.integer("lun"),
        managed_disk=None if managed is None else managed.optional_text("id") or "",
        size_gb=record.optional_integer("diskSizeGB"),
    )


def _disk(row: Record) -> DiskRecord:
    """Read one managed-disk row of Resource Graph."""
    return DiskRecord(
        id=row.text("id"),
        subscription=row.text("subscriptionId"),
        location=region_of(row.text("location")),
        sku=row.text("sku"),
        tier=row.text("tier"),
        size_gb=row.optional_integer("sizeGb"),
        iops=row.optional_integer("iops"),
        mbps=row.optional_integer("mbps"),
        ade=_flag(row, "ade"),
        max_shares=row.optional_integer("maxShares"),
    )


def _flag(row: Record, key: str) -> bool:
    """Read a true or false that a query gives as a text; it isn't true where the resource doesn't say."""
    return row.text(key).lower() == "true"


def _resource_metrics(record: Record, dimension: str) -> ResourceMetrics:
    """Read one resource of Azure Monitor's batch answer: its metrics' series, and the first metric's failure."""
    series: List[MetricSeries] = []
    error = ""
    for metric in record.records("value"):
        code = metric.optional_text("errorCode")
        if code is not None and code != "Success":
            error = error or code
        name = metric.record("name").text("value")
        for found in _records(metric, "timeseries"):
            points = tuple(_metric_point(point) for point in _records(found, "data"))
            series.append(MetricSeries(name, _dimension_value(found, dimension), points))
    return ResourceMetrics(tuple(series), error)


def _dimension_value(series: Record, dimension: str) -> str:
    """Give a series' value of the dimension, whose name Azure Monitor writes in either case; "" where it has none."""
    for metadata in _records(series, "metadatavalues"):
        if metadata.record("name").text("value").lower() == dimension.lower():
            return metadata.text("value")
    return ""


def _metric_point(record: Record) -> MetricPoint:
    """Read one point of an Azure Monitor metric."""
    return MetricPoint(
        stamp=record.text("timeStamp"),
        maximum=record.optional_number("maximum"),
        minimum=record.optional_number("minimum"),
        average=record.optional_number("average"),
        count=record.optional_number("count"),
    )


def _records(record: Record, key: str) -> List[Record]:
    """Read a list of objects that Azure may leave out, as none."""
    found = record.optional_records(key)
    return [] if found is None else found


def _texts(record: Record, key: str) -> Set[str]:
    """Read a list of texts that Azure may leave out, as none."""
    found = record.optional_texts(key)
    return set() if found is None else set(found)


def _capabilities(record: Record) -> Dict[str, str]:
    """Read a record's capabilities; one without its name or its value isn't listed."""
    found: Dict[str, str] = {}
    for capability in _records(record, "capabilities"):
        name, value = capability.optional_text("name"), capability.optional_text("value")
        if name is not None and value is not None:
            found[name] = value
    return found


def _ultra_ssd_zones(info: Record) -> Set[str]:
    """Give the zones of one location that offer Ultra Disk with a SKU; zoneDetails lists only zones with extras."""
    zones: Set[str] = set()
    for detail in _records(info, "zoneDetails"):
        if _capabilities(detail).get("UltraSSDAvailable") == "True":
            zones |= _texts(detail, "Name")
    return zones


def _sku(item: Record) -> ComputeSku:
    """Read one Compute SKU: its capabilities, and the zones and region it is offered in to the subscription.

    A SKU that lists no location is offered nowhere. A restriction of zones that names none of them restricts them all,
    and any other restriction, the whole region.
    """
    locations = _records(item, "locationInfo")
    zones: Set[str] = set()
    ultra_zones: Set[str] = set()
    for info in locations:
        zones |= _texts(info, "zones")
        ultra_zones |= _ultra_ssd_zones(info)
    offered = bool(locations)
    for restriction in _records(item, "restrictions"):
        if restriction.optional_text("type") == "Zone":
            named = restriction.optional_record("restrictionInfo")
            restricted = set() if named is None else _texts(named, "zones")
            zones = zones - restricted if restricted else set()
        else:
            zones, offered = set(), False
    return ComputeSku(
        resource_type=item.text("resourceType"),
        name=item.text("name"),
        family=item.optional_text("family"),
        capabilities=_capabilities(item),
        zones=frozenset(zones),
        offered=offered,
        ultra_ssd_zones=frozenset(ultra_zones),
    )
