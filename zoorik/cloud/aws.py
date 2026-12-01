"""AWS through aws: the account and its bill, EKS, EC2, load balancers, CloudWatch, Systems Manager and the prices.

AwsCli is the only class that builds aws commands. Every call names its region, so no region is taken from the
environment or a profile. Each answer is parsed into the dataclasses below, with a field Optional only where AWS
documents that it may leave it out. A machine, disk or price of a list that can't be read leaves out only itself.
"""

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, Union

from zoorik.cloud.cli import CloudCli, Host, Reason, Tool, Window, kubeconfig_file, parts, utc_text
from zoorik.cloud.fields import Listed, Record, listed, parse_json, texts_of
from zoorik.cloud.gpus import Gpus
from zoorik.cloud.started import StartedCommands
from zoorik.errors import (
    AccessDenied,
    AssessmentError,
    CommandFailed,
    CommandTimedOut,
    NotSignedIn,
    Throttled,
    UnexpectedResponse,
)
from zoorik.system.memo import Memo

# Systems Manager answers so while a command it was sent is still on its way to the instance.
NOT_DELIVERED = Reason(r"invocationdoesnotexist", CommandFailed, "the command has not reached the instance yet")

# Rows are tried in order and the first match wins, so the specific rows come before the general ones. Throttling
# comes first: a throttled call is tried again whatever else its error says.
AWS_REASONS = (
    Reason(
        r"limitexceeded|throttl|rate exceeded|too ?many ?requests|\b429\b",
        Throttled,
        "AWS is throttling requests; try again later",
    ),
    Reason(r"ssm:sendcommand", AccessDenied, "no permission to use Systems Manager Run Command (ssm:SendCommand)"),
    Reason(
        r"ssm:getcommandinvocation",
        AccessDenied,
        "no permission to read Run Command results (ssm:GetCommandInvocation)",
    ),
    NOT_DELIVERED,
    # EC2's, for an id that names none; Systems Manager's has no more to its name.
    Reason(r"invalid(instanceid|volume)\.notfound", CommandFailed, "a machine or a volume no longer exists"),
    Reason(r"invalidinstanceid", CommandFailed, "Systems Manager cannot reach this instance"),
    Reason(r"unable to locate credentials", NotSignedIn, "no AWS credentials; run aws configure or aws sso login"),
    Reason(r"token has expired", NotSignedIn, "AWS sign-in has expired; run aws sso login"),
    Reason(r"expiredtoken", NotSignedIn, "AWS credentials have expired"),
    Reason(r"accessdenied|unauthorizedoperation", AccessDenied, "access denied"),
    Reason(r"optinrequired", CommandFailed, "region not enabled for this account"),
    Reason(r"timed out", CommandTimedOut, "no answer in time"),
)

AWS = Tool(
    cloud="AWS",
    output=("--output", "json"),
    # The pager would wait for a key press on long answers. On Windows aws writes the ANSI code page unless told
    # otherwise, and fails on a name with a character that isn't in it.
    overrides={"AWS_PAGER": "", "AWS_CLI_OUTPUT_ENCODING": "utf-8"},
    reasons=AWS_REASONS,
    cmd_script=False,
)

# Every account has us-east-1, so the account-wide calls go there.
ACCOUNT_REGION = "us-east-1"
# The Price List API answers in us-east-1.
PRICE_LIST_REGION = "us-east-1"
# The Price List's code for EC2, whose products are its machines and its volumes.
EC2_PRICES = "AmazonEC2"
# The Price List's code for EKS, whose products are what its clusters pay.
EKS_PRICES = "AmazonEKS"
# What is charged for an instance that pays for Windows, and for nothing else of Microsoft's.
WINDOWS_OPERATION = "RunInstances:0002"
# A region's whole price list, and its whole list of instance types, take minutes to page through.
PRICE_LIST_TIMEOUT = 300.0
INSTANCE_TYPES_TIMEOUT = 300.0
# The instance states in which an instance holds its EBS volumes.
LIVE_STATES = "Name=instance-state-name,Values=pending,running,stopping,stopped"
# How many instances and volumes one call asks for by their ids.
INSTANCES_A_CALL = 100
VOLUMES_A_CALL = 200
SSM_DOCUMENT = "AWS-RunShellScript"
SSM_COMMENT = "Zoorik disk assessment: reads disk usage"
# How long the script may run on the instance, and how long Systems Manager may take to deliver it.
SSM_EXECUTION_SECONDS = 120
SSM_DELIVERY_SECONDS = 300
# CloudWatch figures are read METRICS_A_CALL series in a call. On Windows a command line holds at most 32,767
# characters, and each quote of the queries' JSON takes two.
METRICS_A_CALL = 100
QUERIES_LENGTH = 24_000
# How CloudWatch says it couldn't read a series.
SERIES_FAILED = ("InternalError", "Forbidden")
# The statuses of an EKS cluster that runs: EKS writes a kubeconfig for it, and takes a change of it.
RUNNING_EKS = ("ACTIVE", "UPDATING")
# The control plane that every EKS cluster has unless a larger one was asked for.
STANDARD_TIER = "standard"
# Where EKS keeps the metrics of its control planes, and the one of what their database (etcd) holds.
EKS_METRICS = "AWS/EKS"
DATABASE_SIZE = "etcd_mvcc_db_total_size_in_use_in_bytes"
RUNNING_ONLY = "Name=instance-state-name,Values=running"
# The state of an Auto Scaling group's instance that is at work, not waiting in its warm pool, starting or leaving.
IN_SERVICE = "InService"
# The term of a 1-year commitment with nothing paid upfront, as the Price List names it.
ONE_YEAR_TERM = {"LeaseContractLength": "1yr", "OfferingClass": "standard", "PurchaseOption": "No Upfront"}
# The same of an EC2 Instance Savings Plan, whose length is in seconds.
PLAN_TERM = ("--savings-plan-types", "EC2Instance", "--savings-plan-payment-options", "No Upfront")
YEAR_SECONDS = 365 * 24 * 3600
# What a bill's figures are, with the payments of its commitments spread over what they cover.
COST_METRICS = ("NetAmortizedCost", "UsageQuantity")
# Of a series' figures only these are kept where they are added up: how many there are, their sum and the lowest.
METRIC_TOTALS = (
    "{MetricDataResults: MetricDataResults[]"
    ".{Id: Id, StatusCode: StatusCode, Periods: length(Values), Sum: sum(Values), Least: min(Values)}}"
)
# What is kept of a VPN connection: its whole record holds the keys of its tunnels.
VPN_FIELDS = (
    "{VpnConnections: VpnConnections[]"
    ".{VpnConnectionId: VpnConnectionId, State: State, VpnConcentratorId: VpnConcentratorId,"
    " TunnelBandwidth: Options.TunnelBandwidth}}"
)
# A Nitro instance type that lists no attachment limit of its own shares 28 among its network interfaces, EBS volumes
# and NVMe instance store volumes.
NITRO_ATTACHMENTS = 28
# An instance on Xen takes this many volumes.
XEN_ATTACHMENTS = 39
# EKS tags each node with one of these keys; a self-managed node carries kubernetes.io/cluster/<name> instead.
EKS_TAG_KEYS = ("eks:cluster-name", "eks:eks-cluster-name", "aws:eks:cluster-name")
CLUSTER_TAG = "kubernetes.io/cluster/"
NAME_TAG = "Name"
# EC2 tags an Auto Scaling group's instances with its name.
GROUP_TAG = "aws:autoscaling:groupName"
# What started an instance for a cluster tags it with its own name under one of these: a managed node group, Karpenter's
# NodePool, EKS Auto Mode's, or an Auto Scaling group, which a node group's instances are in too.
POOL_TAGS = ("eks:nodegroup-name", "karpenter.sh/nodepool", "eks:kubernetes-node-pool-name", GROUP_TAG)
# The tags that EMR and Batch give their instances, whose sizes and number are theirs to set.
SERVICE_TAGS = ("aws:elasticmapreduce:job-flow-id", "AWSBatchServiceTag")
# The tenancies of an instance on hardware that no other customer's instances run on, and of them the one on a dedicated
# host, which is charged for whatever runs on it.
ON_HOST = "host"
OWN_HARDWARE = ("dedicated", ON_HOST)
# What an instance's CpuOptions says is enabled or not, and few types have.
PROCESSOR_FEATURES = ("AmdSevSnp", "NestedVirtualization")
# The lists of a network interface's IPv4 addresses, and of its IPv6 ones; a block of addresses takes the room of one.
ADDRESSES = (("PrivateIpAddresses", "Ipv4Prefixes"), ("Ipv6Addresses", "Ipv6Prefixes"))
# What lists the GPUs and other accelerators of an instance type, and the list's name there.
ACCELERATORS = (
    ("GpuInfo", "Gpus"),
    ("InferenceAcceleratorInfo", "Accelerators"),
    ("NeuronInfo", "NeuronDevices"),
    ("FpgaInfo", "Fpgas"),
    ("MediaAcceleratorInfo", "Accelerators"),
)
# The part of a GPU that each of a type's GPUs is, when it is a whole one.
WHOLE = 1.0
# The tags of so many load balancers come in one call.
TAGS_AT_ONCE = 20
# What an ARN of a load balancer holds before the name its metrics have.
BALANCER_ARN = ":loadbalancer/"
LAST_PORT = 65535
# Why an instance or volume has other prices than its region's.
ELSEWHERE = "in a Local or Wavelength Zone or on an Outpost, at other prices than the region's"


