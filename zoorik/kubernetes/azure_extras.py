"""What an AKS machine costs besides its price: its own disk, from Azure Resource Graph, and Defender for Containers.

A new machine of a pool has the pool's kind of disk, at the size of the pool's largest, or AKS's default size for more
vCPUs than the pool's machines have. Where all the pool's disks are local storage, it has one too when its type has room
for it, and that costs nothing. Where the pool's disks aren't known, it has AKS's default disk.

Defender for Containers charges for each vCPU of a subscription whose plan is on; whether for a Windows machine's isn't
said, so it counts nothing there. AKS Automatic charges for each vCPU too, by a price that no read tells for a machine,
so that fee is uncounted.

A Windows machine pays for Windows, unless the cluster has a licence of the customer's own, or its subscription's offer
includes it or isn't known.
"""

from dataclasses import dataclass
from typing import Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from zoorik.cloud.azure import WINDOWS_LICENCES, AzureCli, OsDisk
from zoorik.errors import AssessmentError
from zoorik.kubernetes.catalogue import MachineType
from zoorik.kubernetes.extras import (
    UNKNOWN_DISK,
    Extra,
    not_known,
    not_priced,
    not_readable,
    runs_windows,
    together,
    vcpus_of,
)
from zoorik.kubernetes.model import ClusterId, ClusterRead, ClusterState, Hold, Machine
from zoorik.pricing.disks import DiskPrices, DiskSpec
from zoorik.pricing.fees import AzureFees
from zoorik.pricing.machines import System

PREMIUM_LRS = "Premium_LRS"
# The size in GB that AKS makes a disk nobody sized, by the vCPUs its machine has fewer of, and for more than these.
DEFAULT_SIZES = ((8, 128), (16, 256), (64, 512))
LARGEST_DEFAULT = 1024
# What a node's providerID has before its machine's id.
PROVIDER = "azure://"
AUTOMATIC_NOTE = "AKS Automatic's fee isn't counted"


@dataclass(frozen=True)
class Own:
    """A machine's own disk, with its vCPUs and what its type has: local storage for a disk in GB, and premium disks."""

    disk: OsDisk
    vcpus: int
    local_gb: int
    premium: bool

    @property
    def needs_gb(self) -> int:
        """Give the local storage the disk needs: its size, or AKS's smallest when it fills what its type has."""
        return DEFAULT_SIZES[0][1] if 0 < self.local_gb <= self.disk.size_gb else self.disk.size_gb


@dataclass(frozen=True)
class OwnDisks:
    """The own disks of a pool's machines, as a new machine's follows from them."""

    # The size of the largest, and the most vCPUs of the machines.
    size_gb: int
    vcpus: int
    # The kinds of those that aren't local storage.
    managed: FrozenSet[str]
    # None of the machines takes premium disks, so a type that takes them may have another kind of disk than they do.
    basic: bool
    # The local storage the disks need.
    needs_gb: int


# A pool none of whose disks is known.
NO_DISKS = OwnDisks(0, 0, frozenset({PREMIUM_LRS}), False, 0)


def own_disks(machines: Sequence[Own]) -> OwnDisks:
    """Give the own disks of a pool's machines as one value."""
    return OwnDisks(
        size_gb=max(own.disk.size_gb for own in machines),
        vcpus=max(own.vcpus for own in machines),
        managed=frozenset(own.disk.sku for own in machines if not own.disk.local),
        basic=not any(own.premium for own in machines),
        needs_gb=max(own.needs_gb for own in machines),
    )


def default_size(vcpus: int) -> int:
    """Give the size AKS makes a machine's own disk when its pool sets none."""
    return next((size for below, size in DEFAULT_SIZES if vcpus < below), LARGEST_DEFAULT)


