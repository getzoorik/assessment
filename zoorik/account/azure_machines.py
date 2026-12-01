"""Azure's VM types, from the Compute SKUs each subscription gets in a region.

What the SKUs don't list is from Microsoft Learn's pages on VM sizes and their CoreMark figures, read on 1 Dec 2026: how
much of its vCPUs a size of the B series runs all day, how much a size sends, and how fast its vCPUs are.
"""

import math
import re
from dataclasses import dataclass
from typing import FrozenSet, List, Optional

from zoorik.account.machines import ARM, X86, Amounts, VmType, not_listed
from zoorik.account.model import Feature, Machine
from zoorik.cloud.azure import AzureCli, ComputeSku
from zoorik.savings import Place

# Such as Standard_E8-4ads_v5: the series' letters, its vCPUs, what a size of it has, and its version. What a GPU or
# confidential size has besides, such as the A10 of Standard_NV36ads_A10_v5, is before the version.
NAME = re.compile(r"standard_([a-z]+?)(\d+)(?:-\d+)?([a-z]*)(?:_[a-z0-9]+)*?(?:_v(\d+))?")
# The series whose sizes of version 3 and up send 500 Mbit/s or more for each vCPU, up to 24,000; but those of the D
# series' version 3, and of the E series' version 5 with more disk throughput, stop earlier.
GENERAL_SERIES = ("d", "e", "f")
OLDEST_VERSION = 3
MBPS_PER_VCPU = 500
MOST_MBPS = 24_000
LOWER_MBPS = {("d", 3, False): 2_000, ("e", 5, True): 16_000}
MORE_DISK = "b"
# The D sizes with more network, such as Standard_D8ns_v6: no page says what they send.
UNPUBLISHED = ("d", "n")
# Version 2 of the B series, whose sizes all send this, and whose processors are those of version 5 of the others.
B_SERIES = "b"
B_VERSION = 2
B_MBPS = 6_250
B_GENERATION = 5
# How much of its vCPUs a size of the B series runs all day: of version 2 by its letter, of the first by its name.
B_SHARES = (("t", 0.20), ("l", 0.30), ("", 0.40))
B_FIRST_SHARES = {
    "standard_b1ls": 0.05,
    "standard_b1s": 0.10,
    "standard_b1ms": 0.20,
    "standard_b2s": 0.20,
    "standard_b2ms": 0.30,
    "standard_b4ms": 0.225,
    "standard_b8ms": 0.17,
    "standard_b12ms": 0.17,
    "standard_b16ms": 0.17,
    "standard_b20ms": 0.17,
}
# How fast a vCPU is, in compute units, of the sizes that list none, as Microsoft's CoreMark figures compare them with
# those that do: by their series, version, and whether they are AMD's. Any other is newer, and by its threads a core.
CORES = {
    ("b", 0, False): 210.0,
    ("b", 2, False): 200.0,
    ("b", 2, True): 230.0,
    ("d", 4, True): 230.0,
    ("e", 4, False): 195.0,
    ("e", 4, True): 230.0,
    ("d", 5, False): 200.0,
    ("e", 5, False): 200.0,
}
NEWER = 1000.0
ARCHITECTURES = {"x64": X86, "Arm64": ARM}
AMD = "a"
ARM_LETTER = "p"
# The series of GPUs, of FPGAs, of high performance computing and of confidential computing: nothing else is like one
# of these.
OWN_SERIES = re.compile(r"[nhp]|dc|ec")


@dataclass(frozen=True)
class SizeName:
    """What a VM size's name says: its series, what its sizes have by letter, and its version; 0 for none."""

    series: str
    letters: str
    version: int


def size_name(name: str) -> SizeName:
    """Read a VM size's name; one that is written otherwise says nothing."""
    found = NAME.fullmatch(name.lower())
    return SizeName("", "", 0) if found is None else SizeName(found[1], found[3], int(found[4] or 0))


class AzureVmTypes:
    """Azure's VM sizes."""

    def __init__(self, cli: AzureCli) -> None:
        """Read the Compute SKUs through cli."""
        self._cli = cli

    def offered(self, place: Place) -> List[VmType]:
        """Give the sizes a VM of a subscription and region may take, each with what it is sure to give and to have."""
        sizes = self._cli.compute_skus(place.account, place.region).vm_sizes.values()
        return [kind for kind in (vm_type(sku, sure=True) for sku in sizes) if kind is not None]

    def today(self, machine: Machine) -> VmType:
        """Give a VM's own size with the most it may give; TypeNotListed where Azure lists none."""
        sizes = self._cli.compute_skus(machine.place.account, machine.place.region).vm_sizes
        sku = sizes.get(machine.kind.lower())
        found = None if sku is None else vm_type(sku, sure=False)
        if found is None:
            raise not_listed(machine)
        return found