@dataclass(frozen=True)
class AwsScope:
    """What the run reads of AWS: the signed-in account and its enabled regions."""

    account: str
    regions: Tuple[str, ...]


@dataclass(frozen=True)
class EksCluster:
    """One EKS cluster's record."""

    region: str
    name: str
    status: str
    # resourcesVpcConfig: whether the API server answers from the internet; None where the record doesn't say.
    public_endpoint: Optional[bool]
    # Its Kubernetes version, such as 1.33; "" when not given.
    version: str
    # upgradePolicy: EXTENDED when it stays on a version past standard support; "" when not given.
    support: str
    # controlPlaneScalingConfig: standard, or a provisioned tier such as tier-2xl; standard where it isn't set.
    tier: str
    tags: Mapping[str, str]


@dataclass(frozen=True)
class AttachedVolume:
    """An EBS volume attached to an instance, and the device name it is attached at."""

    device: str
    volume: str
    # When it was attached, in UTC; "" when not given.
    attached: str


@dataclass(frozen=True)
class InstanceFacts:
    """What says how an instance is bought and what it may become; a text is "" where AWS doesn't give it."""

    # When it was last started, in UTC.
    launched: str
    # What is charged for it, such as RunInstances:0002 for Windows.
    operation: str
    zone: str
    # The Outpost it is on, by its ARN.
    outpost: str
    # default, dedicated or host.
    tenancy: str
    placement_group: str
    # The capacity reservation it is in, by its id.
    reservation: str
    hibernation: bool
    enclave: bool
    # A service of AWS's manages it (Operator.Managed).
    managed: bool
    ena: bool
    # legacy-bios or uefi.
    boot_mode: str
    # Its root volume is its host's, and no EBS volume.
    root_on_host: bool
    # Its image is sold on the AWS Marketplace, 32-bit or paravirtual, so not every type takes it.
    limited_image: bool
    # It uses AMD SEV-SNP or nested virtualization, which few types have.
    processor_feature: bool
    # One of its network interfaces is an EFA or of another special kind, or has ENA Express on.
    network_feature: bool
    tpm: bool
    # The most IPv4 or IPv6 addresses, or blocks of them, that one of its network interfaces has.
    addresses: int
    # The id of the instance profile that lets it call AWS.
    profile: str


@dataclass(frozen=True)
class Ec2Instance:
    """One EC2 instance."""

    id: str
    instance_type: str
    state: str
    # windows for a Windows instance; AWS leaves it out for the others.
    platform: Optional[str]
    # None for an untagged instance.
    tags: Optional[Mapping[str, str]]
    # Such as spot or capacity-block; AWS leaves it out for an on-demand instance.
    lifecycle: Optional[str]
    # None when its record doesn't name its root device.
    root_device: Optional[str]
    volumes: Tuple[AttachedVolume, ...]
    interfaces: int
    facts: InstanceFacts

    @property
    def name(self) -> str:
        """Name the instance by its Name tag, or by its id when it has none."""
        return (self.tags or {}).get(NAME_TAG) or self.id


@dataclass(frozen=True)
class AutoScalingGroup:
    """One Auto Scaling group: what says whether its instances change by themselves."""

    name: str
    least: int
    most: int
    # It may have instances of several types, or on spot and on demand.
    mixed: bool


@dataclass(frozen=True)
class VolumeHolder:
    """What a volume is attached to, and whether the volume is deleted with it."""

    # An instance, by its id; "" for what a service of AWS's runs out of sight, such as a container of Fargate's.
    instance: str
    own: bool


@dataclass(frozen=True)
class EbsVolume:
    """One EBS volume."""

    id: str
    volume_type: str
    size_gib: int
    # AWS leaves the IOPS out for magnetic, st1 and sc1 volumes, and gives the throughput (MiB/s) for gp3 only.
    iops: Optional[int]
    throughput: Optional[int]
    multi_attach: bool
    zone: str
    # The Outpost it is on, by its ARN; "" for none.
    outpost: str
    # Such as in-use, or available for a volume that nothing holds.
    state: str
    # When it was created, in UTC.
    created: str
    tags: Mapping[str, str]
    # A service of AWS's manages it (Operator.Managed).
    managed: bool
    holders: Tuple[VolumeHolder, ...]


@dataclass(frozen=True)
class TypeFacts:
    """What says which instances an instance type may hold; what AWS doesn't give is None, "" or not true."""

    current: bool
    clock_ghz: Optional[float]
    # The vCPUs a processor core runs.
    threads: Optional[int]
    # nitro or xen; "" for a bare-metal type.
    hypervisor: str
    boot_modes: Tuple[str, ...]
    ena: bool
    tpm: bool
    # What it gives to its network all day, over all of its network cards, and what it bursts to.
    network_gbps: float
    network_burst_gbps: float
    # What it bursts to for its volumes; None for a type that isn't EBS-optimized.
    burst_iops: Optional[int]
    burst_mbps: Optional[float]
    # Its GPUs and other accelerators, such as 1 x T4; "" for none.
    accelerators: str


@dataclass(frozen=True)
class InstanceType:
    """One EC2 instance type: what it holds, and its EBS and network limits."""

    name: str
    vcpus: int
    memory_mib: int
    architectures: Tuple[str, ...]
    burstable: bool
    # It lists GPU details, however many GPUs they count: a type may have a part of one.
    gpu: bool
    # It boots hardware virtual machines, the only ones EKS's machine images are.
    hvm: bool
    # EbsInfo: AWS gives the attachment limit and its kind (shared or dedicated) for some types only.
    max_attachments: Optional[int]
    attachment_limit: Optional[str]
    ebs_nvme: str
    # EbsOptimizedInfo, for EBS-optimized types only.
    baseline_iops: Optional[int]
    baseline_mbps: Optional[float]
    # InstanceStorageInfo, for types with instance storage only.
    store_disks: int
    store_nvme: Optional[str]
    # The network interfaces of its default network card, and the IPv4 addresses each takes.
    max_interfaces: int
    ipv4_per_interface: int
    facts: TypeFacts
    # Those it has whole, all of one kind; None for a part of one, and where AWS doesn't say.
    gpus: Optional[Gpus] = None

    @property
    def nitro(self) -> bool:
        """Tell whether the type attaches EBS volumes as NVMe devices: a Nitro instance type."""
        return self.ebs_nvme == "required"

    @property
    def attachments(self) -> int:
        """Give how many volumes and network interfaces after the first the type takes together.

        A limit AWS lists already leaves out the first interface and the NVMe instance store. A Nitro type that lists
        none shares 28 with them too, and a Xen type takes 39 volumes.
        """
        if self.max_attachments is not None:
            return self.max_attachments
        if not self.nitro:
            return XEN_ATTACHMENTS
        return NITRO_ATTACHMENTS - 1 - (0 if self.store_nvme in (None, "unsupported") else self.store_disks)


