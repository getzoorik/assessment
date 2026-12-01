"""Azure through az: the account and its bill, AKS, Resource Graph, Azure Monitor, Run Command and the Compute SKUs.

AzureCli is the only class that builds az commands. Each answer is parsed into the dataclasses below, with a field
Optional only where Azure documents that it may leave it out or send null.
"""

import json
import re
import urllib.parse
from dataclasses import dataclass
from datetime import timedelta
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

from zoorik.cloud.cli import (
    DEFAULT_TIMEOUT,
    CloudCli,
    Host,
    Reason,
    Tool,
    Window,
    kubeconfig_file,
    parts,
    summary,
    utc_text,
)
from zoorik.cloud.fields import Listed, Record, decimal, listed, records_of
from zoorik.cloud.gpus import Gpus
from zoorik.cloud.started import StartedCommands
from zoorik.errors import (
    AccessDenied,
    CommandFailed,
    CommandTimedOut,
    NotSignedIn,
    Throttled,
    UnexpectedResponse,
)
from zoorik.format import GIB, SECONDS_PER_MINUTE, count
from zoorik.system.memo import Memo

# A subscription that never turned any plan of Defender for Cloud on.
NOT_REGISTERED = Reason(r"subscription not registered", CommandFailed, "not registered")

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
    NOT_REGISTERED,
    Reason(
        r"failed to connect to msi|msi token audience",
        NotSignedIn,
        "Cloud Shell sign-in issue; run az login, then run this again",
    ),
    Reason(r"aadsts", NotSignedIn, "Entra ID sign-in failed; run az login, then run this again"),
    Reason(r"please run 'az login'", NotSignedIn, "not signed in to Azure; run az login"),
    Reason(r"az login", NotSignedIn, "Azure sign-in has expired; run az login"),
    Reason(r"costdisabled", AccessDenied, "view charges is off"),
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
COMMAND_START_TIMEOUT = 180.0
# How often the result of a command invoke is read while the command runs.
COMMAND_POLL_SECONDS = 10.0
# How long the pod of a command invoke may wait for room: an autoscaler adds a machine in 2 to 4 minutes.
ROOM_MINUTES = 5
# What az says of a command it doesn't wait for, and what Azure says of one whose pod no machine has room for yet.
COMMAND_ID = re.compile(r"command id: (\w+)")
UNSCHEDULABLE = re.compile(r"Unschedulable(?: - )?(?P<why>.*?)(?:\. |$)", re.DOTALL)
NO_ROOM = "no machine had room for the pod that reads it (200m of CPU and 500 MiB) in {} minutes: {}"
# The states that a command and a change of a resource end in.
ENDED = ("Succeeded", "Failed", "Canceled")
COMMAND_RESULTS_API = "2025-07-01"
GRAPH_URL = "/providers/Microsoft.ResourceGraph/resources?api-version=2022-10-01"
# Resource Graph takes at most 1,000 subscriptions in one query, and gives at most 1,000 rows a page.
GRAPH_BATCH = 1000
SKUS_API = "2021-07-01"
RESERVATIONS_API = "2024-07-01"
METRICS_API = "2023-10-01"
PLANS_API = "2024-01-01"
# A plan of Defender for Cloud that is on, and the time its trial has left when there is none.
PLAN_ON = "Standard"
NO_TRIAL = "PT0S"
# The SKU of a cluster of AKS Automatic.
AUTOMATIC = "Automatic"
# The last Kubernetes version on which a cluster with Defender for Containers takes no ARM machines, and what says so.
LAST_WITHOUT_ARM = (1, 29, 0)
NO_ARM = "ARM machines need Kubernetes 1.30 with Defender"
# Where each Azure cloud, by its name in az, answers Azure Monitor's batch reads, a region's name before it.
METRICS_HOSTS = {
    "AzureCloud": "metrics.monitor.azure.com",
    "AzureUSGovernment": "metrics.monitor.azure.us",
    "AzureChinaCloud": "metrics.monitor.azure.cn",
}
# The most series of one metric that Azure Monitor gives of one resource; a VM has at most 64 data disks.
SERIES_A_RESOURCE = 500
COST_API = "2023-11-01"
# What a bill's figures are added up into, and what they are added up by.
COST_FIGURES = ("CostUSD", "UsageQuantity")
COST_GROUPS = ("PricingModel", "ResourceGuid")
# The lines of a bill that are read: what machines and disks use.
COST_LINES = {"MeterCategory": ("Virtual Machines", "Storage"), "ChargeType": ("Usage",)}
# Run Command's answer marks where the script's output starts and where its errors start.
STDOUT_MARK = "[stdout]"
STDERR_MARK = "[stderr]"
# The provider id of a cluster's node opens with its VM's subscription.
NODE_SUBSCRIPTION = re.compile(r"azure:///subscriptions/([^/]+)/", re.IGNORECASE)
# Azure's burstable sizes are the B-series, whose families all start so.
BURSTABLE_FAMILY = "standardb"
# Azure's GPU sizes are the N-series, whose names all start so; some of them list no GPUs.
GPU_SERIES = "standard_n"
# The sizes whose GPUs Microsoft's pages say are whole, by name, and the GPU: who makes it, its name and its GiB. The
# list of sizes gives a size with a part of a GPU one GPU too, and names none.
WHOLE_GPUS = tuple(
    (re.compile(name, re.IGNORECASE), gpu)
    for name, gpu in (
        (r"standard_nc\d+as_t4_v3", ("NVIDIA", "T4", 16)),
        (r"standard_nv(36adm?|72ad)s_a10_v5", ("NVIDIA", "A10", 24)),
        (r"standard_nc\d+ads_a100_v4", ("NVIDIA", "A100", 80)),
        (r"standard_nc\d+adi?s_h100_v5", ("NVIDIA", "H100 NVL", 94)),
        (r"standard_nc(144|288)l?ds_xl_rtxpro6000bse_v6", ("NVIDIA", "RTX PRO 6000", 96)),
        (r"standard_nd96asr_v4", ("NVIDIA", "A100 SXM", 40)),
        (r"standard_nd96amsr_a100_v4", ("NVIDIA", "A100 SXM", 80)),
        (r"standard_nd96isr_h100_v5", ("NVIDIA", "H100 SXM", 80)),
        (r"standard_nd96isr_h200_v5", ("NVIDIA", "H200 SXM", 141)),
        (r"standard_nd96isr_mi300x_v5", ("AMD", "MI300X", 192)),
    )
)
# Azure's confidential sizes are the DC-series and the EC-series, whose names all start so.
CONFIDENTIAL_SERIES = ("standard_dc", "standard_ec")
# The year of the day Azure retires a size it doesn't retire.
NEVER = "9999"
# A whole number of more digits may be past 64 bits, and no size lists one.
MOST_DIGITS = 18

