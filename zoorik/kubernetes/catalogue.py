"""The machine types a region offers a subscription or account, as step 4 compares them.

Azure's come from the Compute SKUs of the subscription and region, AWS's from the region's instance types and the
zones that offer each. A type keeps what the candidate filters and the allocatable model need: its vCPUs and nominal
memory, its CPU architecture, whether it bursts or has GPUs, the zones it is offered in, the nodes it can't be, the
disks it takes, its CSI driver's attach slots and, on Azure, the room it has for an OS disk of its own and, on AWS,
whether it has instance store and what the VPC CNI's max pods follow.
"""

from dataclasses import dataclass
from typing import Dict, FrozenSet, Iterable, Mapping, Optional, Protocol, Sequence, Set

from zoorik.cloud.aws import NITRO_ATTACHMENTS, AwsCli, InstanceType
from zoorik.cloud.azure import AzureCli, ComputeSku
from zoorik.format import MIB_PER_GIB
from zoorik.kubectl.objects import PersistentVolume

AZURE_DISK = "disk.csi.azure.com"
EBS = "ebs.csi.aws.com"
# The kinds of Azure disk that not every size takes.
PREMIUM = "premium disks"
ULTRA = "Ultra Disk"
# The Azure disk tiers that need a size with PremiumIO, as a volume names them in lowercase; Ultra Disk needs more.
PREMIUM_TIERS = frozenset({"premium_lrs", "premium_zrs", "premiumv2_lrs", "ultrassd_lrs"})
ULTRA_TIER = "ultrassd_lrs"
# The kubernetes.io/arch value of each cloud's CPU architecture name; a type of any other architecture is left out.
AZURE_ARCHITECTURES = {"x64": "amd64", "Arm64": "arm64"}
AWS_ARCHITECTURES = {"x86_64": "amd64", "arm64": "arm64"}
# How a driver's slots are counted, which says what each node holds back from them: an Azure node holds back the
# same slots on every size; an EBS slot on a Nitro type without a dedicated limit is shared with network interfaces.
DATA_DISKS = "data disks"
SHARED = "shared with network interfaces"
OWN = "its own"
# The EBS CSI driver's slots on an older (Xen) type, whatever limit AWS lists for it.
XEN_SLOTS = 39
# EBS volumes are NVMe devices on Nitro types only.
NVME_REQUIRED = "required"
UNSUPPORTED = "unsupported"
DEDICATED = "dedicated"
# Prefix delegation gives each address slot of an interface 16 addresses.
PREFIX_ADDRESSES = 16
# The pods of a machine that take no address: the VPC CNI's and kube-proxy.
HOST_PODS = 2
# The resources a machine's GPUs are to pods.
GPU_RESOURCES = ("nvidia.com/gpu", "amd.com/gpu")
# The nodes that a type may lack something to be: any, one on spot, one that node auto-provisioning makes, one of EKS
# Auto Mode.
NODE = "node"
SPOT_NODE = "node on spot"
PROVISIONED_NODE = "node that node auto-provisioning makes"
AUTO_MODE_NODE = "node of EKS Auto Mode"
# AKS refuses a node size below 2 vCPUs and 4 GiB.
AKS_MIN_VCPUS = 2
AKS_MIN_MEMORY_MIB = 4096
# Sizes that node auto-provisioning makes no machine of, besides the constrained ones.
ISOLATED_SIZES = ("standard_e64i_v3", "standard_e64is_v3")
# The arm64 family EKS's machine images don't run on.
FIRST_GRAVITON = "a1"
# EKS Auto Mode makes machines of these families, of more than one vCPU and of none of the smallest sizes. Those that
# burst or have an accelerator aren't listed here.
AUTO_MODE_FAMILIES = frozenset(
    (
        *("c9g", "c9gd", "c8a", "c8g", "c8gb", "c8gd", "c8gn", "c8i", "c8i-flex", "c8ib", "c8id", "c8in", "c8ine"),
        *("c7a", "c7g", "c7gd", "c7gn", "c7i", "c7i-flex", "c6a", "c6g", "c6gd", "c6gn", "c6i", "c6id", "c6in"),
        *("c5", "c5a", "c5ad", "c5d", "c5n", "c4"),
        *("m9g", "m9gd", "m8a", "m8azn", "m8g", "m8gb", "m8gd", "m8gn", "m8i", "m8i-flex", "m8id", "m8idb", "m8idn"),
        *("m8in", "m8ine", "m7a", "m7g", "m7gd", "m7i", "m7i-flex", "m6a", "m6g", "m6gd", "m6i", "m6id", "m6idn"),
        *("m6in", "m5", "m5a", "m5ad", "m5d", "m5dn", "m5n", "m5zn", "m4"),
        *("r9g", "r9gd", "r8a", "r8g", "r8gb", "r8gd", "r8gn", "r8i", "r8i-flex", "r8ib", "r8id", "r8in"),
        *("r7a", "r7g", "r7gd", "r7i", "r7iz", "r6a", "r6g", "r6gd", "r6i", "r6id", "r6idn", "r6in"),
        *("r5", "r5a", "r5ad", "r5b", "r5d", "r5dn", "r5n", "r4", "r3"),
        *("z1d", "x8aedz", "x8g", "x8i", "x2gd", "x2idn", "x2iedn", "x2iezn", "hpc8a", "hpc7g"),
        *("i8g", "i8ge", "i7i", "i7ie", "i4g", "is4gen", "im4gn", "i4i", "i3", "i3en", "d3", "d3en"),
    )
)
AUTO_MODE_MIN_VCPUS = 2
SMALLEST_SIZES = ("nano", "micro", "small")