@dataclass(frozen=True)
class Invocation:
    """Where a Systems Manager command stands on one instance, and what it printed."""

    status: str
    # The status in more detail; the status itself when Systems Manager gives no more.
    details: str
    # Empty while it has printed nothing.
    stdout: str


@dataclass(frozen=True)
class CloudWatchSeries:
    """One series of a CloudWatch metric, the seconds each of its figures is of, and the statistic they are."""

    namespace: str
    metric: str
    dimensions: Tuple[Tuple[str, str], ...]
    period: int = 3600
    # Such as Maximum, Minimum or Sum.
    stat: str = "Maximum"


# A series' Maximum of each hour or other period that has data, by its time stamp, or why CloudWatch couldn't read it.
Maxima = Union[Mapping[str, float], AssessmentError]


@dataclass(frozen=True)
class MetricTotals:
    """What a series adds up to: the periods that have a figure, the figures' sum, and the lowest (0 for none)."""

    periods: int
    sum: float
    least: float


# A series' totals, or why CloudWatch couldn't read it.
Totals = Union[MetricTotals, AssessmentError]


@dataclass(frozen=True)
class PriceDimension:
    """One price of a Price List product: US dollars per unit."""

    usd: float
    unit: str


@dataclass(frozen=True)
class PriceProduct:
    """One product of the AWS Price List, with its prices on demand and for a year with nothing paid upfront."""

    attributes: Mapping[str, str]
    on_demand: Tuple[PriceDimension, ...]
    one_year: Tuple[PriceDimension, ...]


@dataclass(frozen=True)
class SpotPrice:
    """One spot price of a machine type in one zone, and when it took effect."""

    machine_type: str
    zone: str
    price: float
    stamp: str


@dataclass(frozen=True)
class AwsCost:
    """What one group of lines of an account's bill comes to over a month or a part of one, in US dollars."""

    # The group's value of each dimension, such as its usage type.
    keys: Tuple[str, ...]
    quantity: float
    unit: str
    paid: float


@dataclass(frozen=True)
class AppBalancer:
    """One Application Load Balancer."""

    arn: str
    state: str
    # internal or internet-facing.
    scheme: str
    vpc: str
    # ipv4, dualstack or dualstack-without-public-ipv4.
    addresses: str
    # Where it stands: its Outpost, or the name its zones have in common, which is the region's or a Local Zone's.
    sites: FrozenSet[str]
    security_groups: FrozenSet[str]
    created: str


@dataclass(frozen=True)
class ListenerAction:
    """What a listener does with a request."""

    # Such as forward, redirect or fixed-response.
    kind: str
    # A redirect's protocol, port, host, path, query and status, or a fixed response's status and text.
    answer: Tuple[str, ...]


@dataclass(frozen=True)
class RuleCondition:
    """What a rule looks at, such as host-header, and the values it takes; none when it takes other things."""

    field: str
    values: Tuple[str, ...]


@dataclass(frozen=True)
class ListenerRule:
    """One rule of a listener, besides its default one: what it takes a request for, and what it does with it."""

    conditions: Tuple[RuleCondition, ...]
    actions: Tuple[ListenerAction, ...]


@dataclass(frozen=True)
class AppListener:
    """One listener of an Application Load Balancer, and what it does with a request none of its rules takes."""

    arn: str
    port: int
    # HTTP or HTTPS.
    protocol: str
    # How it checks its clients' certificates: the mode, the trust store and whether one may be out of date; none when
    # it doesn't.
    client_tls: Tuple[str, ...]
    default: Tuple[ListenerAction, ...]


@dataclass(frozen=True)
class InboundRule:
    """What a security group lets in: a protocol ("-1" for all), its ports, and from where."""

    protocol: str
    first_port: int
    last_port: int
    sources: FrozenSet[str]


@dataclass(frozen=True)
class SecurityGroup:
    """One security group: its tags, and what it lets in."""

    tags: Mapping[str, str]
    inbound: Tuple[InboundRule, ...]


def priced_here(region: str, zone: str, outpost: str) -> bool:
    """Tell whether a disk or VM has its region's prices: it is in one of the region's own zones, and on no Outpost."""
    return not outpost and zone[:-1] in ("", region)


def serviced(instance: Ec2Instance) -> bool:
    """Tell whether a service of AWS's manages an instance."""
    return instance.facts.managed or any(tag in (instance.tags or {}) for tag in SERVICE_TAGS)


def balancer_name(arn: str) -> str:
    """Give the name a load balancer's metrics have, from its ARN."""
    return arn.rsplit(BALANCER_ARN, maxsplit=1)[-1]