SUBSCRIPTIONS_QUERY = "resourcecontainers | where type =~ 'microsoft.resources/subscriptions' | project subscriptionId"
# A true or false is read as a text: Resource Graph gives one it made itself as 1 or 0.
VM_ROWS = """project id, name, resourceGroup, subscriptionId, location, zones,
    size = tostring(properties.hardwareProfile.vmSize),
    osType = tostring(properties.storageProfile.osDisk.osType),
    power = tostring(properties.extended.instanceView.powerState.code),
    availabilitySet = tostring(properties.availabilitySet.id),
    dataDisks = properties.storageProfile.dataDisks,
    osDisk = properties.storageProfile.osDisk, tags, created = tostring(properties.timeCreated),
    scaleSet = tostring(properties.virtualMachineScaleSet.id), priority = tostring(properties.priority),
    licence = tostring(properties.licenseType),
    host = strcat(tostring(properties.host.id), tostring(properties.hostGroup.id)),
    reservation = tostring(properties.capacityReservation.capacityReservationGroup.id),
    proximity = tostring(properties.proximityPlacementGroup.id),
    security = tostring(properties.securityProfile.securityType),
    hostEncryption = tostring(properties.securityProfile.encryptionAtHost),
    generation = tostring(properties.extended.instanceView.hyperVGeneration),
    controller = tostring(properties.storageProfile.diskControllerType),
    ultra = tostring(properties.additionalCapabilities.ultraSSDEnabled),
    hibernation = tostring(properties.additionalCapabilities.hibernationEnabled),
    interfaces = coalesce(array_length(properties.networkProfile.networkInterfaces),
        array_length(properties.networkProfileConfiguration.networkInterfaceConfigurations))
| order by id asc"""
VM_QUERY = f"""resources
| where type =~ 'microsoft.compute/virtualmachines'
| {VM_ROWS}"""
# The VMs of Uniform scale sets aren't among the others: they are parts of their sets.
SET_VM_QUERY = f"""computeresources
| where type =~ 'microsoft.compute/virtualmachinescalesets/virtualmachines'
| {VM_ROWS}"""
SCALE_SET_QUERY = """resources
| where type =~ 'microsoft.compute/virtualmachinescalesets'
| project id, size = tostring(sku.name), tags,
    priority = tostring(properties.virtualMachineProfile.priority),
    licence = tostring(properties.virtualMachineProfile.licenseType),
    host = tostring(properties.hostGroup.id),
    reservation = tostring(properties.virtualMachineProfile.capacityReservation.capacityReservationGroup.id),
    proximity = tostring(properties.proximityPlacementGroup.id)
| order by id asc"""
AUTOSCALE_QUERY = """resources
| where type =~ 'microsoft.insights/autoscalesettings'
| project target = tolower(tostring(properties.targetResourceUri)), enabled = tostring(properties.enabled)
| order by target asc"""
DISK_QUERY = """resources
| where type =~ 'microsoft.compute/disks'
| project id, subscriptionId, location, sku = tostring(sku.name), tier = tostring(properties.tier),
    sizeGb = toint(properties.diskSizeGB),
    iops = tolong(properties.diskIOPSReadWrite), mbps = tolong(properties.diskMBpsReadWrite),
    ade = tostring(properties.encryptionSettingsCollection.enabled), maxShares = toint(properties.maxShares),
    resourceGroup, tags, state = tostring(properties.diskState), holder = tostring(managedBy),
    osType = tostring(properties.osType), created = tostring(properties.timeCreated),
    bursting = tostring(properties.burstingEnabled), sector = toint(properties.creationData.logicalSectorSize),
    image = tostring(properties.creationData.galleryImageReference.id),
    encryption = tostring(properties.encryption.type)
| order by id asc"""
# Resource Graph keeps each change of a resource's properties for 14 days.
CHANGES_QUERY = """resourcechanges
| extend changed = properties.changes, target = tolower(tostring(properties.targetResourceType))
| where (target == 'microsoft.compute/disks' and isnotnull(changed['managedBy']))
    or (target == 'microsoft.compute/virtualmachines' and isnotnull(changed['properties.hardwareProfile.vmSize']))
    or (target == 'microsoft.compute/virtualmachinescalesets' and isnotnull(changed['sku.name']))
| project id = tolower(tostring(properties.targetResourceId)), heldBy = tostring(changed['managedBy'].previousValue)
| distinct id, heldBy
| order by id asc, heldBy asc"""
MANAGED_GROUPS_QUERY = """resourcecontainers
| where type =~ 'microsoft.resources/subscriptions/resourcegroups' and isnotempty(managedBy)
| project subscriptionId, name, managedBy
| order by subscriptionId asc, name asc"""
# What a VM's record says of an OS disk on the machine's local storage, and of one that is deleted with its VM.
LOCAL_DISK = "Local"
DELETED = "Delete"
# The places for an OS disk on a size's local storage, as its SKU names them.
CACHE = "CacheDisk"
TEMPORARY = "ResourceDisk"
# The largest OS disk Azure makes there.
LARGEST_LOCAL_GB = 2040
RESOURCE_GROUP_TYPE = "microsoft.resources/subscriptions/resourcegroups"
# A cluster's powerState.code when it is stopped.
STOPPED = "Stopped"
# The power state of a VM that runs.
RUNNING = "PowerState/running"
# The ids of the Dev/Test offers, such as MSDNDevTest_2014-09-01 and CSPDEVTEST_2018-05-01, hold this in some case.
TEST_OFFER = "devtest"
# The subscriptions of an offer whose id holds one of these pay for a Windows machine what a Linux one costs.
NO_WINDOWS_PRICE = re.compile(r"devtest|msdn|mpn|bizspark", re.IGNORECASE)
# The Windows licences of the customer's own, with which a Windows machine costs what a Linux one does.
WINDOWS_LICENCES = ("Windows_Server", "Windows_Client")
# Why a subscription and a disk have nothing counted.
NO_GRAPH = "Resource Graph cannot read it (no Reader access?)"
NO_SIZE = "disk size not reported"
# A pool with one of these settings keeps machines it doesn't run, stopped, instead of deleting them.
STOP_SETTINGS = ("scaleDownMode", "scaleSetEvictionPolicy")
STOPS = "Deallocate"
# The priority of a pool, or of a VM, on spot.
SPOT = "Spot"
# The type of a pool that is a scale set, and the mode of node auto-provisioning where it makes the machines.
SCALE_SETS = "VirtualMachineScaleSets"
PROVISIONED = "Auto"
CONTAINERS_QUERY = f"""resourcecontainers
| where type in~ ('microsoft.resources/subscriptions', '{RESOURCE_GROUP_TYPE}')
| project id, type, subscriptionId, name, tags, offer = tostring(properties.subscriptionPolicies.quotaId)
| order by id asc"""
# AKS tags each VM of its pools with the pool's name, and node auto-provisioning with its NodePool's too.
POOL_VMS_QUERY = """computeresources
| where type =~ 'microsoft.compute/virtualmachinescalesets/virtualmachines'
| union (resources | where type =~ 'microsoft.compute/virtualmachines')
| where resourceGroup =~ {group} and isnotempty(tags['aks-managed-poolName'])
| project id, size = tostring(properties.hardwareProfile.vmSize),
    power = tostring(properties.extended.instanceView.powerState.code),
    state = tostring(properties.provisioningState), created = tostring(properties.timeCreated),
    priority = tostring(properties.priority),
    pool = tostring(tags['aks-managed-poolName']), nodePool = tostring(tags['karpenter.sh_nodepool'])
| order by id asc"""
# The id of a Uniform scale set's VM holds its set's, with this; a Flexible set's VM is a VM of its own.
UNIFORM_SET = "/virtualmachinescalesets/"
# The type of an AKS cluster, whose resource groups hold its VMs, in lowercase: Azure compares types without case.
MANAGED_CLUSTER = "microsoft.containerservice/managedclusters"
PROVIDER_TYPE = re.compile(r"/providers/([^/]+/[^/]+)", re.IGNORECASE)
# The type of a resource group whose managedBy names none. It is no AKS cluster's: those name their type.
UNKNOWN = "unknown"
# What may be charged for though nothing uses it, what says whether anything uses it, and the offer (quota id) of its
# subscription. A true or false stays as it is: tobool() gives 1 or 0. Arrays Azure leaves out when empty count as 0.
RESOURCES_QUERY = """resources
| where type in~ ('microsoft.network/publicipaddresses', 'microsoft.network/loadbalancers',
    'microsoft.network/natgateways', 'microsoft.network/virtualnetworkgateways', 'microsoft.network/connections',
    'microsoft.network/applicationgateways', 'microsoft.network/virtualnetworks', 'microsoft.network/azurefirewalls',
    'microsoft.network/firewallpolicies', 'microsoft.web/serverfarms', 'microsoft.web/sites/slots',
    'microsoft.web/hostingenvironments', 'microsoft.compute/capacityreservationgroups',
    'microsoft.compute/capacityreservationgroups/capacityreservations',
    'microsoft.compute/virtualmachinescalesets', 'microsoft.containerservice/managedclusters')
| join kind=leftouter (resourcecontainers
    | where type =~ 'microsoft.resources/subscriptions'
    | project subscriptionId, offer = tostring(properties.subscriptionPolicies.quotaId)) on subscriptionId
| project id, name, type = tolower(type), subscriptionId, resourceGroup, location, offer,
    sku = iff(isnull(sku), properties.sku, sku),
    allocation = properties.publicIPAllocationMethod, version = properties.publicIPAddressVersion,
    ipConfiguration = properties.ipConfiguration, natGateway = properties.natGateway,
    linkedPublicIPAddress = properties.linkedPublicIPAddress,
    servicePublicIPAddress = properties.servicePublicIPAddress, publicIPPrefix = properties.publicIPPrefix,
    rules = coalesce(array_length(properties.loadBalancingRules), 0)
        + coalesce(array_length(properties.outboundRules), 0),
    pools = properties.backendAddressPools, natRules = properties.inboundNatRules,
    subnets = coalesce(array_length(properties.subnets), 0),
    sourceVirtualNetwork = properties.sourceVirtualNetwork, serviceGateway = properties.serviceGateway,
    gatewayType = properties.gatewayType, clients = properties.vpnClientConfiguration,
    gateway1 = properties.virtualNetworkGateway1, gateway2 = properties.virtualNetworkGateway2,
    state = properties.operationalState, scaling = properties.autoscaleConfiguration,
    redirects = coalesce(array_length(properties.redirectConfigurations), 0),
    networks = properties.gatewayIPConfigurations, ddosProtection = properties.enableDdosProtection,
    addresses = coalesce(array_length(properties.ipConfigurations), 0), virtualHub = properties.virtualHub,
    collections = coalesce(array_length(properties.applicationRuleCollections), 0)
        + coalesce(array_length(properties.networkRuleCollections), 0)
        + coalesce(array_length(properties.natRuleCollections), 0),
    firewallPolicy = properties.firewallPolicy, settings = properties.additionalProperties,
    groups = coalesce(array_length(properties.ruleCollectionGroups), 0), basePolicy = properties.basePolicy,
    dns = properties.dnsSettings,
    sites = properties.numberOfSites, linux = properties.reserved, spot = properties.isSpot,
    environment = properties.hostingEnvironmentProfile, plan = properties.serverFarmId,
    hosts = properties.dedicatedHostCount,
    sharing = properties.sharingProfile, reservation = properties.reservationType,
    schedule = properties.scheduleProfile,
    cards = properties.virtualMachineProfile.networkProfile.networkInterfaceConfigurations,
    reservationGroup = properties.virtualMachineProfile.capacityReservation.capacityReservationGroup,
    restriction = properties.nodeResourceGroupProfile.restrictionLevel
| order by id asc"""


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
class AksSku:
    """What a cluster is sold as: its name, Base or Automatic, and its pricing tier, such as Free; "" when not given."""

    name: str
    tier: str