@dataclass(frozen=True)
class Slots:
    """A CSI driver's attach slots on a type, before what each node holds back, and how the driver counts them."""

    kind: str
    count: int


@dataclass(frozen=True)
class EniPods:
    """What the VPC CNI's max pods follow on an AWS type: its interfaces, and the addresses each has for pods."""

    interfaces: int
    addresses: int

    def figure(self, unused: int, apart: int) -> int:
        """Give the max pods with some of the interfaces unused, and some pods set apart."""
        return (self.interfaces - unused) * self.addresses + HOST_PODS - apart

    @property
    def prefix(self) -> int:
        """Give the max pods with prefix delegation."""
        return self.interfaces * self.addresses * PREFIX_ADDRESSES + HOST_PODS


@dataclass(frozen=True)
class MachineType:
    """A machine type a region offers: its size, its kind, and where and with which disks the account may run it."""

    name: str
    vcpus: int
    # Its nominal memory, as the cloud lists it.
    memory_mib: int
    # As the kubernetes.io/arch label names it.
    architecture: str
    burstable: bool
    gpu: bool
    # The zones it is offered in, as the topology.kubernetes.io/zone label names them.
    zones: FrozenSet[str]
    # Offered in the region outside its zones, to a machine in no zone.
    regional: bool
    # It takes Premium SSD, Premium SSD v2 and Ultra Disk.
    premium_io: bool
    # The zones where it takes Ultra Disk, and whether it does outside its zones.
    ultra_zones: FrozenSet[str]
    ultra_regional: bool
    # By CSI driver.
    attach: Mapping[str, Slots]
    # The largest OS disk it has room for on its local storage, in GB; 0 on AWS.
    os_disk_gb: int
    # It has instance store, which its nodes' ephemeral storage may be; False on Azure.
    store: bool
    # None on Azure, where the pool's nodes show it.
    pods: Optional[EniPods]
    # The nodes it can't be.
    lacks: FrozenSet[str]

    @property
    def gives(self) -> FrozenSet[str]:
        """Name the kinds of Azure disk a machine of it takes as it comes; Ultra Disk is a pool's setting."""
        return frozenset({PREMIUM} if self.premium_io else ())


def disk_needs(volumes: Iterable[PersistentVolume]) -> FrozenSet[str]:
    """Name the kinds of Azure disk among volumes that not every size takes.

    An in-tree azureDisk names no tier, so it counts as a premium disk.
    """
    needs: Set[str] = set()
    for volume in volumes:
        if volume.driver == AZURE_DISK:
            tier = "" if volume.tier is None else volume.tier.lower()
            if volume.in_tree or tier in PREMIUM_TIERS:
                needs.add(PREMIUM)
            if tier == ULTRA_TIER:
                needs.add(ULTRA)
    return frozenset(needs)


class MachineCatalogue(Protocol):
    """A cloud's machine types, region by region."""

    def types(self, account: str, region: str) -> Mapping[str, MachineType]:
        """Give the machine types the region offers the subscription or account, by name in lowercase."""


class AzureCatalogue:
    """Azure's VM sizes, from the Compute SKUs of each subscription and region."""

    def __init__(self, cli: AzureCli) -> None:
        """Read the Compute SKUs through cli."""
        self._cli = cli

    def types(self, account: str, region: str) -> Mapping[str, MachineType]:
        """Give the VM sizes the subscription may use in the region; a size that doesn't list its size is left out."""
        sizes = self._cli.compute_skus(account, region).vm_sizes
        found: Dict[str, MachineType] = {}
        for key, sku in sizes.items():
            kind = azure_type(region, sku)
            if kind is not None:
                found[key] = kind
        return found


def azure_zone(region: str, zone: str) -> str:
    """Give an Azure zone as an AKS node's zone label names it, such as westeurope-1."""
    return f"{region}-{zone}"