class AwsCli:
    """AWS, read through aws."""

    cloud = "AWS"

    def __init__(self, host: Host, started: StartedCommands) -> None:
        """Run aws on host; keep each Systems Manager start in started."""
        self._cli = CloudCli(AWS, host)
        self._temp_root = host.temp_root
        self._started = started
        self._cluster_names: Memo[str, Tuple[str, ...]] = Memo(self._read_cluster_names)
        self._instances: Memo[str, Listed[Ec2Instance]] = Memo(self._read_instances)
        self._volumes: Memo[str, Listed[EbsVolume]] = Memo(self._read_volumes)
        self._instance_types: Memo[str, Dict[str, InstanceType]] = Memo(self._read_instance_types)
        self._type_zones: Memo[str, Dict[str, Tuple[str, ...]]] = Memo(self._read_type_zones)
        self._cluster_versions: Memo[str, Dict[str, str]] = Memo(self._read_cluster_versions)
        self._balancers: Memo[str, List[Record]] = Memo(self._read_balancers)

    def scope(self) -> AwsScope:
        """Read the signed-in account and its enabled regions; a region list that can't be read fails the scope."""
        answer = self._cli.read(["aws", "sts", "get-caller-identity", "--region", ACCOUNT_REGION])
        account = Record(answer, "aws sts get-caller-identity").text("Account")
        argv = ["aws", "ec2", "describe-regions", "--query", "Regions[].RegionName", "--region", ACCOUNT_REGION]
        try:
            regions = texts_of(self._cli.read(argv), "aws ec2 describe-regions")
        except AssessmentError as error:
            raise type(error)(f"could not list the account's regions: {error}") from error
        return AwsScope(account, tuple(sorted(regions)))

    def cluster_names(self, region: str) -> Tuple[str, ...]:
        """Name the EKS clusters of a region; read once per run, for both parts."""
        return self._cluster_names.get(region)

    def cluster(self, region: str, name: str) -> EksCluster:
        """Read one EKS cluster's record."""
        answer = self._cli.read(["aws", "eks", "describe-cluster", "--name", name, "--region", region])
        record = Record(answer, "aws eks describe-cluster").record("cluster")
        network = record.optional_record("resourcesVpcConfig")
        return EksCluster(
            region=region,
            name=name,
            status=record.text("status"),
            public_endpoint=None if network is None else network.optional_flag("endpointPublicAccess"),
            version=record.known_text("version"),
            support=record.known_record("upgradePolicy").known_text("supportType"),
            tier=record.known_record("controlPlaneScalingConfig").known_text("tier") or STANDARD_TIER,
            tags=record.known_texts("tags"),
        )

    def cluster_versions(self, region: str) -> Mapping[str, str]:
        """Read the support each Kubernetes version has, such as EXTENDED_SUPPORT, in a region; read once per run."""
        return self._cluster_versions.get(region)

    def database_sizes(self, region: str, cluster: str, window: Window) -> List[float]:
        """Read the most bytes an EKS cluster's database (etcd) held in each hour of window; none when none is kept.

        The metric's series of the cluster are those whose only dimension holds the cluster's name.
        """
        found = self.metric_series(region, EKS_METRICS, DATABASE_SIZE)
        own = [each for each in found if [value for _, value in each.dimensions] == [cluster]]
        sizes: List[float] = []
        for maxima in self.maxima(region, own, window):
            if isinstance(maxima, AssessmentError):
                raise maxima
            sizes.extend(maxima.values())
        return sizes

    def pool_instances(self, region: str) -> List[Ec2Instance]:
        """Read a region's running instances that have one of POOL_TAGS; one that can't be read is left out."""
        tagged = f"Name=tag-key,Values={','.join(POOL_TAGS)}"
        return list(self._describe_instances(region, ["--filters", RUNNING_ONLY, tagged]).read)

    def in_service(self, region: str) -> FrozenSet[str]:
        """Name the instances that a region's Auto Scaling groups have in service."""
        groups = self._describe_groups(region)
        members = listed((each for group in groups for each in group.any_records("Instances")), _member)
        return frozenset(name for name, state in members.read if state == IN_SERVICE)

    def write_kubeconfig(self, region: str, cluster: str) -> str:
        """Write the cluster's kubeconfig to the run's temporary folder, and give its path."""
        path = kubeconfig_file(self._temp_root, ("eks", region, cluster))
        self._cli.run(["aws", "eks", "update-kubeconfig", "--name", cluster, "--kubeconfig", path, "--region", region])
        return path

    def instances(self, region: str) -> Listed[Ec2Instance]:
        """Read the instances of a region that hold their volumes; read once per run, for both parts."""
        return self._instances.get(region)

    def volumes(self, region: str) -> Listed[EbsVolume]:
        """Read the EBS volumes of a region; read once per run."""
        return self._volumes.get(region)

    def instances_by_id(self, region: str, ids: Sequence[str]) -> List[Ec2Instance]:
        """Read instances of a region by their ids, also those a list hides, such as EKS Auto Mode's."""
        reads = (self._describe_instances(region, ["--instance-ids", *part]) for part in parts(ids, INSTANCES_A_CALL))
        return [each for found in reads for each in found.read]

    def volumes_by_id(self, region: str, ids: Sequence[str]) -> List[EbsVolume]:
        """Read volumes of a region by their ids, also those a list hides, such as EKS Auto Mode's."""
        reads = (self._describe_volumes(region, ["--volume-ids", *part]) for part in parts(ids, VOLUMES_A_CALL))
        return [each for found in reads for each in found.read]

    def auto_scaling_groups(self, region: str) -> Mapping[str, AutoScalingGroup]:
        """Read the Auto Scaling groups of a region, by their names; one that can't be read is left out."""
        groups = listed(self._describe_groups(region), _auto_scaling_group)
        return {group.name: group for group in groups.read}

    def eks_node(self, region: str, instance: Ec2Instance) -> bool:
        """Tell whether an instance is an EKS cluster's node, from its tags.

        A node that EKS doesn't tag itself has its cluster's name in a tag, as the nodes of other clusters do; so the
        region's EKS clusters are read for one.
        """
        keys = tuple(instance.tags or {})
        if any(key in EKS_TAG_KEYS for key in keys):
            return True
        clusters = [key[len(CLUSTER_TAG) :] for key in keys if key.startswith(CLUSTER_TAG)]
        return bool(clusters) and any(cluster in self.cluster_names(region) for cluster in clusters)

    def instance_types(self, region: str) -> Mapping[str, InstanceType]:
        """Read every instance type of a region, by name; read once per run."""
        return self._instance_types.get(region)

    def type_zones(self, region: str) -> Mapping[str, Tuple[str, ...]]:
        """Read the zones of a region that offer each instance type; read once per run."""
        return self._type_zones.get(region)

    def ssm_online(self, region: str) -> FrozenSet[str]:
        """Name the instances of a region whose Systems Manager agent is online."""
        argv = [
            "aws",
            "ssm",
            "describe-instance-information",
            "--filters",
            "Key=PingStatus,Values=Online",
            "Key=ResourceType,Values=EC2Instance",
            "--region",
            region,
        ]
        answer = Record(self._cli.read(argv), "aws ssm describe-instance-information")
        instances = listed(answer.records("InstanceInformationList"), lambda record: record.text("InstanceId"))
        return frozenset(instances.read)

    def send_command(self, region: str, instance: str, script: str) -> str:
        """Send script to run on the instance through Systems Manager Run Command, and give the command's id."""
        self._started.ssm(instance)
        parameters = {"commands": script.splitlines(), "executionTimeout": [str(SSM_EXECUTION_SECONDS)]}
        argv = [
            "aws",
            "ssm",
            "send-command",
            "--instance-ids",
            instance,
            "--document-name",
            SSM_DOCUMENT,
            "--comment",
            SSM_COMMENT,
            "--timeout-seconds",
            str(SSM_DELIVERY_SECONDS),
            "--parameters",
            json.dumps(parameters),
            "--region",
            region,
        ]
        return Record(self._cli.read(argv), "aws ssm send-command").record("Command").text("CommandId")

    def command_invocation(self, region: str, command: str, instance: str) -> Optional[Invocation]:
        """Read where a sent command stands on the instance; None while it has not reached the instance."""
        argv = ["aws", "ssm", "get-command-invocation", "--command-id", command, "--instance-id", instance]
        answer = self._cli.read_unless([*argv, "--region", region], NOT_DELIVERED)
        if answer is None:
            return None
        record = Record(answer, "aws ssm get-command-invocation")
        status = record.text("Status")
        return Invocation(
            status=status,
            details=record.optional_text("StatusDetails") or status,
            stdout=record.optional_text("StandardOutputContent") or "",
        )

    def maxima(self, region: str, series: Sequence[CloudWatchSeries], window: Window) -> List[Maxima]:
        """Read the Maximum of each period of the window of each CloudWatch series, METRICS_A_CALL series at a time."""
        found: List[Maxima] = []
        for queries in _query_parts(series):
            found += map(_maxima, self._metric_results(region, queries, window))
        return found

    def metric_totals(self, region: str, series: Sequence[CloudWatchSeries], window: Window) -> List[Totals]:
        """Read what each CloudWatch series adds up to over the window, METRICS_A_CALL series at a time."""
        found: List[Totals] = []
        for queries in _query_parts(series):
            try:
                found += map(_metric_totals, self._metric_results(region, queries, window, "--query", METRIC_TOTALS))
            except AssessmentError as error:
                found += [error] * len(queries)
        return found

    def metric_series(self, region: str, namespace: str, metric: str) -> Tuple[CloudWatchSeries, ...]:
        """Read the series of a CloudWatch metric that a region has had data for in the last two weeks."""
        argv = ["aws", "cloudwatch", "list-metrics", "--namespace", namespace, "--metric-name", metric]
        answer = Record(self._cli.read([*argv, "--region", region]), "aws cloudwatch list-metrics")
        return listed(answer.records("Metrics"), _series).read

    def price_products(self, service: str, terms: Sequence[Tuple[str, str]]) -> List[PriceProduct]:
        """Read a service's products of the Price List that match every term, a field and its value."""
        filters = json.dumps([{"Type": "TERM_MATCH", "Field": field, "Value": value} for field, value in terms])
        argv = [
            "aws",
            "pricing",
            "get-products",
            "--service-code",
            service,
            "--format-version",
            "aws_v1",
            "--filters",
            filters,
            "--region",
            PRICE_LIST_REGION,
        ]
        items = Record(self._cli.read(argv, PRICE_LIST_TIMEOUT), "aws pricing get-products").texts("PriceList")
        return [product for product in map(_price_item, items) if product is not None]

    def plan_prices(self, usage_type: str, operation: str) -> List[PriceDimension]:
        """Read a usage type's prices for a year with nothing paid upfront, on the EC2 Instance Savings Plans."""
        argv = ["aws", "savingsplans", "describe-savings-plans-offering-rates", *PLAN_TERM]
        argv += ["--usage-types", usage_type, "--operations", operation, "--region", ACCOUNT_REGION]
        prices: List[PriceDimension] = []
        token: Sequence[str] = ()
        while True:
            page = Record(self._cli.read([*argv, *token]), "aws savingsplans describe-savings-plans-offering-rates")
            rates = listed(page.records("searchResults"), _plan_rate).read
            prices.extend(price for rate in rates for price in rate)
            following = page.optional_text("nextToken")
            if not following:
                return prices
            token = ("--next-token", following)

    def spot_prices(self, region: str, product: str, at: datetime) -> List[SpotPrice]:
        """Read every machine type's spot prices in each zone of a region, for a product and in effect at a time.

        A type with an entry that can't be read has none, since its zones' average could be too low without that one.
        """
        argv = [
            "aws",
            "ec2",
            "describe-spot-price-history",
            "--product-descriptions",
            product,
            "--start-time",
            utc_text(at),
            "--region",
            region,
        ]
        answer = Record(self._cli.read(argv), "aws ec2 describe-spot-price-history")
        history = listed(answer.records("SpotPriceHistory"), _spot_price)
        unknown = {entry.record.known_text("InstanceType") for entry in history.unreadable}
        return [price for price in history.read if price.machine_type not in unknown]

    def cost_rows(
        self, account: str, lines: Mapping[str, Sequence[str]], groups: Sequence[str], days: Window
    ) -> List[AwsCost]:
        """Read what the account's lines of these kinds come to over whole days, in groups of one or two dimensions.

        lines gives the values of each dimension that are read. An organization's management account answers for all
        its accounts, so the account is one of the filters.
        """
        kinds = {"LINKED_ACCOUNT": (account,), **lines}
        terms = [{"Dimensions": {"Key": key, "Values": list(values)}} for key, values in kinds.items()]
        argv = ["aws", "ce", "get-cost-and-usage"]
        argv += ["--time-period", f"Start={days.start:%Y-%m-%d},End={days.end:%Y-%m-%d}", "--granularity", "MONTHLY"]
        argv += ["--metrics", *COST_METRICS, "--filter", json.dumps({"And": terms})]
        argv += ["--group-by", *(f"Type=DIMENSION,Key={group}" for group in groups), "--region", ACCOUNT_REGION]
        costs: List[AwsCost] = []
        token: Sequence[str] = ()
        while True:
            page = Record(self._cli.read([*argv, *token]), "aws ce get-cost-and-usage")
            months = page.records("ResultsByTime")
            costs.extend(_cost(group, len(groups)) for month in months for group in month.records("Groups"))
            following = page.optional_text("NextPageToken")
            if not following:
                return costs
            token = ("--next-page-token", following)

    def addresses(self, region: str) -> List[Record]:
        """Read a region's Elastic IP addresses, as AWS gives them."""
        return self._region_records(region, "Addresses", "ec2", "describe-addresses")

    def balancers(self, region: str) -> List[Record]:
        """Give a region's Application, Network and Gateway Load Balancers as AWS gives them, read once per run."""
        return self._balancers.get(region)

    def classic_balancers(self, region: str) -> List[Record]:
        """Read a region's Classic Load Balancers, as AWS gives them."""
        return self._region_records(region, "LoadBalancerDescriptions", "elb", "describe-load-balancers")

    def nat_gateways(self, region: str) -> List[Record]:
        """Read a region's NAT gateways, as AWS gives them."""
        return self._region_records(region, "NatGateways", "ec2", "describe-nat-gateways")

    def route_tables(self, region: str) -> List[Record]:
        """Read a region's route tables, as AWS gives them."""
        return self._region_records(region, "RouteTables", "ec2", "describe-route-tables")

    def vpn_connections(self, region: str) -> List[Record]:
        """Read VPN_FIELDS of each of a region's Site-to-Site VPN connections."""
        return self._region_records(region, "VpnConnections", "ec2", "describe-vpn-connections", "--query", VPN_FIELDS)

    def capacity_reservations(self, region: str) -> List[Record]:
        """Read a region's capacity reservations, as AWS gives them."""
        return self._region_records(region, "CapacityReservations", "ec2", "describe-capacity-reservations")

    def app_balancers(self, region: str) -> Listed[AppBalancer]:
        """Read the Application Load Balancers of a region."""
        records = (each for each in self.balancers(region) if each.known_text("Type") == "application")
        return listed(records, _app_balancer)

    def balancer_tags(self, region: str, balancers: Sequence[str]) -> Dict[str, Mapping[str, str]]:
        """Read the tags of load balancers, by their ARN: those that can be read."""
        tags: Dict[str, Mapping[str, str]] = {}
        for arns in parts(balancers, TAGS_AT_ONCE):
            argv = ("elbv2", "describe-tags", "--resource-arns", *arns)
            records = self._region_records(region, "TagDescriptions", *argv)
            tags.update(listed(records, lambda record: (record.text("ResourceArn"), _tags(record) or {})).read)
        return tags

    def balancer_limits(self, region: str) -> Dict[str, int]:
        """Read the account's Elastic Load Balancing quotas in a region, by name."""
        limits = self._region_records(region, "Limits", "elbv2", "describe-account-limits")
        return dict(listed(limits, lambda limit: (limit.text("Name"), int(limit.decimal("Max")))).read)

    def balancer_firewall(self, region: str, balancer: str) -> Optional[str]:
        """Name the web ACL that guards a load balancer; None when none does."""
        argv = ["aws", "wafv2", "get-web-acl-for-resource", "--resource-arn", balancer, "--query", "{acl: WebACL.ARN}"]
        # aws prints nothing for an empty answer, so the query makes it one with a field.
        answer = self._cli.read([*argv, "--region", region])
        return Record(answer, "aws wafv2 get-web-acl-for-resource").optional_text("acl")

    def balancer_target_groups(self, region: str) -> Dict[str, Tuple[str, ...]]:
        """Read the target groups of each load balancer of a region, by its ARN."""
        groups: Dict[str, Tuple[str, ...]] = {}
        for record in self._region_records(region, "TargetGroups", "elbv2", "describe-target-groups"):
            for balancer in record.optional_texts("LoadBalancerArns") or ():
                groups[balancer] = (*groups.get(balancer, ()), record.text("TargetGroupArn"))
        return groups

    def target_count(self, region: str, group: str) -> int:
        """Count the targets registered with a target group."""
        argv = ("elbv2", "describe-target-health", "--target-group-arn", group)
        return len(self._region_records(region, "TargetHealthDescriptions", *argv))

    def app_listeners(self, region: str, balancer: str) -> Tuple[AppListener, ...]:
        """Read the listeners of an Application Load Balancer."""
        argv = ("elbv2", "describe-listeners", "--load-balancer-arn", balancer)
        return tuple(_app_listener(record) for record in self._region_records(region, "Listeners", *argv))

    def listener_rules(self, region: str, listener: str) -> Tuple[ListenerRule, ...]:
        """Read a listener's rules in the order they are tried, without its default one."""
        records = self._region_records(region, "Rules", "elbv2", "describe-rules", "--listener-arn", listener)
        rules = [record for record in records if not record.flag("IsDefault")]
        return tuple(_listener_rule(record) for record in sorted(rules, key=lambda each: each.decimal("Priority")))

    def listener_certificates(self, region: str, listener: str) -> FrozenSet[str]:
        """Read the certificates of an HTTPS listener, its default one with them."""
        argv = ("elbv2", "describe-listener-certificates", "--listener-arn", listener)
        certificates = self._region_records(region, "Certificates", *argv)
        return frozenset(certificate.text("CertificateArn") for certificate in certificates)

    def security_groups(self, region: str) -> Dict[str, SecurityGroup]:
        """Read the security groups of a region, by their id: those that can be read."""
        records = self._region_records(region, "SecurityGroups", "ec2", "describe-security-groups")
        return dict(listed(records, lambda record: (record.text("GroupId"), _security_group(record))).read)

    def _read_balancers(self, region: str) -> List[Record]:
        """Read a region's Application, Network and Gateway Load Balancers."""
        return self._region_records(region, "LoadBalancers", "elbv2", "describe-load-balancers")

    def _metric_results(self, region: str, queries: Sequence[str], window: Window, *options: str) -> List[List[Record]]:
        """Ask queries in one call, and give each one's results: one for each page that holds some of its periods."""
        argv = ["aws", "cloudwatch", "get-metric-data", "--start-time", utc_text(window.start)]
        argv += ["--end-time", utc_text(window.end), "--metric-data-queries", f"[{','.join(queries)}]"]
        answer = Record(self._cli.read([*argv, *options, "--region", region]), "aws cloudwatch get-metric-data")
        results: Dict[str, List[Record]] = {}
        for result in answer.records("MetricDataResults"):
            results.setdefault(result.known_text("Id"), []).append(result)
        return [results.get(f"m{index}", []) for index in range(len(queries))]

    def _region_records(self, region: str, key: str, *command: str) -> List[Record]:
        """Read the records that key holds in the answer of an aws command in a region."""
        answer = self._cli.read(["aws", *command, "--region", region])
        return Record(answer, f"aws {command[0]} {command[1]}").records(key)

    def _read_cluster_names(self, region: str) -> Tuple[str, ...]:
        """Read the names of a region's EKS clusters."""
        answer = self._cli.read(["aws", "eks", "list-clusters", "--region", region])
        return tuple(sorted(Record(answer, "aws eks list-clusters").texts("clusters")))

    def _read_instances(self, region: str) -> Listed[Ec2Instance]:
        """Read the instances of a region that hold their volumes: pending, running, stopping or stopped."""
        return self._describe_instances(region, ["--filters", LIVE_STATES])

    def _describe_instances(self, region: str, which: Sequence[str]) -> Listed[Ec2Instance]:
        """Read those of a region's instances that which asks for."""
        answer = self._cli.read(["aws", "ec2", "describe-instances", *which, "--region", region])
        reservations = Record(answer, "aws ec2 describe-instances").records("Reservations")
        lists = listed(reservations, lambda reservation: reservation.records("Instances"))
        found = listed((record for records in lists.read for record in records), _instance)
        return Listed(found.read, (*lists.unreadable, *found.unreadable))

    def _describe_groups(self, region: str) -> List[Record]:
        """Read a region's Auto Scaling groups."""
        answer = self._cli.read(["aws", "autoscaling", "describe-auto-scaling-groups", "--region", region])
        return Record(answer, "aws autoscaling describe-auto-scaling-groups").records("AutoScalingGroups")

    def _read_volumes(self, region: str) -> Listed[EbsVolume]:
        """Read the EBS volumes of a region."""
        return self._describe_volumes(region, [])

    def _describe_volumes(self, region: str, which: Sequence[str]) -> Listed[EbsVolume]:
        """Read those of a region's volumes that which asks for; all of them when it asks for none."""
        answer = self._cli.read(["aws", "ec2", "describe-volumes", *which, "--region", region])
        return listed(Record(answer, "aws ec2 describe-volumes").records("Volumes"), _volume)

    def _read_instance_types(self, region: str) -> Dict[str, InstanceType]:
        """Read every instance type of a region."""
        answer = self._cli.read(["aws", "ec2", "describe-instance-types", "--region", region], INSTANCE_TYPES_TIMEOUT)
        types = listed(Record(answer, "aws ec2 describe-instance-types").records("InstanceTypes"), _instance_type)
        return {kind.name: kind for kind in types.read}

    def _read_type_zones(self, region: str) -> Dict[str, Tuple[str, ...]]:
        """Read which zones of a region offer each instance type."""
        argv = ["aws", "ec2", "describe-instance-type-offerings", "--location-type", "availability-zone"]
        answer = self._cli.read([*argv, "--region", region], INSTANCE_TYPES_TIMEOUT)
        offers = Record(answer, "aws ec2 describe-instance-type-offerings").records("InstanceTypeOfferings")
        zones: Dict[str, List[str]] = {}
        for kind, zone in listed(offers, _offering).read:
            zones.setdefault(kind, []).append(zone)
        return {kind: tuple(sorted(found)) for kind, found in zones.items()}

    def _read_cluster_versions(self, region: str) -> Dict[str, str]:
        """Read the support each Kubernetes version that EKS offers in a region has."""
        answer = self._cli.read(["aws", "eks", "describe-cluster-versions", "--region", region])
        found = listed(Record(answer, "aws eks describe-cluster-versions").records("clusterVersions"), _cluster_version)
        return dict(found.read)