@dataclass(frozen=True)
class AksCluster:
    """One AKS cluster's record: what says how it is read, and what it pays. Its pools come from its machines."""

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
    tags: Mapping[str, str]
    sku: AksSku
    # Such as KubernetesOfficial or AKSLongTermSupport; "" when not given.
    support_plan: str
    # How many machines its pools have, without those of node auto-provisioning, which its record doesn't count.
    machines: int
    # Its provisioningState and each of its pools', such as Succeeded; "" for one that isn't given.
    states: Tuple[str, ...]
    # The resource group its machines are in; "" when not given.
    node_group: str
    # Its pools that keep stopped machines, which they may start again: those they don't need (scaleDownMode), or those
    # on spot that Azure took back (scaleSetEvictionPolicy).
    stopping_pools: FrozenSet[str]
    # Its pools on spot. Azure gives a scale set's priority, but not its instances'.
    spot_pools: FrozenSet[str]
    # Its Windows machines', such as Windows_Server for one of the customer's own; "" when not given.
    licence: str
    # Defender for Containers watches it, with a sensor on its machines.
    defender: bool
    # The Kubernetes version it runs, such as 1.30.4; "" when not given.
    version: str
    # Its pools on reserved capacity, and on dedicated hosts.
    reserved_pools: FrozenSet[str]
    host_pools: FrozenSet[str]
    # Azure stops a cluster only when all its pools are scale sets and node auto-provisioning makes it no machines.
    stoppable: bool

    @property
    def no_arm(self) -> str:
        """Say why it takes no ARM machines, with Defender on an old Kubernetes or one not given; "" when it does."""
        number = tuple(map(int, re.findall(r"\d+", self.version)))
        return NO_ARM if self.defender and number <= LAST_WITHOUT_ARM else ""

    @property
    def automatic(self) -> bool:
        """Tell whether it is sold as AKS Automatic, which charges for each vCPU of its machines too."""
        return self.sku.name == AUTOMATIC