def new_disks(own: OwnDisks, kind: MachineType) -> Tuple[DiskSpec, ...]:
    """Give the disks a new machine of a type may have in a pool; none when it has the machine's local storage."""
    if not own.managed and kind.os_disk_gb > own.needs_gb:
        return ()
    size = own.size_gb if kind.vcpus <= own.vcpus else max(own.size_gb, default_size(kind.vcpus))
    skus = own.managed or {PREMIUM_LRS}
    if own.basic and kind.premium_io:
        skus = skus | {PREMIUM_LRS}
    return tuple(spec(sku, size) for sku in sorted(skus))


def spec(sku: str, size_gb: int) -> DiskSpec:
    """Give a machine's own disk as its list price sees it."""
    return DiskSpec(sku, size_gb, "", None, None)


@dataclass(frozen=True)
class VcpuFees:
    """What an AKS cluster pays for each vCPU of its machines."""

    hourly: float
    # One of the fees has no price here.
    uncounted: bool

    def on(self, vcpus: int) -> Extra:
        """Give the fees of a machine with vcpus."""
        return Extra(fee=vcpus * self.hourly, uncounted=(0, vcpus if self.uncounted else 0))


@dataclass(frozen=True)
class AksExtras:
    """What the machines of one AKS cluster cost besides their price."""

    notes: Tuple[str, ...]
    fees: VcpuFees
    # By machine.
    vcpus: Mapping[str, int]
    # By pool, those with a known disk.
    pools: Mapping[str, OwnDisks]
    # By machine, the disks that are known to go with it and cost something.
    goes: Mapping[str, DiskSpec]
    # A month; a disk with no list price isn't in it.
    prices: Mapping[DiskSpec, float]
    # What the price of its Windows machines holds.
    windows: System
    # By pool.
    holds: Mapping[str, Hold]

    def machine(self, machine: Machine) -> Extra:
        """Give what goes when a machine goes, as far as the run knows it."""
        return together(self._disk(machine), self.fees.on(0 if runs_windows(machine) else self.vcpus[machine.name]))

    def system(self, machine: Machine) -> System:
        """Give the system that a machine's list price holds."""
        return self.windows if runs_windows(machine) else System.LINUX

    def new(self, pool: str, kind: MachineType) -> Optional[Extra]:
        """Give what a new machine of a type would cost in a pool at most; None when a disk of it has no price."""
        months = [self.prices.get(disk) for disk in new_disks(self.pools.get(pool, NO_DISKS), kind)]
        known = [each for each in months if each is not None]
        if len(known) < len(months):
            return None
        disk = Extra(disk=max(known, default=0.0), uncounted=(0, 0) if pool in self.pools else UNKNOWN_DISK)
        return together(disk, self.fees.on(kind.vcpus))

    def hold(self, machine: Machine) -> Optional[Hold]:
        """Give what keeps a machine charged for while it doesn't run; None when nothing does."""
        return self.holds.get(machine.pool)

    def _disk(self, machine: Machine) -> Extra:
        """Give what goes with a machine's own disk."""
        if machine.pool not in self.pools:
            return Extra(uncounted=UNKNOWN_DISK)
        disk = self.goes.get(machine.name)
        return Extra() if disk is None else Extra(disk=self.prices.get(disk, 0.0))


