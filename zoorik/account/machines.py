"""The VM types a cloud sells, what a VM needs of its type, and whether another type holds that. No cloud is named here.

A type and a need are the same figures. A need is what the VM did in its busiest minute and DEMAND_FACTOR more, and at
most what its type gives today; where what it did isn't known, it is all of what its type gives today.
"""

import math
from dataclasses import dataclass, replace
from typing import FrozenSet, NamedTuple, Optional, Protocol, Sequence, Tuple

from zoorik.account.model import Feature, Machine
from zoorik.errors import TypeNotListed
from zoorik.format import CARRY, GIB
from zoorik.metrics.model import DEMAND_FACTOR, QUIET, Load, MachineUse, UseMetrics
from zoorik.pricing.machines import MachinePrices
from zoorik.savings import Place

X86 = "x86"
ARM = "arm64"
BITS = 8
MEGA = 1e6
# The vCPUs that a processor core runs where each is a thread of it.
THREADS = 2
# What a VM's next type must have because today's has it, whatever the VM itself says of it.
KEPT = frozenset((Feature.PREMIUM, Feature.ACCELERATED_NETWORK, Feature.XEN, Feature.NITRO))
TEMP_DISKS = frozenset((Feature.TEMP_DISK, Feature.NO_TEMP_DISK))
# What a VM that is rebuilt from another image has anew.
REBUILT = frozenset(
    (
        Feature.SCSI,
        Feature.NVME,
        Feature.GENERATION_1,
        Feature.GENERATION_2,
        Feature.LEGACY_BIOS,
        Feature.UEFI,
        Feature.XEN,
        Feature.NITRO,
    )
)
# What disks do where that isn't known.
UNKNOWN = Load(math.inf, math.inf, math.inf, math.inf)


class Amounts(NamedTuple):
    """What a type gives a VM, or what a VM needs of it; a burst is the most it gives for a time, and not all day."""

    vcpus: float
    vcpus_burst: float
    # In GiB.
    memory: float
    # In Mbit/s.
    network: float
    network_burst: float
    # Of its disks, the host's cache apart; throughput is in MB/s of 10^6 bytes.
    iops: float
    iops_burst: float
    mbps: float
    mbps_burst: float
    # Of the host's cache and the temporary disk together, and that disk's size in MiB.
    cached_iops: float
    cached_mbps: float
    temp_disk: float
    slots: float
    nics: float
    addresses: float
    # How fast a vCPU is, as its cloud publishes it, and the generation of its processor.
    core: float
    generation: float

    def hold(self, needed: "Amounts") -> bool:
        """Tell whether each figure is what is needed or more."""
        return all(given + CARRY >= asked for given, asked in zip(self, needed))


@dataclass(frozen=True)
class VmType:
    """A VM type: what it gives a VM, and what it has."""

    name: str
    architecture: str
    vcpus: float
    # How many of its vCPUs a processor core runs; None where that isn't known.
    threads: Optional[int]
    gives: Amounts
    # Its accelerators, or what else sets it apart; "" for a type with nothing of the kind.
    kin: str
    has: FrozenSet[Feature]
    # The zones that offer it; "" where a VM in no zone may have it.
    zones: FrozenSet[str]


@dataclass(frozen=True)
class VmNeed:
    """What a VM, or each VM of a group, needs of its type."""

    architecture: str
    # At most today's: software may be paid for by the vCPU.
    vcpus: float
    least: Amounts
    kin: str
    has: FrozenSet[Feature]
    zones: FrozenSet[str]

    def met_by(self, kind: VmType) -> bool:
        """Tell whether a type holds all of what is needed."""
        return (
            kind.architecture == self.architecture
            and kind.vcpus <= self.vcpus
            and kind.kin == self.kin
            and self.has <= kind.has
            and self.zones <= kind.zones
            and kind.gives.hold(self.least)
        )


@dataclass(frozen=True)
class DiskLoad:
    """The busiest minutes of a VM's disks together: of all of them, and of those its host caches and doesn't."""

    every: Load
    plain: Load
    cached: Load


class VmTypes(Protocol):
    """A cloud's VM types."""

    def offered(self, place: Place) -> Sequence[VmType]:
        """Give the types a VM of an account and region may take, each with what it is sure to give and to have."""

    def today(self, machine: Machine) -> VmType:
        """Give a VM's own type with the most it may give; TypeNotListed where its cloud doesn't list that."""


def not_listed(machine: Machine) -> TypeNotListed:
    """Make the failure for a VM whose type its cloud doesn't list."""
    return TypeNotListed(f"{machine.kind} is not listed in {machine.place.region}")


@dataclass(frozen=True)
class CloudMachines:
    """What one cloud's VMs are counted by: their list prices, their types, and what they did."""

    prices: MachinePrices
    types: VmTypes
    metrics: UseMetrics