def _member(record: Record) -> Tuple[str, str]:
    """Read one instance of an Auto Scaling group: its id and its lifecycle state."""
    return record.text("InstanceId"), record.text("LifecycleState")


def _cluster_version(record: Record) -> Tuple[str, str]:
    """Read one version of aws eks describe-cluster-versions: its number and its support."""
    return record.text("clusterVersion"), record.text("versionStatus")


def _query_parts(series: Sequence[CloudWatchSeries]) -> List[List[str]]:
    """Write each series' query, in parts of at most METRICS_A_CALL queries and QUERIES_LENGTH characters."""
    calls: List[List[str]] = []
    length = 0
    for one in series:
        if not calls or len(calls[-1]) == METRICS_A_CALL or length > QUERIES_LENGTH:
            calls.append([])
            length = 0
        calls[-1].append(_query(len(calls[-1]), one))
        length += len(calls[-1][-1])
    return calls


def _query(index: int, series: CloudWatchSeries) -> str:
    """Write the query of one series, with its id in the call."""
    metric = {
        "Namespace": series.namespace,
        "MetricName": series.metric,
        "Dimensions": [{"Name": name, "Value": value} for name, value in series.dimensions],
    }
    stat = {"Metric": metric, "Period": series.period, "Stat": series.stat}
    return json.dumps({"Id": f"m{index}", "MetricStat": stat}, separators=(",", ":"))