class AzureExtras:
    """Reads what AKS machines cost besides their price."""

    def __init__(self, cli: AzureCli, subscriptions: Sequence[str], prices: DiskPrices, fees: AzureFees) -> None:
        """Read the machines of subscriptions through cli, their disks and fees priced with prices and fees."""
        self._cli = cli
        self._subscriptions = tuple(subscriptions)
        self._prices = prices
        self._fees = fees

    def read(
        self, cluster: ClusterId, source: ClusterRead, state: ClusterState, types: Mapping[str, MachineType]
    ) -> AksExtras:
        """Read it for one cluster, from each machine that may have a price."""
        machines = [machine for machine in state.machines if not machine.note]
        if not machines:
            return AksExtras((), VcpuFees(0.0, False), {}, {}, {}, {}, System.LINUX, {})
        disks, notes = self._disks(source, machines)
        vcpus = vcpus_of(source)
        pools = own_by_pool(machines, vcpus, disks, types)
        goes = {name: spec(disk.sku, disk.size_gb) for name, disk in disks.items() if disk.goes and not disk.local}
        wanted = {
            each for own in (*pools.values(), NO_DISKS) for kind in types.values() for each in new_disks(own, kind)
        }
        prices, unpriced = self._priced(cluster.region, {*goes.values(), *wanted})
        fees, unpaid = self._vcpu_fees(cluster, source.vcpu_fee)
        windows = self._windows(cluster, source.licence) if any(map(runs_windows, machines)) else System.LINUX
        return AksExtras((*notes, *unpriced, *unpaid), fees, vcpus, pools, goes, prices, windows, source.holds)

    def _windows(self, cluster: ClusterId, licence: str) -> System:
        """Give the system that the price of a cluster's Windows machines holds: Windows, where they are sure to pay."""
        if licence in WINDOWS_LICENCES:
            return System.LINUX
        try:
            holders = self._cli.containers(self._cli.readable_subscriptions(self._subscriptions))
        except AssessmentError:
            return System.LINUX
        holder = holders.get((cluster.account.lower(), ""))
        return System.WINDOWS if holder is not None and holder.windows_price else System.LINUX

    def _disks(self, source: ClusterRead, machines: Sequence[Machine]) -> Tuple[Dict[str, OsDisk], List[str]]:
        """Read the known disks of machines by name, and say why others aren't known."""
        try:
            read = self._cli.os_disks(self._cli.readable_subscriptions(self._subscriptions))
        except AssessmentError as error:
            return {}, [not_readable(error)]
        names = {each.name for each in machines}
        ids = {node.name: node.provider_id or "" for node in source.snapshot.nodes if node.name in names}
        found = {name: read.get(provider.lower()[len(PROVIDER) :]) for name, provider in ids.items()}
        disks = {name: disk for name, disk in found.items() if disk is not None}
        left = len(machines) - len(disks)
        return disks, [not_known(left)] if left else []

    def _priced(self, region: str, disks: Iterable[DiskSpec]) -> Tuple[Dict[DiskSpec, float], Tuple[str, ...]]:
        """Price each disk, and say why others have no price, each reason once."""
        prices: Dict[DiskSpec, float] = {}
        reasons: Set[str] = set()
        for disk in disks:
            try:
                prices[disk] = self._prices.monthly(region, disk)
            except AssessmentError as error:
                reasons.add(not_priced(error))
        return prices, tuple(sorted(reasons))

    def _vcpu_fees(self, cluster: ClusterId, automatic: bool) -> Tuple[VcpuFees, List[str]]:
        """Give what a cluster pays for each vCPU, and say which fees aren't counted, and why."""
        notes = [AUTOMATIC_NOTE] if automatic else []
        try:
            covered = self._cli.containers_plan(cluster.account)
            hourly = self._fees.defender(cluster.region) if covered else 0.0
        except AssessmentError as error:
            return VcpuFees(0.0, True), [*notes, f"Defender for Containers fee not known: {error}"]
        return VcpuFees(hourly, automatic), notes


def own_by_pool(
    machines: Sequence[Machine], vcpus: Mapping[str, int], disks: Mapping[str, OsDisk], types: Mapping[str, MachineType]
) -> Dict[str, OwnDisks]:
    """Give the own disks of each pool with one that is known."""
    pools: Dict[str, List[Own]] = {}
    for machine in machines:
        if machine.name in disks:
            kind = None if machine.machine_type is None else types.get(machine.machine_type.lower())
            local_gb, premium = (0, False) if kind is None else (kind.os_disk_gb, kind.premium_io)
            own = Own(disks[machine.name], vcpus[machine.name], local_gb, premium)
            pools.setdefault(machine.pool, []).append(own)
    return {pool: own_disks(each) for pool, each in pools.items()}