def wanted(peak: Optional[float], most: float, burst: float) -> Tuple[float, float]:
    """Give how much a VM needs all day, and for a time, of what its type gives today.

    What its type can't do today another need not do, but a peak that passed what its type is known to burst to is kept.
    """
    if peak is None:
        return most, burst
    return min(peak * DEMAND_FACTOR, most), max(peak, min(peak * DEMAND_FACTOR, burst))


def need_of(
    machine: Machine, today: VmType, use: Optional[MachineUse], disks: Optional[DiskLoad], pooled: bool
) -> VmNeed:
    """Work out what a VM needs by what it and its disks did; None for what isn't known.

    A VM that is new says nothing yet. One whose size an autoscaler or a scheduler goes by would do other things at
    another size, so it keeps all of today's figures but its network's. One whose disks are saved on in a pool keeps
    those of its disks.
    """
    gives = today.gives
    known = None if machine.new else use
    own = known if machine.fixed else None
    load = disks if machine.fixed and not machine.new and not pooled else None
    cpu = None if own is None or own.cpu is None else own.cpu / 100 * today.vcpus
    memory = None if own is None or own.memory_left is None else gives.memory - own.memory_left / GIB
    sent = None if known is None or known.sent is None else known.sent * BITS / MEGA
    vcpus, vcpus_burst = wanted(cpu, gives.vcpus, gives.vcpus_burst)
    network, network_burst = wanted(sent, gives.network, gives.network_burst)
    iops, mbps = disk_need(load, gives)
    cached_iops, cached_mbps, temp_disk = cache_need(machine, gives, own, load)
    least = Amounts(
        vcpus=vcpus,
        vcpus_burst=vcpus_burst,
        memory=wanted(memory, gives.memory, gives.memory)[0],
        network=network,
        network_burst=network_burst,
        iops=iops[0],
        iops_burst=iops[1],
        mbps=mbps[0],
        mbps_burst=mbps[1],
        cached_iops=cached_iops,
        cached_mbps=cached_mbps,
        temp_disk=temp_disk,
        slots=gives.slots if pooled else machine.slots,
        nics=gives.nics if machine.nics is None else machine.nics,
        addresses=machine.addresses,
        core=gives.core,
        generation=gives.generation,
    )
    has = machine.has | (today.has & (KEPT if machine.linux else KEPT | TEMP_DISKS))
    return VmNeed(today.architecture, today.vcpus, least, today.kin, has, frozenset((machine.zone,)))


def disk_need(load: Optional[DiskLoad], gives: Amounts) -> Tuple[Tuple[float, float], Tuple[float, float]]:
    """Give the IOPS and the MB/s a VM needs for its disks, each all day and for a time.

    What its host's cache answers takes nothing of the VM's own limits, so only the other disks pass them in a burst.
    """
    if load is None:
        return (gives.iops, gives.iops_burst), (gives.mbps, gives.mbps_burst)
    iops, mbps = load.every.iops, load.every.throughput
    _, iops_burst = wanted(load.plain.iops, gives.iops, gives.iops_burst)
    _, mbps_burst = wanted(load.plain.throughput, gives.mbps, gives.mbps_burst)
    return (wanted(iops, gives.iops, iops)[0], iops_burst), (wanted(mbps, gives.mbps, mbps)[0], mbps_burst)


def cache_need(
    machine: Machine, gives: Amounts, own: Optional[MachineUse], load: Optional[DiskLoad]
) -> Tuple[float, float, float]:
    """Give the IOPS and MB/s a VM needs of its host's cache and temporary disk, and the size it needs of that disk.

    A temporary disk that did something, or may have, is needed whole. How many bytes it moved isn't known.
    """
    local = None if own is None else own.local_operations
    if gives.temp_disk == 0:
        local = 0.0
    cached = QUIET if not any(disk.cached for disk in machine.disks) else UNKNOWN if load is None else load.cached
    iops = cached.iops + (math.inf if local is None else local)
    mbps = cached.throughput if local == 0 else math.inf
    return (
        min(iops * DEMAND_FACTOR, gives.cached_iops),
        min(mbps * DEMAND_FACTOR, gives.cached_mbps),
        0.0 if local == 0 else gives.temp_disk,
    )


def together(needs: Sequence[VmNeed]) -> VmNeed:
    """Give what one type must hold for every VM of a group: the largest need in each figure."""
    return replace(
        needs[0],
        least=Amounts(*(max(figures) for figures in zip(*(need.least for need in needs)))),
        has=frozenset().union(*(need.has for need in needs)),
        zones=frozenset().union(*(need.zones for need in needs)),
    )


def rebuilt_on_arm(need: VmNeed, today: VmType) -> Optional[VmNeed]:
    """Give what a VM needs of an ARM type once it is rebuilt from an ARM image; None for one that stays on x86.

    An ARM vCPU is a whole core, so it is no slower than a thread of an x86 core as old or older. Whether it is as fast
    as a whole x86 core isn't known.
    """
    if need.architecture != X86 or today.threads != THREADS:
        return None
    return replace(need, architecture=ARM, least=need.least._replace(core=0.0), has=need.has - REBUILT)