def _maxima(results: Sequence[Record]) -> Maxima:
    """Read the figures of one series' results."""
    hours: Dict[str, float] = {}
    try:
        for result in _series_read(results):
            hours.update(zip(result.texts("Timestamps"), result.numbers("Values")))
    except AssessmentError as error:
        return error
    return hours


def _metric_totals(results: Sequence[Record]) -> Totals:
    """Add up one series' results."""
    try:
        read = _series_read(results)
        return MetricTotals(
            periods=sum(result.integer("Periods") for result in read),
            sum=sum(result.number("Sum") for result in read),
            least=min((result.number("Least") for result in read if result.integer("Periods")), default=0.0),
        )
    except AssessmentError as error:
        return error


def _series_read(results: Sequence[Record]) -> Sequence[Record]:
    """Give one series' results, unless CloudWatch couldn't read it: with no result, it wasn't read either."""
    for result in results:
        status = result.text("StatusCode")
        if status in SERIES_FAILED:
            raise CommandFailed(f"CloudWatch gave no figures ({status})")
    if not results:
        raise CommandFailed("CloudWatch gave no figures")
    return results


def _series(record: Record) -> CloudWatchSeries:
    """Read one series of aws cloudwatch list-metrics."""
    dimensions = tuple((item.text("Name"), item.text("Value")) for item in record.records("Dimensions"))
    return CloudWatchSeries(record.text("Namespace"), record.text("MetricName"), dimensions)


def _instance(record: Record) -> Ec2Instance:
    """Read one instance of aws ec2 describe-instances."""
    volumes = [_attached_volume(mapping) for mapping in record.any_records("BlockDeviceMappings")]
    return Ec2Instance(
        id=record.text("InstanceId"),
        instance_type=record.text("InstanceType"),
        state=record.record("State").text("Name"),
        platform=record.optional_text("Platform"),
        tags=_tags(record),
        lifecycle=record.optional_text("InstanceLifecycle"),
        root_device=record.optional_text("RootDeviceName"),
        volumes=tuple(volume for volume in volumes if volume is not None),
        interfaces=len(record.records("NetworkInterfaces")),
        facts=_instance_facts(record),
    )