@dataclass(frozen=True)
class DataDiskRef:
    """A data disk as a VM's record lists it."""

    lun: int
    # managedDisk.id, empty when the record leaves it out; None for an unmanaged (VHD) disk.
    managed_disk: Optional[str]
    # diskSizeGB as the VM record has it, which only an unmanaged disk needs.
    size_gb: Optional[int]
    # The host caches its reads, or its reads and writes.
    cached: bool
    # It was made with the VM, or for it, and not attached to it later.
    own: bool
    # Its Write Accelerator is on.
    accelerated: bool


@dataclass(frozen=True)
class Terms:
    """How a VM, or a scale set's VMs, are bought and placed; a text is "" where Azure doesn't give it."""

    # Spot, Low or Regular.
    priority: str
    # Such as Windows_Server, for a Windows licence of the customer's own.
    licence: str
    # The dedicated host or group of hosts, the capacity reservation and the placement group, by their ids.
    host: str
    reservation: str
    proximity: str


@dataclass(frozen=True)
class OsDisk:
    """A machine's own disk: its kind and size, and whether it is the machine's local storage and goes with it."""

    # Empty for one on the machine's local storage that names no kind.
    sku: str
    size_gb: int
    local: bool
    goes: bool


@dataclass(frozen=True)
class VmFacts:
    """What says how a VM is bought and what it may become; a text is "" where Azure doesn't give it."""

    tags: Mapping[str, str]
    # When it was created, in UTC.
    created: str
    # The Flexible scale set it is in, by its id; a Uniform set's VM has it in its own id.
    scale_set: str
    terms: Terms
    # TrustedLaunch or ConfidentialVM.
    security: str
    host_encryption: bool
    # V1 or V2.
    generation: str
    # SCSI or NVMe.
    controller: str
    # It takes Ultra Disk.
    ultra: bool
    hibernation: bool
    # None when not given.
    interfaces: Optional[int]
    # Its OS disk's id, "" for one that isn't managed, and how it is cached and kept.
    os_disk: str
    os_cached: bool
    os_accelerated: bool
    # The OS disk is kept on the host, and nowhere else.
    os_on_host: bool
    # None for one whose size, or whose kind where it has one, isn't given.
    own_disk: Optional[OsDisk]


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
    facts: VmFacts


@dataclass(frozen=True)
class ScaleSet:
    """A scale set: what says how its VMs are bought and may change."""

    # In lowercase.
    id: str
    # The size of its VMs; Mix for a set that mixes sizes.
    size: str
    tags: Mapping[str, str]
    # Its VMs' terms, which the VMs of a Uniform set don't give themselves.
    terms: Terms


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
    resource_group: str
    tags: Mapping[str, str]
    # Such as Attached, Unattached, or Reserved on a VM that is deallocated.
    state: str
    # The VM that holds it, by its id; "" when none does.
    holder: str
    # Windows or Linux for a disk that holds an operating system; "" for another.
    os_type: str
    # When it was created, in UTC.
    created: str
    bursting: bool
    # Its sector size in bytes, which only Premium SSD v2 and Ultra Disk give.
    sector: Optional[int]
    # The gallery image it was made from; "" for none.
    image: str
    # Such as EncryptionAtRestWithPlatformKey.
    encryption: str


@dataclass(frozen=True)
class ManagedGroup:
    """A resource group that another Azure resource manages, such as an AKS cluster's node group."""

    subscription: str
    name: str
    managed_by: str


@dataclass(frozen=True)
class Container:
    """A subscription, or one of its resource groups: what is said of everything inside it."""

    subscription: str
    # Whether it is a resource group.
    group: bool
    name: str
    tags: Mapping[str, str]
    # A subscription's offer, such as MSDNDevTest_2014-09-01; "" for a resource group.
    offer: str

    @property
    def test_offer(self) -> bool:
        """Tell whether it is a subscription on an offer for development and testing."""
        return TEST_OFFER in self.offer.lower()

    @property
    def windows_price(self) -> bool:
        """Tell whether it is a subscription that is sure to pay more for a Windows machine than for a Linux one."""
        return self.offer != "" and not NO_WINDOWS_PRICE.search(self.offer)


# A subscription's id and a resource group's name in it, "" for the subscription itself, in lowercase.
Holder = Tuple[str, str]


@dataclass(frozen=True)
class Changes:
    """What changed in the last 14 days, by the resources' ids in lowercase."""

    # Disks attached or detached, and VMs and scale sets that took another size.
    changed: FrozenSet[str]
    # The disks among them that a VM let go.
    detached: FrozenSet[str]


