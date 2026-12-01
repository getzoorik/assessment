"""AWS's VM types, from the instance types a region lists and the zones that offer each.

What they don't list is from AWS's pages on instance types, read on 1 Dec 2026: how much of its vCPUs a burstable or a
flex type runs all day, and how many volumes a type takes that lists no limit.
"""

import math
import re
from typing import FrozenSet, List, Tuple

from zoorik.account.machines import ARM, X86, Amounts, VmType, not_listed
from zoorik.account.model import Feature, Machine
from zoorik.cloud.aws import NITRO_ATTACHMENTS, AwsCli, InstanceType
from zoorik.format import MIB_PER_GIB
from zoorik.savings import Place

# Such as m7i-flex.large: its family, its generation, and its size after what else it is.
NAME = re.compile(r"([a-z]+)-?(\d+)[^.]*\.(.+)")
# The families that have nothing of their own: they differ in how much memory a vCPU has.
GENERAL = ("c", "m", "r", "t")
BURSTABLE = "t"
FLEX = "-flex"
# How much of its vCPUs a type runs all day: a flex one, and the burstable ones by their size.
FLEX_SHARE = 0.40
SHARES = {
    "nano": 0.05,
    "micro": 0.10,
    "small": 0.20,
    "medium": 0.20,
    "large": 0.30,
    "xlarge": 0.40,
    "2xlarge": 0.40,
}
T2_SHARES = {"t2.xlarge": 0.225, "t2.2xlarge": 0.17}
# The generations whose processors the burstable families up to t4g have.
T_GENERATIONS = {"2": 4.0, "3": 5.0, "4": 6.0}
# An instance on Xen takes this many volumes.
XEN_ATTACHMENTS = 39
MBPS_PER_GBPS = 1000
ARCHITECTURES = {"x86_64": X86, "arm64": ARM}
BOOT_MODES = {"legacy-bios": Feature.LEGACY_BIOS, "uefi": Feature.UEFI}
HYPERVISORS = {"nitro": Feature.NITRO, "xen": Feature.XEN}


class AwsVmTypes:
    """AWS's instance types."""

    def __init__(self, cli: AwsCli) -> None:
        """Read the regions' instance types through cli."""
        self._cli = cli

    def offered(self, place: Place) -> List[VmType]:
        """Give the types a VM of a region may take, each with what it is sure to give and to have."""
        zones = self._cli.type_zones(place.region)
        kinds = self._cli.instance_types(place.region).values()
        return [vm_type(kind, zones.get(kind.name, ()), sure=True) for kind in kinds if kind.facts.current]

    def today(self, machine: Machine) -> VmType:
        """Give a VM's own type with the most it may give; TypeNotListed for one that its region doesn't list."""
        kind = self._cli.instance_types(machine.place.region).get(machine.kind)
        if kind is None:
            raise not_listed(machine)
        return vm_type(kind, (), sure=False)


def vm_type(kind: InstanceType, zones: Tuple[str, ...], sure: bool) -> VmType:
    """Build a type from its record and the zones that offer it, with what it is sure to give or the most it may."""
    facts, unknown = kind.facts, 0.0 if sure else math.inf
    network = facts.network_gbps * MBPS_PER_GBPS or unknown
    iops, mbps = kind.baseline_iops or unknown, kind.baseline_mbps or unknown
    gives = Amounts(
        vcpus=kind.vcpus * share_of(kind.name, 0.0 if sure else 1.0),
        vcpus_burst=kind.vcpus,
        memory=kind.memory_mib / MIB_PER_GIB,
        network=network,
        network_burst=facts.network_burst_gbps * MBPS_PER_GBPS or network,
        iops=iops,
        iops_burst=facts.burst_iops or iops,
        mbps=mbps,
        mbps_burst=facts.burst_mbps or mbps,
        cached_iops=0.0,
        cached_mbps=0.0,
        temp_disk=0.0,
        slots=attachments(kind),
        nics=kind.max_interfaces,
        addresses=kind.ipv4_per_interface,
        core=unknown if facts.clock_ghz is None or facts.threads is None else facts.clock_ghz / facts.threads,
        generation=generation_of(kind.name),
    )
    architecture = next((ours for theirs, ours in ARCHITECTURES.items() if theirs in kind.architectures), "")
    has = features(kind)
    return VmType(kind.name, architecture, kind.vcpus, facts.threads, gives, kin_of(kind), has, frozenset(zones))


def share_of(name: str, unknown: float) -> float:
    """Give how much of its vCPUs a type runs all day, or unknown for a burstable one of another size."""
    if FLEX in name:
        return FLEX_SHARE
    family, _, size = parts_of(name)
    return T2_SHARES.get(name, SHARES.get(size, unknown)) if family == BURSTABLE else 1.0


def parts_of(name: str) -> Tuple[str, str, str]:
    """Read a type's family, generation and size from its name; one that is written otherwise says nothing."""
    found = NAME.fullmatch(name)
    return ("", "", "") if found is None else (found[1], found[2], found[3])


def generation_of(name: str) -> float:
    """Give the generation of a type's processor, as the families c, m and r number it."""
    family, generation, _ = parts_of(name)
    if not generation:
        return 0.0
    return T_GENERATIONS.get(generation, float(generation)) if family == BURSTABLE else float(generation)


def kin_of(kind: InstanceType) -> str:
    """Name what sets a type apart: its family and its accelerators, or on bare metal all that it is."""
    family, _, _ = parts_of(kind.name)
    if kind.facts.hypervisor not in HYPERVISORS:
        return kind.name
    return "" if family in GENERAL else f"{family} {kind.facts.accelerators}"


def attachments(kind: InstanceType) -> float:
    """Give how many volumes and network interfaces after the first a type takes together."""
    if kind.max_attachments is not None:
        return kind.max_attachments
    if not kind.nitro:
        return XEN_ATTACHMENTS
    return NITRO_ATTACHMENTS - 1 - (0 if kind.store_nvme == "unsupported" else kind.store_disks)


def features(kind: InstanceType) -> FrozenSet[Feature]:
    """Tell what a type has that a VM may ask for."""
    modes = (BOOT_MODES.get(mode) for mode in kind.facts.boot_modes)
    others = {Feature.ENA: kind.facts.ena, Feature.TPM: kind.facts.tpm}
    found = (*modes, HYPERVISORS.get(kind.facts.hypervisor), *(each for each, has in others.items() if has))
    return frozenset(feature for feature in found if feature is not None)