def _instance_facts(record: Record) -> InstanceFacts:
    """Read how an instance is bought and what it may become."""
    placement, options = record.optional_record("Placement"), record.optional_record("CpuOptions")
    interfaces = record.any_records("NetworkInterfaces")
    return InstanceFacts(
        launched=_text(record, "LaunchTime"),
        operation=_text(record, "UsageOperation"),
        zone=_text(placement, "AvailabilityZone"),
        outpost=_text(record, "OutpostArn"),
        tenancy=_text(placement, "Tenancy"),
        placement_group=_text(placement, "GroupName"),
        reservation=_text(record, "CapacityReservationId"),
        hibernation=_says(record.optional_record("HibernationOptions"), "Configured"),
        enclave=_says(record.optional_record("EnclaveOptions"), "Enabled"),
        managed=_says(record.optional_record("Operator"), "Managed"),
        ena=_says(record, "EnaSupport"),
        boot_mode=_text(record, "CurrentInstanceBootMode"),
        root_on_host=_text(record, "RootDeviceType") == "instance-store",
        limited_image=_limited_image(record),
        processor_feature=any(_text(options, feature) == "enabled" for feature in PROCESSOR_FEATURES),
        network_feature=any(_network_feature(interface) for interface in interfaces),
        tpm=_text(record, "TpmSupport") != "",
        addresses=max((_addresses(interface) for interface in interfaces), default=0),
        profile=_text(record.optional_record("IamInstanceProfile"), "Arn"),
    )


def _limited_image(record: Record) -> bool:
    """Tell whether an instance's image is one that not every type takes."""
    sold = any(_text(code, "ProductCodeType") == "marketplace" for code in record.any_records("ProductCodes"))
    return sold or _text(record, "Architecture") == "i386" or _text(record, "VirtualizationType") == "paravirtual"


def _network_feature(interface: Record) -> bool:
    """Tell whether an instance's network interface is of a special kind, or has ENA Express on."""
    attachment = interface.optional_record("Attachment")
    express = None if attachment is None else attachment.optional_record("EnaSrdSpecification")
    return _text(interface, "InterfaceType") not in ("", "interface") or _says(express, "EnaSrdEnabled")


def _addresses(interface: Record) -> int:
    """Count the addresses and blocks of them of a network interface, of IPv4 or of IPv6, whichever it has more of."""
    return max(sum(len(interface.any_records(key)) for key in keys) for keys in ADDRESSES)


def _tags(record: Record) -> Optional[Dict[str, str]]:
    """Read a thing's tags; None when it has none."""
    tags = record.optional_records("Tags")
    return None if tags is None else {tag.text("Key"): tag.optional_text("Value") or "" for tag in tags}


def _text(record: Optional[Record], key: str) -> str:
    """Read a text that AWS may leave out, as ""."""
    return "" if record is None else record.optional_text(key) or ""


def _says(record: Optional[Record], key: str) -> bool:
    """Read a true or false that AWS may leave out, as false."""
    return record is not None and record.optional_flag(key) is True


def _attached_volume(record: Record) -> Optional[AttachedVolume]:
    """Read one block device mapping of an instance; None for one that maps no EBS volume."""
    ebs = record.optional_record("Ebs")
    volume = None if ebs is None else ebs.optional_text("VolumeId")
    if ebs is None or volume is None:
        return None
    return AttachedVolume(record.text("DeviceName"), volume, _text(ebs, "AttachTime"))


def _volume(record: Record) -> EbsVolume:
    """Read one volume of aws ec2 describe-volumes."""
    return EbsVolume(
        id=record.text("VolumeId"),
        volume_type=record.text("VolumeType"),
        size_gib=record.integer("Size"),
        iops=record.optional_integer("Iops"),
        throughput=record.optional_integer("Throughput"),
        multi_attach=record.flag("MultiAttachEnabled"),
        zone=_text(record, "AvailabilityZone"),
        outpost=_text(record, "OutpostArn"),
        state=_text(record, "State"),
        created=_text(record, "CreateTime"),
        tags=_tags(record) or {},
        managed=_says(record.optional_record("Operator"), "Managed"),
        holders=tuple(
            VolumeHolder(_text(held, "InstanceId"), _says(held, "DeleteOnTermination"))
            for held in record.any_records("Attachments")
        ),
    )


def _auto_scaling_group(record: Record) -> AutoScalingGroup:
    """Read one group of aws autoscaling describe-auto-scaling-groups."""
    return AutoScalingGroup(
        name=record.text("AutoScalingGroupName"),
        least=record.integer("MinSize"),
        most=record.integer("MaxSize"),
        mixed=record.optional_record("MixedInstancesPolicy") is not None,
    )


def _instance_type(record: Record) -> InstanceType:
    """Read one type of aws ec2 describe-instance-types."""
    ebs = record.record("EbsInfo")
    optimized = ebs.optional_record("EbsOptimizedInfo")
    storage = record.optional_record("InstanceStorageInfo")
    network = record.record("NetworkInfo")
    gpus = record.optional_record("GpuInfo")
    cards = {card.integer("NetworkCardIndex"): card for card in network.records("NetworkCards")}
    default_card = cards.get(network.integer("DefaultNetworkCardIndex"))
    if default_card is None:
        raise UnexpectedResponse(f"unexpected answer: {network.path} lists no default network card")
    return InstanceType(
        name=record.text("InstanceType"),
        vcpus=record.record("VCpuInfo").integer("DefaultVCpus"),
        memory_mib=record.record("MemoryInfo").integer("SizeInMiB"),
        architectures=tuple(record.record("ProcessorInfo").texts("SupportedArchitectures")),
        burstable=record.flag("BurstablePerformanceSupported"),
        gpu=gpus is not None,
        hvm="hvm" in record.texts("SupportedVirtualizationTypes"),
        max_attachments=ebs.optional_integer("MaximumEbsAttachments"),
        attachment_limit=ebs.optional_text("AttachmentLimitType"),
        ebs_nvme=ebs.text("NvmeSupport"),
        baseline_iops=None if optimized is None else optimized.integer("BaselineIops"),
        baseline_mbps=None if optimized is None else optimized.number("BaselineThroughputInMBps"),
        store_disks=0 if storage is None else sum(disk.integer("Count") for disk in storage.records("Disks")),
        store_nvme=None if storage is None else storage.text("NvmeSupport"),
        max_interfaces=default_card.integer("MaximumNetworkInterfaces"),
        ipv4_per_interface=network.integer("Ipv4AddressesPerInterface"),
        facts=_type_facts(record, network, optimized),
        gpus=None if gpus is None else _whole_gpus(gpus),
    )


def _whole_gpus(info: Record) -> Optional[Gpus]:
    """Read the GPUs a type has whole; None for parts of one, for GPUs of two kinds, and where a detail is missing."""
    devices = info.any_records("Gpus")
    if len(devices) != 1:
        return None
    memory = devices[0].optional_record("MemoryInfo")
    size = None if memory is None else memory.optional_integer("SizeInMiB")
    maker, name, number = (
        _text(devices[0], "Manufacturer"),
        _text(devices[0], "Name"),
        devices[0].optional_integer("Count"),
    )
    whole = devices[0].optional_number("GpuPartitionSize") in (None, WHOLE)
    return Gpus(maker, name, size, number) if maker and name and size and number and whole else None