@dataclass(frozen=True)
class PoolVm:
    """A VM of an AKS cluster's pools: an instance of a scale set, or a VM of its own."""

    id: str
    size: str
    # Such as PowerState/running; "" when Azure doesn't report it.
    power: str
    # Its provisioningState, such as Succeeded or Deleting.
    state: str
    # When it was created, in UTC.
    created: str
    # Spot for a VM of its own on spot; "" for a scale set's instance, whose pool says whether it is on spot.
    priority: str
    # Its pool, or the NodePool of node auto-provisioning it was made for.
    pool: str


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
class ReservedMachines:
    """A reservation of machines: how many it is charged for, and how many VMs are in it, the stopped ones too."""

    # The capacity asked for may be more: a raise that failed is asked for still.
    charged: int
    vms: int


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
    """What Azure Monitor gave of one resource, and the code of the failure, or the reason, where it gave no metric."""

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
        return decimal(self.capabilities.get("MemoryGB", ""))

    @property
    def architecture(self) -> Optional[str]:
        """Give the size's CPU architecture, x64 or Arm64."""
        return self.capabilities.get("CpuArchitectureType")

    @property
    def premium_io(self) -> Optional[bool]:
        """Tell whether the size takes Premium SSD disks."""
        return self._flag("PremiumIO")

    @property
    def encryption_at_host(self) -> bool:
        """Tell whether a machine of the size may encrypt its disks on its host."""
        return self._flag("EncryptionAtHostSupported") is True

    @property
    def max_data_disks(self) -> Optional[int]:
        """Give how many data disks the size takes."""
        return self._integer("MaxDataDiskCount")

    @property
    def max_interfaces(self) -> Optional[int]:
        """Give how many network interfaces the size takes."""
        return self._integer("MaxNetworkInterfaces")

    @property
    def uncached_iops(self) -> Optional[int]:
        """Give the size's uncached disk IOPS limit."""
        return self._integer("UncachedDiskIOPS")

    @property
    def uncached_mbps(self) -> Optional[int]:
        """Give the size's uncached disk throughput limit, in MB/s of 10^6 bytes."""
        return self._megabytes("UncachedDiskBytesPerSecond")

    @property
    def cached_iops(self) -> Optional[int]:
        """Give the size's IOPS limit of what its host's cache and its temporary disk answer together."""
        return self._integer("CombinedTempDiskAndCachedIOPS")

    @property
    def cached_mbps(self) -> Optional[int]:
        """Give the lower of that cache's and disk's limits of reads and of writes, in MB/s of 10^6 bytes."""
        reads = self._megabytes("CombinedTempDiskAndCachedReadBytesPerSecond")
        writes = self._megabytes("CombinedTempDiskAndCachedWriteBytesPerSecond")
        return None if reads is None or writes is None else min(reads, writes)

    @property
    def temp_disk_mb(self) -> int:
        """Give the size of the size's temporary disk; 0 for none."""
        return self._integer("MaxResourceVolumeMB") or 0

    @property
    def acus(self) -> Optional[int]:
        """Give how fast a vCPU of the size is, in Azure compute units; None for a size that lists none."""
        return self._integer("ACUs")

    @property
    def threads_per_core(self) -> Optional[int]:
        """Give how many of the size's vCPUs a processor core runs."""
        return self._integer("vCPUsPerCore")

    @property
    def controllers(self) -> FrozenSet[str]:
        """Give the disk controllers the size takes, SCSI and NVMe; one that lists none takes SCSI."""
        return frozenset(self.capabilities.get("DiskControllerTypes", "SCSI").split(","))

    @property
    def generations(self) -> FrozenSet[str]:
        """Give the VM generations the size takes, V1 and V2."""
        return frozenset(self.capabilities.get("HyperVGenerations", "").split(","))

    @property
    def trusted_launch(self) -> bool:
        """Tell whether the size takes trusted launch, which is of generation 2 alone."""
        return "V2" in self.generations and self._flag("TrustedLaunchDisabled") is not True

    @property
    def accelerated_network(self) -> bool:
        """Tell whether the size takes accelerated networking."""
        return self._flag("AcceleratedNetworkingEnabled") is True

    @property
    def retires(self) -> bool:
        """Tell whether Azure has set the day it retires the size; it sets the year 9999 for one it doesn't retire."""
        return not self.capabilities.get("RetirementDateUtc", NEVER).endswith(NEVER)

    @property
    def local_nvme(self) -> bool:
        """Tell whether the size has NVMe disks of its own, which lose their data when the VM moves."""
        return (self._integer("NvmeDiskSizeInMiB") or 0) > 0

    @property
    def local_os_disk_gb(self) -> int:
        """Give the largest OS disk a machine of the size takes on its local storage, in GB; 0 when it takes none there.

        It is in the cache of a size that has one for it, else on the temporary disk. NVMe isn't counted.
        """
        places = self.capabilities.get("SupportedEphemeralOSDiskPlacements", "").split(",")
        if not self._flag("EphemeralOSDiskSupported"):
            return 0
        if CACHE in places:
            return min(LARGEST_LOCAL_GB, (self._integer("CachedDiskBytes") or 0) // GIB)
        if TEMPORARY in places:
            return min(LARGEST_LOCAL_GB, self.temp_disk_mb // 1024)
        return 0

    @property
    def gpu(self) -> bool:
        """Tell whether the size has GPUs (the N-series)."""
        return self.name.lower().startswith(GPU_SERIES)

    @property
    def gpus(self) -> Optional[Gpus]:
        """Give the size's GPUs where it has whole ones; None for a part of one, and where it isn't known."""
        number = self._integer("GPUs")
        if not number:
            return None
        kinds = (gpu for name, gpu in WHOLE_GPUS if name.fullmatch(self.name))
        return next((Gpus(maker, gpu, gib * 1024, number) for maker, gpu, gib in kinds), None)

    @property
    def burstable(self) -> bool:
        """Tell whether the size is burstable (the B-series)."""
        return self.family is not None and self.family.lower().startswith(BURSTABLE_FAMILY)

    @property
    def confidential(self) -> bool:
        """Tell whether the size makes confidential machines (the DC-series and EC-series)."""
        return self.name.lower().startswith(CONFIDENTIAL_SERIES)

    @property
    def constrained(self) -> bool:
        """Tell whether a machine of the size runs fewer vCPUs than the size lists."""
        return self._integer("vCPUs") != self.vcpus

    @property
    def spot(self) -> bool:
        """Tell whether a machine of the size may be a Spot one, as it may when the SKU doesn't say."""
        return self._flag("LowPriorityCapable") is not False

    @property
    def ultra_ssd(self) -> bool:
        """Tell whether the size takes Ultra Disk in the region outside its zones (UltraSSDAvailable of the size)."""
        return self._flag("UltraSSDAvailable") is True

    def _integer(self, name: str) -> Optional[int]:
        """Read a whole-number capability; None when the SKU lists no such number."""
        text = self.capabilities.get(name, "")
        return int(text) if text.isdecimal() and len(text) <= MOST_DIGITS else None

    def _megabytes(self, name: str) -> Optional[int]:
        """Read a capability in bytes per second as MB/s of 10^6 bytes; None when the SKU lists no such number."""
        per_second = self._integer(name)
        return None if per_second is None else per_second // 1_000_000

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


@dataclass(frozen=True)
class AzureCost:
    """What one meter of a subscription's bill comes to, bought one way, in US dollars."""

    meter: str
    # Such as OnDemand, Reservation or SavingsPlan.
    pricing: str
    # In the unit its price is for, such as 1 Hour or 1/Month.
    quantity: float
    paid: float


@dataclass(frozen=True)
class Invoked:
    """A command that ran inside a cluster: its id, what it printed, and how long its pod had no room, in seconds."""

    command: str
    logs: str
    waited: float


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
        self._set_vms: Memo[Tuple[str, ...], Listed[VmRecord]] = Memo(self._read_set_vms)
        self._disks: Memo[Tuple[str, ...], Listed[DiskRecord]] = Memo(self._read_disks)
        self._groups: Memo[Tuple[str, ...], List[ManagedGroup]] = Memo(self._read_groups)
        self._containers: Memo[Tuple[str, ...], Dict[Holder, Container]] = Memo(self._read_containers)
        self._changes: Memo[Tuple[str, ...], Changes] = Memo(self._read_changes)
        self._skus: Memo[Tuple[str, str], RegionSkus] = Memo(self._read_skus)
        self._containers_plans: Memo[str, bool] = Memo(self._read_containers_plan)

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
                # One argument: a group's name may start with -, which az would read as an option of its own.
                f"--resource-group={cluster.resource_group}",
                "--name",
                cluster.name,
                "--file",
                path,
                "--overwrite-existing",
            ]
        )
        return path

    def invoke(self, cluster: AksCluster, script: str, timeout: float) -> Invoked:
        """Run script inside the cluster through az aks command invoke, and give what it printed.

        az doesn't wait for it: it would stop after 5 minutes, and at once where the pod has no room yet. The result is
        read until the command has ended. It has timeout from when the pod has room.
        """
        self._started.invoke(f"{cluster.subscription}/{cluster.resource_group}/{cluster.name}")
        argv = [
            "az",
            "aks",
            "command",
            "invoke",
            "--subscription",
            cluster.subscription,
            f"--resource-group={cluster.resource_group}",
            "--name",
            cluster.name,
            "--command",
            script,
            "--no-wait",
        ]
        begun = self._clock.monotonic()
        named = COMMAND_ID.search(self._cli.text(argv, COMMAND_START_TIMEOUT))
        if named is None:
            raise UnexpectedResponse("unexpected answer: az aks command invoke named no command")
        answer, waited = self._command_result(cluster, named.group(1), begun, timeout)
        state = answer.text("provisioningState")
        if state != "Succeeded":
            reason = answer.optional_text("reason")
            if reason is None:
                raise CommandFailed(f"command invoke ended as {state}")
            raise self._cli.failure(reason)
        logs = answer.optional_text("logs")
        return Invoked(named.group(1), "" if logs is None else logs, waited)

    def _command_result(self, cluster: AksCluster, command: str, begun: float, timeout: float) -> Tuple[Record, float]:
        """Read the result of a command invoke, named by its id, until it has ended, and how long its pod had no room.

        Azure says that a command failed while its pod has no room, though the pod runs once it has some.
        """
        group, name = urllib.parse.quote(cluster.resource_group), urllib.parse.quote(cluster.name)
        url = (
            f"/subscriptions/{cluster.subscription}/resourceGroups/{group}/providers/Microsoft.ContainerService"
            f"/managedClusters/{name}/commandResults/{command}?api-version={COMMAND_RESULTS_API}"
        )
        waited = 0.0
        while self._clock.monotonic() < begun + waited + timeout:
            self._clock.sleep(COMMAND_POLL_SECONDS)
            answer = Record(self._rest("get", url), "az aks command invoke's result")
            result = answer.optional_record("properties")
            if result is None or result.optional_text("provisioningState") not in ENDED:
                continue
            no_room = UNSCHEDULABLE.match(result.optional_text("reason") or "")
            if no_room is None:
                return result, waited
            waited = self._clock.monotonic() - begun
            if waited >= ROOM_MINUTES * SECONDS_PER_MINUTE:
                raise CommandFailed(NO_ROOM.format(ROOM_MINUTES, summary(no_room.group("why"))))
        raise CommandTimedOut("no answer in time")

    def readable_subscriptions(self, subscriptions: Tuple[str, ...]) -> Tuple[str, ...]:
        """Name the subscriptions Resource Graph can read, of those given and in their order; read once per run."""
        return self._readable.get(subscriptions)

    def virtual_machines(self, subscriptions: Tuple[str, ...]) -> Listed[VmRecord]:
        """Read every VM of the subscriptions, through Resource Graph, each row apart; read once per run."""
        return self._vms.get(subscriptions)

    def set_virtual_machines(self, subscriptions: Tuple[str, ...]) -> Listed[VmRecord]:
        """Read every VM of the subscriptions' Uniform scale sets, through Resource Graph; read once per run."""
        return self._set_vms.get(subscriptions)

    def scale_sets(self, subscriptions: Sequence[str]) -> Mapping[str, ScaleSet]:
        """Read the scale sets of the subscriptions, by their ids; one that can't be read is left out."""
        rows = listed(self._graph(SCALE_SET_QUERY, subscriptions), _scale_set)
        return {each.id: each for each in rows.read}

    def autoscaled(self, subscriptions: Sequence[str]) -> FrozenSet[str]:
        """Name what an autoscale setting of the subscriptions that is on sets the size of, by its id in lowercase."""
        rows = self._graph(AUTOSCALE_QUERY, subscriptions)
        return frozenset(row.text("target") for row in rows if row.text("enabled").lower() != "false")

    def changes(self, subscriptions: Tuple[str, ...]) -> Changes:
        """Read what changed in the subscriptions in the last 14 days, through Resource Graph; read once per run."""
        return self._changes.get(subscriptions)

    def managed_disks(self, subscriptions: Sequence[str]) -> Listed[DiskRecord]:
        """Read every managed disk of the subscriptions, through Resource Graph, each row apart; read once per run."""
        return self._disks.get(tuple(subscriptions))

    def managed_groups(self, subscriptions: Sequence[str]) -> List[ManagedGroup]:
        """Read the resource groups of the subscriptions that another Azure resource manages; read once per run."""
        return self._groups.get(tuple(subscriptions))

    def os_disks(self, subscriptions: Tuple[str, ...]) -> Mapping[str, OsDisk]:
        """Give the own disk of each machine of the subscriptions, by the machine's id in lowercase.

        A machine whose disk its record doesn't describe isn't in it.
        """
        machines = (*self.virtual_machines(subscriptions).read, *self.set_virtual_machines(subscriptions).read)
        found = ((machine.id.lower(), machine.facts.own_disk) for machine in machines)
        return {machine: disk for machine, disk in found if disk is not None}

    def containers_plan(self, subscription: str) -> bool:
        """Tell whether a subscription pays for Defender for Containers: its plan is on and its trial is over."""
        return self._containers_plans.get(subscription)

    def _read_containers_plan(self, subscription: str) -> bool:
        """Read the subscription's plan, which one that never turned a plan on doesn't have."""
        url = f"/subscriptions/{subscription}/providers/Microsoft.Security/pricings/Containers?api-version={PLANS_API}"
        answer = self._cli.read_unless(["az", "rest", "--method", "get", "--url", url], NOT_REGISTERED)
        if answer is None:
            return False
        plan = Record(answer, "Microsoft.Security/pricings").record("properties")
        return plan.text("pricingTier") == PLAN_ON and plan.text("freeTrialRemainingTime") == NO_TRIAL

    def containers(self, subscriptions: Sequence[str]) -> Mapping[Holder, Container]:
        """Read the subscriptions and their resource groups, with their tags; read once per run.

        One that can't be read is left out.
        """
        return self._containers.get(tuple(subscriptions))

    def pool_vms(self, subscription: str, group: str) -> List[PoolVm]:
        """Read the VMs of an AKS cluster's pools, in its node resource group; one that can't be read is left out."""
        query = POOL_VMS_QUERY.format(group=json.dumps(group))
        return list(listed(self._graph(query, [subscription]), _pool_vm).read)

    def resources(self, subscriptions: Sequence[str]) -> List[Record]:
        """Read what may be charged for though nothing uses it, as Resource Graph's rows."""
        return self._graph(RESOURCES_QUERY, subscriptions)

    def reserved_machines(self, reservation: str) -> ReservedMachines:
        """Read how much of a reservation of machines, named by its resource id, is used."""
        url = f"{reservation}?api-version={RESERVATIONS_API}&%24expand=instanceView"
        properties = Record(self._rest("get", url), "Azure Compute").record("properties")
        return ReservedMachines(
            charged=properties.record("instanceView").record("utilizationInfo").integer("currentCapacity"),
            vms=len(properties.any_records("virtualMachinesAssociated")),
        )

    def run_shell_script(self, vm: str, script: str) -> str:
        """Run script in the VM, named by its resource id, through Run Command, and give what it printed."""
        self._started.run_command(vm)
        argv = ["az", "vm", "run-command", "invoke", "--ids", vm, "--command-id", "RunShellScript", "--scripts", script]
        answer = Record(self._cli.read(argv, RUN_COMMAND_TIMEOUT), "az vm run-command invoke")
        message = "".join(status.optional_text("message") or "" for status in answer.any_records("value"))
        if STDOUT_MARK not in message:
            raise UnexpectedResponse("unexpected answer: az vm run-command invoke gave no [stdout] part")
        return message.split(STDOUT_MARK, 1)[1].split(STDERR_MARK, 1)[0]

    def metric_batch(self, batch: MetricBatch, window: Window) -> Dict[str, ResourceMetrics]:
        """Read metrics of several resources over the window, and give each one's by its id in lowercase.

        One whose answer can't be read gives the reason.
        """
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
        answers = listed(values, lambda value: (value.text("resourceid"), _resource_metrics(value, batch.dimension)))
        failed = ((row.record.known_text("resourceid"), ResourceMetrics((), row.reason)) for row in answers.unreadable)
        return {resource.lower(): metrics for resource, metrics in (*failed, *answers.read)}

    def cost_rows(self, subscription: str, days: Window) -> List[AzureCost]:
        """Read what the subscription's machines and disks used over whole days, and what is paid for it.

        The upfront and monthly payments of its commitments are spread over what they cover.
        """
        query = f"query?api-version={COST_API}"
        url: Optional[str] = f"/subscriptions/{subscription}/providers/Microsoft.CostManagement/{query}"
        body = _cost_query(days)
        costs: List[AzureCost] = []
        while url:
            page = Record(self._rest("post", url, body), "Cost Management").record("properties")
            costs.extend(_cost(row) for row in page.table("columns", "rows"))
            url = page.optional_text("nextLink")
        return costs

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

    def _read_set_vms(self, subscriptions: Tuple[str, ...]) -> Listed[VmRecord]:
        """Read every VM of the subscriptions' Uniform scale sets, each row apart."""
        return listed(self._graph(SET_VM_QUERY, subscriptions), _vm)

    def _read_disks(self, subscriptions: Tuple[str, ...]) -> Listed[DiskRecord]:
        """Read every managed disk of the subscriptions, each row apart."""
        return listed(self._graph(DISK_QUERY, subscriptions), _disk)

    def _read_groups(self, subscriptions: Tuple[str, ...]) -> List[ManagedGroup]:
        """Read the managed resource groups of the subscriptions."""
        rows = self._graph(MANAGED_GROUPS_QUERY, subscriptions)
        return [ManagedGroup(row.text("subscriptionId"), row.text("name"), row.text("managedBy")) for row in rows]

    def _read_containers(self, subscriptions: Tuple[str, ...]) -> Dict[Holder, Container]:
        """Read the subscriptions and their resource groups, each row apart."""
        found = listed(self._graph(CONTAINERS_QUERY, subscriptions), _container).read
        return {(each.subscription.lower(), each.name.lower() if each.group else ""): each for each in found}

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
        for batch in parts(subscriptions, GRAPH_BATCH):
            options: Dict[str, object] = {"$top": GRAPH_BATCH, "resultFormat": "objectArray"}
            while True:
                body = {"subscriptions": list(batch), "query": query, "options": options}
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