def azure_type(region: str, sku: ComputeSku) -> Optional[MachineType]:
    """Give a VM size as step 4 compares it; None when its SKU lacks its vCPUs, memory or a known architecture."""
    vcpus, memory = sku.vcpus, sku.memory_gb
    architecture = None if sku.architecture is None else AZURE_ARCHITECTURES.get(sku.architecture)
    if vcpus is None or memory is None or architecture is None:
        return None
    disks, memory_mib = sku.max_data_disks, int(memory * MIB_PER_GIB)
    return MachineType(
        name=sku.name,
        vcpus=vcpus,
        memory_mib=memory_mib,
        architecture=architecture,
        burstable=sku.burstable,
        gpu=sku.gpu,
        zones=frozenset(azure_zone(region, zone) for zone in sku.zones),
        regional=sku.offered,
        premium_io=sku.premium_io is True,
        ultra_zones=frozenset(azure_zone(region, zone) for zone in sku.ultra_ssd_zones),
        ultra_regional=sku.ultra_ssd,
        attach={} if disks is None else {AZURE_DISK: Slots(DATA_DISKS, disks)},
        os_disk_gb=sku.local_os_disk_gb,
        store=False,
        pods=None,
        lacks=azure_lacks(sku, vcpus, memory_mib),
    )


def azure_lacks(sku: ComputeSku, vcpus: int, memory_mib: int) -> FrozenSet[str]:
    """Name the nodes a VM size can't be.

    AKS takes no size below its minimum, none without encryption at host for a pool that has it on, and no confidential
    one for a pool with FIPS or Trusted Launch. The run doesn't read those settings, so such a size is no node. Some
    sizes have a Spot price and no Spot machines. Node auto-provisioning makes no constrained or isolated size.
    """
    lacks: Set[str] = set()
    small = vcpus < AKS_MIN_VCPUS or memory_mib < AKS_MIN_MEMORY_MIB
    if small or sku.confidential or not sku.encryption_at_host:
        lacks.add(NODE)
    if not sku.spot:
        lacks.add(SPOT_NODE)
    if sku.constrained or sku.name.lower() in ISOLATED_SIZES:
        lacks.add(PROVISIONED_NODE)
    return frozenset(lacks)


class AwsCatalogue:
    """AWS's instance types, from each region's instance types and the zones that offer each."""

    def __init__(self, cli: AwsCli) -> None:
        """Read the instance types through cli."""
        self._cli = cli

    def types(self, account: str, region: str) -> Mapping[str, MachineType]:
        """Give the region's instance types of a known architecture, each with the zones that offer it."""
        zones = self._cli.type_zones(region)
        found: Dict[str, MachineType] = {}
        for name, kind in self._cli.instance_types(region).items():
            architecture = aws_architecture(kind.architectures)
            if architecture is not None:
                found[name.lower()] = aws_type(kind, architecture, zones.get(name, ()))
        return found


def aws_architecture(architectures: Sequence[str]) -> Optional[str]:
    """Give an instance type's architecture as the kubernetes.io/arch label names it; None for a Mac type."""
    return next((AWS_ARCHITECTURES[name] for name in architectures if name in AWS_ARCHITECTURES), None)


def aws_type(kind: InstanceType, architecture: str, zones: Sequence[str]) -> MachineType:
    """Give an instance type as step 4 compares it."""
    return MachineType(
        name=kind.name,
        vcpus=kind.vcpus,
        memory_mib=kind.memory_mib,
        architecture=architecture,
        burstable=kind.burstable,
        gpu=kind.gpu,
        zones=frozenset(zones),
        regional=False,
        premium_io=True,
        ultra_zones=frozenset(),
        ultra_regional=False,
        attach={EBS: ebs_slots(kind)},
        os_disk_gb=0,
        store=kind.store_disks > 0,
        pods=EniPods(kind.max_interfaces, kind.ipv4_per_interface - 1),
        lacks=aws_lacks(kind),
    )


def aws_lacks(kind: InstanceType) -> FrozenSet[str]:
    """Name the nodes an instance type can't be: EKS's machine images boot on neither a1 nor a type without HVM."""
    family, _, size = kind.name.partition(".")
    lacks: Set[str] = set()
    if not kind.hvm or family == FIRST_GRAVITON:
        lacks.add(NODE)
    if family not in AUTO_MODE_FAMILIES or kind.vcpus < AUTO_MODE_MIN_VCPUS or size in SMALLEST_SIZES:
        lacks.add(AUTO_MODE_NODE)
    return frozenset(lacks)


def ebs_slots(kind: InstanceType) -> Slots:
    """Give the EBS CSI driver's slots on an instance type, before what each node holds back.

    A Xen type has 39 of its own. A Nitro type has the limit AWS lists for it, which already leaves out its first
    network interface, its NVMe instance-store disks and its GPUs; one that lists none has 28 less that interface and
    those disks. Unless the limit is dedicated, its other interfaces share it, and a node holds those back.
    """
    if kind.ebs_nvme != NVME_REQUIRED:
        return Slots(OWN, XEN_SLOTS)
    if kind.max_attachments is None:
        store = 0 if kind.store_nvme in (None, UNSUPPORTED) else kind.store_disks
        return Slots(SHARED, NITRO_ATTACHMENTS - 1 - store)
    dedicated = kind.attachment_limit is not None and kind.attachment_limit.lower() == DEDICATED
    return Slots(OWN if dedicated else SHARED, kind.max_attachments)