def _type_facts(record: Record, network: Record, optimized: Optional[Record]) -> TypeFacts:
    """Read what says which instances a type may hold."""
    cards = network.records("NetworkCards")
    listed_under = [(record.optional_record(key), devices) for key, devices in ACCELERATORS]
    devices = [device for info, key in listed_under if info is not None for device in info.any_records(key)]
    return TypeFacts(
        current=_says(record, "CurrentGeneration"),
        clock_ghz=record.record("ProcessorInfo").optional_number("SustainedClockSpeedInGhz"),
        threads=record.record("VCpuInfo").optional_integer("DefaultThreadsPerCore"),
        hypervisor=_text(record, "Hypervisor"),
        boot_modes=tuple(record.optional_texts("SupportedBootModes") or ()),
        ena=_text(network, "EnaSupport") in ("supported", "required"),
        tpm=_text(record, "NitroTpmSupport") == "supported",
        network_gbps=sum(card.optional_number("BaselineBandwidthInGbps") or 0.0 for card in cards),
        network_burst_gbps=sum(card.optional_number("PeakBandwidthInGbps") or 0.0 for card in cards),
        burst_iops=None if optimized is None else optimized.optional_integer("MaximumIops"),
        burst_mbps=None if optimized is None else optimized.optional_number("MaximumThroughputInMBps"),
        accelerators=", ".join(f"{each.optional_integer('Count')} x {_text(each, 'Name')}" for each in devices),
    )


def _offering(record: Record) -> Tuple[str, str]:
    """Read one offering of aws ec2 describe-instance-type-offerings: an instance type and a zone that offers it."""
    return record.text("InstanceType"), record.text("Location")


def _cost(group: Record, dimensions: int) -> AwsCost:
    """Read one group of aws ce get-cost-and-usage, which is named by its value of each dimension."""
    keys = tuple(group.texts("Keys"))
    if len(keys) != dimensions:
        raise UnexpectedResponse(f"unexpected answer: {group.path}.Keys is not one value for each dimension")
    metrics = group.record("Metrics")
    paid, used = (metrics.record(metric) for metric in COST_METRICS)
    return AwsCost(
        keys=keys,
        quantity=used.decimal("Amount"),
        unit=used.text("Unit"),
        paid=paid.decimal("Amount"),
    )


def _spot_price(record: Record) -> SpotPrice:
    """Read one entry of aws ec2 describe-spot-price-history."""
    return SpotPrice(
        machine_type=record.text("InstanceType"),
        zone=record.text("AvailabilityZone"),
        price=record.decimal("SpotPrice"),
        stamp=record.text("Timestamp"),
    )


def _price_item(text: str) -> Optional[PriceProduct]:
    """Read one item of the Price List, a text that holds a product; None for one that can't be read whole."""
    try:
        return _product(Record(parse_json(text, "aws pricing get-products"), "a Price List product"))
    except UnexpectedResponse:
        return None


def _product(record: Record) -> PriceProduct:
    """Read one Price List product and its prices; a product sold only on other terms has none.

    A reserved term that can't be read leaves out only itself.
    """
    terms = record.record("terms")
    on_demand = [_dimensions(term) for term in terms.optional_keyed_records("OnDemand") or ()]
    reserved = listed(terms.optional_keyed_records("Reserved") or (), _one_year).read
    return PriceProduct(
        attributes=record.record("product").text_map("attributes"),
        on_demand=tuple(price for prices in on_demand for price in prices),
        one_year=tuple(price for prices in reserved for price in prices),
    )


def _one_year(term: Record) -> Tuple[PriceDimension, ...]:
    """Read a reserved term's prices; a term that isn't for a year with nothing paid upfront has none here."""
    return _dimensions(term) if term.text_map("termAttributes") == ONE_YEAR_TERM else ()


def _plan_rate(rate: Record) -> Tuple[PriceDimension, ...]:
    """Read a Savings Plan's price; a plan that isn't for a year, or isn't sold in US dollars, has none here."""
    plan = rate.record("savingsPlanOffering")
    if plan.number("durationSeconds") != YEAR_SECONDS or plan.text("currency") != "USD":
        return ()
    return (PriceDimension(usd=rate.decimal("rate"), unit=rate.text("unit")),)


def _dimensions(term: Record) -> Tuple[PriceDimension, ...]:
    """Read the prices of a Price List term."""
    return tuple(_dimension(dimension) for dimension in term.keyed_records("priceDimensions"))


def _dimension(record: Record) -> PriceDimension:
    """Read one price of a Price List term."""
    return PriceDimension(usd=record.record("pricePerUnit").decimal("USD"), unit=record.text("unit"))


def _app_balancer(record: Record) -> AppBalancer:
    """Read one Application Load Balancer of aws elbv2 describe-load-balancers."""
    zones = record.records("AvailabilityZones")
    return AppBalancer(
        arn=record.text("LoadBalancerArn"),
        state=record.record("State").text("Code"),
        scheme=record.text("Scheme"),
        vpc=record.text("VpcId"),
        addresses=record.text("IpAddressType"),
        sites=frozenset(zone.optional_text("OutpostId") or zone.text("ZoneName")[:-1] for zone in zones),
        security_groups=frozenset(record.optional_texts("SecurityGroups") or ()),
        created=record.text("CreatedTime"),
    )


def _app_listener(record: Record) -> AppListener:
    """Read one listener of aws elbv2 describe-listeners."""
    return AppListener(
        arn=record.text("ListenerArn"),
        port=record.integer("Port"),
        protocol=record.text("Protocol"),
        client_tls=_client_tls(record.optional_record("MutualAuthentication")),
        default=_actions(record.records("DefaultActions")),
    )


def _client_tls(client: Optional[Record]) -> Tuple[str, ...]:
    """Read how a listener checks its clients' certificates: nothing for one that doesn't."""
    mode = None if client is None else client.optional_text("Mode")
    if client is None or mode is None or mode == "off":
        return ()
    ignores = client.optional_flag("IgnoreClientCertificateExpiry") or False
    return mode, client.optional_text("TrustStoreArn") or "", str(ignores)


def _listener_rule(record: Record) -> ListenerRule:
    """Read one rule of aws elbv2 describe-rules."""
    conditions = tuple(_condition(condition) for condition in record.records("Conditions"))
    return ListenerRule(conditions, _actions(record.records("Actions")))


def _condition(record: Record) -> RuleCondition:
    """Read one condition of a rule: the values of one on hosts or paths."""
    configs = (record.optional_record(key) for key in ("HostHeaderConfig", "PathPatternConfig"))
    values = [text for config in configs if config is not None for text in config.optional_texts("Values") or ()]
    return RuleCondition(record.text("Field"), tuple(values))


def _actions(records: Sequence[Record]) -> Tuple[ListenerAction, ...]:
    """Read the actions of a listener or a rule."""
    return tuple(ListenerAction(record.text("Type"), _answer(record)) for record in records)


def _answer(record: Record) -> Tuple[str, ...]:
    """Read what an action answers a request with itself: nothing for one that answers with neither of these."""
    for key, fields in (
        ("RedirectConfig", ("Protocol", "Port", "Host", "Path", "Query", "StatusCode")),
        ("FixedResponseConfig", ("StatusCode", "MessageBody")),
    ):
        config = record.optional_record(key)
        if config is not None:
            return tuple(config.optional_text(field) or "" for field in fields)
    return ()


def _security_group(record: Record) -> SecurityGroup:
    """Read one security group of aws ec2 describe-security-groups."""
    inbound = tuple(_inbound(rule) for rule in record.records("IpPermissions"))
    return SecurityGroup(_tags(record) or {}, inbound)


def _inbound(record: Record) -> InboundRule:
    """Read one inbound rule of a security group."""
    lists = (
        ("IpRanges", "CidrIp"),
        ("Ipv6Ranges", "CidrIpv6"),
        ("PrefixListIds", "PrefixListId"),
        ("UserIdGroupPairs", "GroupId"),
    )
    sources = frozenset(each.text(name) for key, name in lists for each in record.any_records(key))
    # A rule for every protocol names no ports: it lets every port in.
    first, last = record.optional_integer("FromPort"), record.optional_integer("ToPort")
    return InboundRule(record.text("IpProtocol"), first or 0, LAST_PORT if last is None else last, sources)