def vm_type(sku: ComputeSku, sure: bool) -> Optional[VmType]:
    """Build a size from its SKU, with what it is sure to give or the most it may.

    None for one with no vCPUs, memory or architecture. How much a size may send at most isn't known.
    """
    architecture = ARCHITECTURES.get(sku.architecture or "")
    if sku.vcpus is None or sku.memory_gb is None or architecture is None:
        return None
    unknown = 0.0 if sure else math.inf
    name = size_name(sku.name)
    network = sends(name, sku.vcpus) if sure else math.inf
    iops, mbps = sku.uncached_iops or unknown, sku.uncached_mbps or unknown
    gives = Amounts(
        vcpus=sku.vcpus * share_of(sku.name, name, 0.0 if sure else 1.0),
        vcpus_burst=sku.vcpus,
        memory=sku.memory_gb,
        network=network,
        network_burst=network,
        iops=iops,
        iops_burst=iops,
        mbps=mbps,
        mbps_burst=mbps,
        cached_iops=sku.cached_iops or unknown,
        cached_mbps=sku.cached_mbps or unknown,
        temp_disk=sku.temp_disk_mb,
        slots=sku.max_data_disks or unknown,
        nics=sku.max_interfaces or unknown,
        addresses=math.inf,
        core=core_of(sku, name, unknown),
        generation=generation_of(name),
    )
    kin = sku.name.lower() if OWN_SERIES.match(name.series) else ""
    return VmType(sku.name, architecture, sku.vcpus, sku.threads_per_core, gives, kin, features(sku), zones_of(sku))


def share_of(size: str, name: SizeName, unknown: float) -> float:
    """Give how much of its vCPUs a size runs all day, or unknown for one of the B series that isn't known."""
    if name.series != B_SERIES:
        return 1.0
    if name.version == B_VERSION:
        return next(share for letter, share in B_SHARES if letter in name.letters)
    return B_FIRST_SHARES.get(size.lower(), unknown)


def sends(name: SizeName, vcpus: int) -> float:
    """Give how much a size is sure to send, in Mbit/s; 0 for a series whose sizes send less for a vCPU, or may."""
    if name.series == B_SERIES and name.version == B_VERSION:
        return B_MBPS
    if name.series not in GENERAL_SERIES or name.version < OLDEST_VERSION:
        return 0.0
    if name.series == UNPUBLISHED[0] and UNPUBLISHED[1] in name.letters:
        return 0.0
    most = LOWER_MBPS.get((name.series, name.version, MORE_DISK in name.letters), MOST_MBPS)
    return float(min(MBPS_PER_VCPU * vcpus, most))


def core_of(sku: ComputeSku, name: SizeName, unknown: float) -> float:
    """Give how fast a size's vCPU is, in compute units, as its SKU lists them or Microsoft's benchmarks compare it."""
    if sku.acus is not None:
        return sku.acus
    compared = CORES.get((name.series, name.version, AMD in name.letters))
    if compared is not None and ARM_LETTER not in name.letters:
        return compared
    return unknown if sku.threads_per_core is None else NEWER / sku.threads_per_core


def generation_of(name: SizeName) -> float:
    """Give the generation of a size's processor: its version, and for the B series that of the others like it."""
    if name.series == B_SERIES and name.version == B_VERSION:
        return B_GENERATION
    return name.version if name.series in GENERAL_SERIES else 0.0


def features(sku: ComputeSku) -> FrozenSet[Feature]:
    """Tell what a size has that a VM may ask for."""
    found = {
        Feature.SCSI: "SCSI" in sku.controllers,
        Feature.NVME: "NVMe" in sku.controllers,
        Feature.GENERATION_1: "V1" in sku.generations,
        Feature.GENERATION_2: "V2" in sku.generations,
        Feature.PREMIUM: sku.premium_io is True,
        Feature.ULTRA: sku.zones <= sku.ultra_ssd_zones if sku.zones else sku.ultra_ssd,
        Feature.HOST_ENCRYPTION: sku.host_encryption,
        Feature.TRUSTED_LAUNCH: sku.trusted_launch,
        Feature.ACCELERATED_NETWORK: sku.accelerated_network,
        Feature.TEMP_DISK: sku.temp_disk_mb > 0,
        Feature.NO_TEMP_DISK: sku.temp_disk_mb == 0 and not sku.local_nvme,
    }
    return frozenset(feature for feature, has in found.items() if has)


def zones_of(sku: ComputeSku) -> FrozenSet[str]:
    """Give the zones that offer a size to its subscription, "" for a VM in none; nowhere for one that Azure retires."""
    return sku.zones | {""} if sku.offered and not sku.retires else frozenset()