def _cost_query(days: Window) -> Dict[str, object]:
    """Give the query for a bill's machine and disk lines over whole days; the last day's last second is its end."""
    end = days.end - timedelta(seconds=1)
    return {
        "type": "AmortizedCost",
        "timeframe": "Custom",
        "timePeriod": {"from": utc_text(days.start), "to": utc_text(end)},
        "dataset": {
            "granularity": "None",
            "aggregation": {name: {"name": name, "function": "Sum"} for name in COST_FIGURES},
            "grouping": [{"type": "Dimension", "name": name} for name in COST_GROUPS],
            "filter": {
                "and": [
                    {"dimensions": {"name": name, "operator": "In", "values": list(values)}}
                    for name, values in COST_LINES.items()
                ]
            },
        },
    }


def _cost(row: Record) -> AzureCost:
    """Read one row of a bill, whose meter is empty when the row names none."""
    return AzureCost(
        meter=row.optional_text("ResourceGuid") or "",
        pricing=row.text("PricingModel"),
        quantity=row.number("UsageQuantity"),
        paid=row.number("CostUSD"),
    )


def region_of(location: str) -> str:
    """Give a location as the prices, the Compute SKUs and the nodes' zone labels write it, such as westeurope."""
    return location.replace(" ", "").lower()


def node_subscription(provider_id: str) -> Optional[str]:
    """Give the subscription, in lowercase, that holds the VM of a node; None for a provider id that names none."""
    match = NODE_SUBSCRIPTION.match(provider_id)
    return None if match is None else match.group(1).lower()


