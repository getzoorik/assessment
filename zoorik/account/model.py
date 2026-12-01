"""The account part's values: an account's disks and VMs, what keeps each as it is, and what it has."""

from dataclasses import dataclass, replace
from enum import Enum
from typing import AbstractSet, FrozenSet, Optional, Protocol, Tuple

from zoorik.cloud.cli import Window
from zoorik.console import Progress
from zoorik.metrics.model import MetricKey
from zoorik.pricing.disks import DiskSpec
from zoorik.pricing.machines import Capacity, System
from zoorik.savings import Place


class DiskState(Enum):
    """Whether something holds a disk: nothing, a VM, or neither is sure, such as a disk that is copied from."""

    FREE = "free"
    ATTACHED = "attached"
    BUSY = "busy"


class Held(Enum):
    """Why a disk isn't the customer's to change."""

    SERVICE = "another service manages it"
    MACHINE = "it comes and goes with a cluster's machine"
    SCALE_SET = "it comes and goes with a scale set's VM"
    UNKNOWN = "could not tell what a cluster or another service manages"


class DiskTrait(Enum):
    """What a disk has, or has none of, that says which types it may become."""

    # It holds no operating system.
    DATA = "data"
    # Its sectors are of 512 bytes.
    SECTORS_512 = "512-byte sectors"
    # It wasn't made from a gallery image.
    NO_IMAGE = "no gallery image"
    # It has no Azure Disk Encryption.
    NO_ADE = "no ADE"
    # It isn't encrypted twice.
    ONE_ENCRYPTION = "one encryption"
    # Premium SSD v2 is offered where its VM is, and its VM's size takes premium disks.
    V2_OFFERED = "v2 offered"
    PREMIUM_VM = "premium VM"
    # Bursting on demand is on.
    BURSTING = "bursting"
    # Its Write Accelerator is on.
    ACCELERATED = "accelerated"
    # It can be attached to more than one VM at once.
    SHARED = "shared"
    # Its instance's type is Nitro.
    NITRO = "Nitro"


@dataclass(frozen=True)
class AccountDisk:
    """A disk: where it is, what it is priced by, what holds it, and what says which types it may become."""

    id: str
    name: str
    place: Place
    spec: DiskSpec
    state: DiskState
    # The VM whose metrics hold its activity, and its LUN there; None when its activity can't be known.
    vm: Optional[MetricKey]
    lun: int
    # Its host caches it, or may.
    cached: bool
    # Made, attached or moved in the metric window, or perhaps.
    new: bool
    # None for a disk that is the customer's to change.
    held: Optional[Held]
    # The Kubernetes volume claim it was made for, as namespace/name; "" for none.
    claim: str
    has: FrozenSet[DiskTrait]
    # What its VM can ask of all its disks together besides what its host's cache answers; 0 where that isn't known.
    vm_iops: int = 0
    vm_mbps: int = 0
    # It goes when the one VM that holds it does.
    goes: bool = False


class Power(Enum):
    """Whether a VM runs, or is stopped and still charged for, or is off."""

    ON = "on"
    STOPPED = "stopped"
    OFF = "off"


class Stays(Enum):
    """What keeps a VM at its size, or on, or may where that isn't known."""

    SPOT = "spot capacity"
    HOST = "a dedicated host"
    RESERVATION = "reserved capacity"
    # An EC2 Capacity Block, an interruptible capacity reservation or a scheduled instance.
    OWN_PRICE = "capacity with a price of its own"
    PLACEMENT = "a placement group"
    CONFIDENTIAL = "a confidential VM"
    # What is on it is lost when the VM stops or takes another size.
    LOCAL_DISK = "a local disk"
    # A VM whose OS disk is its host's can't be stopped without losing it, or at all.
    OS_ON_HOST = "its OS disk on the host"
    SERVICE = "another service manages it"
    MIXED = "a group of mixed sizes"
    HIBERNATION = "hibernation"
    ENCLAVE = "an enclave"
    IMAGE = "an image that not every size takes"
    PROCESSOR = "a processor feature that few sizes have"
    NETWORK = "a network interface of a special kind"
    # It may end when it stops.
    ENDS = "a one-time spot request"


class Feature(Enum):
    """What a VM has that its type must offer."""

    SCSI = "SCSI"
    NVME = "NVMe"
    GENERATION_1 = "V1"
    GENERATION_2 = "V2"
    PREMIUM = "premium disks"
    ULTRA = "Ultra Disk"
    HOST_ENCRYPTION = "encryption at host"
    TRUSTED_LAUNCH = "trusted launch"
    ENA = "ENA"
    LEGACY_BIOS = "legacy-bios"
    UEFI = "uefi"
    TPM = "NitroTPM"
    XEN = "Xen"
    NITRO = "Nitro"
    ACCELERATED_NETWORK = "accelerated networking"
    WRITE_ACCELERATOR = "Write Accelerator"
    TEMP_DISK = "a temporary disk"
    NO_TEMP_DISK = "no temporary disk"


@dataclass(frozen=True)
class MachineDisk:
    """A disk of a VM: its id ("" where it has none), its LUN (OS_DISK for the OS disk), and whether it is cached."""

    id: str
    lun: int
    cached: bool


@dataclass(frozen=True)
class Machine:
    """A VM that isn't a cluster's machine: where it is, how it is bought, what keeps it as it is, and what it has."""

    id: str
    name: str
    place: Place
    # Its availability zone; "" for none.
    zone: str
    kind: str
    # It runs Linux. Not every VM that doesn't pays for Windows.
    linux: bool
    windows: bool
    capacity: Capacity
    power: Power
    stays: FrozenSet[Stays]
    # The scale set or Auto Scaling group it is in, by its id; "" for none.
    group: str
    # No autoscaler or scheduler goes by its size, so it needs only what it uses.
    fixed: bool
    # Made, or given another size, in the metric window, or perhaps.
    new: bool
    disks: Tuple[MachineDisk, ...]
    # How many of its type's places for disks it takes.
    slots: int
    # How many network interfaces it has; None where that isn't known.
    nics: Optional[int]
    # The most addresses that one of them has; 0 where no type limits them.
    addresses: int
    has: FrozenSet[Feature]
    non_production: bool

    @property
    def key(self) -> MetricKey:
        """Give the VM as its metrics are read."""
        return MetricKey(self.id, self.place.account, self.place.region)

    @property
    def system(self) -> System:
        """Give the operating system in its price."""
        return System.WINDOWS if self.windows else System.LINUX


@dataclass(frozen=True)
class AccountEstate:
    """One cloud's disks and its VMs that aren't a cluster's machines, and what couldn't be read of each, once."""

    disks: Tuple[AccountDisk, ...]
    machines: Tuple[Machine, ...]
    disks_unread: Tuple[str, ...]
    machines_unread: Tuple[str, ...]

    def without(self, nodes: AbstractSet[str]) -> "AccountEstate":
        """Leave out the VMs that are clusters' machines, by their ids, and the disks that go when they go."""
        return replace(
            self,
            disks=tuple(disk for disk in self.disks if not (disk.goes and disk.vm and disk.vm.id in nodes)),
            machines=tuple(machine for machine in self.machines if machine.id not in nodes),
        )


class AccountInventory(Protocol):
    """A cloud's disks and VMs."""

    def read(self, window: Window, progress: Progress) -> AccountEstate:
        """Read every disk and VM; a disk or VM changed since the start of window is new."""