def managing_types(groups: Sequence[ManagedGroup]) -> Dict[Tuple[str, str], str]:
    """Give the resource type that runs each managed resource group, by its subscription and lowercase name."""
    types: Dict[Tuple[str, str], str] = {}
    for group in groups:
        match = PROVIDER_TYPE.search(group.managed_by)
        types[(group.subscription, group.name.lower())] = UNKNOWN if match is None else match.group(1)
    return types


def in_uniform_set(vm: str) -> bool:
    """Tell whether a VM, named by its resource id, is one of a Uniform scale set's: its id is a part of its set's."""
    return UNIFORM_SET in vm.lower()


def cluster_node(managed_by: Optional[str]) -> bool:
    """Tell whether a VM is an AKS cluster's node, from the resource type that runs its resource group."""
    return managed_by is not None and managed_by.lower() == MANAGED_CLUSTER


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
    pools = record.known_records("agentPoolProfiles")
    sensor = record.known_record("securityProfile").known_record("defender").known_record("securityMonitoring")
    return AksCluster(
        subscription=subscription,
        name=record.text("name"),
        resource_group=record.text("resourceGroup"),
        location=region_of(record.text("location")),
        power=None if state is None else state.optional_text("code"),
        access=None if access is None else _access(access),
        entra_id=record.optional_record("aadProfile") is not None,
        tags=record.known_texts("tags"),
        sku=_aks_sku(record.known_record("sku")),
        support_plan=record.known_text("supportPlan"),
        machines=sum(pool.known_integer("count") for pool in pools),
        states=tuple(each.known_text("provisioningState") for each in (record, *pools)),
        node_group=record.known_text("nodeResourceGroup"),
        stopping_pools=frozenset(pool.known_text("name") for pool in pools if _keeps_stopped(pool)),
        spot_pools=frozenset(pool.known_text("name") for pool in pools if pool.known_text("scaleSetPriority") == SPOT),
        licence=record.known_record("windowsProfile").known_text("licenseType"),
        defender=sensor.known_flag("enabled"),
        version=record.known_text("currentKubernetesVersion"),
        reserved_pools=frozenset(
            pool.known_text("name") for pool in pools if pool.known_text("capacityReservationGroupId")
        ),
        host_pools=frozenset(pool.known_text("name") for pool in pools if pool.known_text("hostGroupId")),
        stoppable=_stoppable(record, pools),
    )


def _aks_sku(record: Record) -> AksSku:
    """Read a cluster's SKU."""
    return AksSku(record.known_text("name"), record.known_text("tier"))


def _stoppable(record: Record, pools: Sequence[Record]) -> bool:
    """Tell whether Azure stops an AKS cluster."""
    scale_sets = bool(pools) and all(pool.known_text("type") == SCALE_SETS for pool in pools)
    return scale_sets and record.known_record("nodeProvisioningProfile").known_text("mode") != PROVISIONED


def _keeps_stopped(pool: Record) -> bool:
    """Tell whether an AKS pool keeps machines it doesn't run, stopped."""
    return any(pool.known_text(setting) == STOPS for setting in STOP_SETTINGS)


def _pool_vm(row: Record) -> PoolVm:
    """Read one VM row of an AKS cluster's pools."""
    return PoolVm(
        id=row.text("id"),
        size=row.text("size"),
        power=row.text("power"),
        state=row.text("state"),
        created=row.text("created"),
        priority=row.text("priority"),
        pool=row.text("nodePool") or row.text("pool"),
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
        data_disks=tuple(_data_disk(disk) for disk in row.any_records("dataDisks")),
        facts=_vm_facts(row, row.optional_record("osDisk")),
    )


def _vm_facts(row: Record, os_disk: Optional[Record]) -> VmFacts:
    """Read how the VM of a row is bought and what it may become."""
    managed = None if os_disk is None else os_disk.optional_record("managedDisk")
    return VmFacts(
        tags=row.known_texts("tags"),
        created=row.text("created"),
        scale_set=row.text("scaleSet"),
        terms=_terms(row),
        security=row.text("security"),
        host_encryption=_flag(row, "hostEncryption"),
        generation=row.text("generation"),
        controller=row.text("controller"),
        ultra=_flag(row, "ultra"),
        hibernation=_flag(row, "hibernation"),
        interfaces=row.optional_integer("interfaces"),
        os_disk="" if managed is None else managed.optional_text("id") or "",
        os_cached=os_disk is not None and _cached(os_disk),
        os_accelerated=os_disk is not None and _accelerated(os_disk),
        os_on_host=os_disk is not None and os_disk.optional_record("diffDiskSettings") is not None,
        own_disk=None if os_disk is None else _own_disk(os_disk, in_uniform_set(row.text("id"))),
    )


def _own_disk(record: Record, in_set: bool) -> Optional[OsDisk]:
    """Read a VM's own disk as its record lists it; a Uniform scale set's VM always takes its own with it."""
    managed, local = record.optional_record("managedDisk"), record.optional_record("diffDiskSettings")
    sku = "" if managed is None else managed.optional_text("storageAccountType") or ""
    on_host = local is not None and local.optional_text("option") == LOCAL_DISK
    size = record.optional_integer("diskSizeGB")
    if size is None or not (on_host or sku):
        return None
    return OsDisk(sku, size, on_host, in_set or record.optional_text("deleteOption") == DELETED)


def _data_disk(record: Record) -> DataDiskRef:
    """Read one of a VM's data disks."""
    managed = record.optional_record("managedDisk")
    return DataDiskRef(
        lun=record.integer("lun"),
        managed_disk=None if managed is None else managed.optional_text("id") or "",
        size_gb=record.optional_integer("diskSizeGB"),
        cached=_cached(record),
        own=record.optional_text("createOption") != "Attach",
        accelerated=_accelerated(record),
    )


def _cached(record: Record) -> bool:
    """Tell whether the host caches a disk, as a VM's record lists it."""
    return record.optional_text("caching") in ("ReadOnly", "ReadWrite")


def _accelerated(record: Record) -> bool:
    """Tell whether a disk's Write Accelerator is on, as a VM's record lists it."""
    return record.optional_flag("writeAcceleratorEnabled") is True


def _scale_set(row: Record) -> ScaleSet:
    """Read one scale-set row of Resource Graph."""
    return ScaleSet(
        id=row.text("id").lower(),
        size=row.text("size"),
        tags=row.known_texts("tags"),
        terms=_terms(row),
    )


def _terms(row: Record) -> Terms:
    """Read how the VM of a row, or the VMs of a scale set's, are bought and placed."""
    return Terms(
        priority=row.text("priority"),
        licence=row.text("licence"),
        host=row.text("host"),
        reservation=row.text("reservation"),
        proximity=row.text("proximity"),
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
        resource_group=row.text("resourceGroup"),
        tags=row.known_texts("tags"),
        state=row.text("state"),
        holder=row.text("holder"),
        os_type=row.text("osType"),
        created=row.text("created"),
        bursting=_flag(row, "bursting"),
        sector=row.optional_integer("sector"),
        image=row.text("image"),
        encryption=row.text("encryption"),
    )


def _container(row: Record) -> Container:
    """Read one subscription or resource group row of Resource Graph."""
    return Container(
        subscription=row.text("subscriptionId"),
        group=row.text("type").lower() == RESOURCE_GROUP_TYPE,
        name=row.text("name"),
        tags=row.known_texts("tags"),
        offer=row.optional_text("offer") or "",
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
        for found in metric.any_records("timeseries"):
            points = tuple(_metric_point(point) for point in found.any_records("data"))
            series.append(MetricSeries(name, _dimension_value(found, dimension), points))
    return ResourceMetrics(tuple(series), error)


def _dimension_value(series: Record, dimension: str) -> str:
    """Give a series' value of the dimension, whose name Azure Monitor writes in either case; "" where it has none."""
    for metadata in series.any_records("metadatavalues"):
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


def _texts(record: Record, key: str) -> Set[str]:
    """Read a list of texts that Azure may leave out, as none."""
    found = record.optional_texts(key)
    return set() if found is None else set(found)


def _capabilities(record: Record) -> Dict[str, str]:
    """Read a record's capabilities; one without its name or its value isn't listed."""
    found: Dict[str, str] = {}
    for capability in record.any_records("capabilities"):
        name, value = capability.optional_text("name"), capability.optional_text("value")
        if name is not None and value is not None:
            found[name] = value
    return found


def _ultra_ssd_zones(info: Record) -> Set[str]:
    """Give the zones of one location that offer Ultra Disk with a SKU; zoneDetails lists only zones with extras."""
    zones: Set[str] = set()
    for detail in info.any_records("zoneDetails"):
        if _capabilities(detail).get("UltraSSDAvailable") == "True":
            zones |= _texts(detail, "Name")
    return zones


def _sku(item: Record) -> ComputeSku:
    """Read one Compute SKU: its capabilities, and the zones and region it is offered in to the subscription.

    A SKU that lists no location is offered nowhere. A restriction of zones that names none of them restricts them all,
    and any other restriction, the whole region.
    """
    locations = item.any_records("locationInfo")
    zones: Set[str] = set()
    ultra_zones: Set[str] = set()
    for info in locations:
        zones |= _texts(info, "zones")
        ultra_zones |= _ultra_ssd_zones(info)
    offered = bool(locations)
    for restriction in item.any_records("restrictions"):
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
