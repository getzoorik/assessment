"""What an EKS machine costs besides its price: its own volumes, from EC2, and EKS Auto Mode's fee.

A machine's own volumes are those attached to it that aren't a PersistentVolume's. A new machine of a pool has as much
as the machine of the pool whose own volumes cost most, since EKS makes a pool's machines from one template. EC2's lists
leave out the machines that a service of AWS's manages, such as EKS Auto Mode's, so those are read by their ids.

A gp2 volume may become a gp3 one with the IOPS and the throughput that gp2 gives its size, its burst included, as if
that never ended. gp2 gives 3 IOPS a GiB, at least 3,000 with its burst and at most 16,000, and 128 MiB/s up to 170 GiB
and 250 above.

EKS Auto Mode charges for each machine it runs, by its type, on spot too. A pool with one such machine is run by it, and
so would a new machine of the pool be.
"""

from dataclasses import dataclass
from typing import AbstractSet, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple, TypeVar

from zoorik.cloud.aws import AwsCli, EbsVolume, Ec2Instance
from zoorik.errors import AssessmentError
from zoorik.kubernetes.catalogue import MachineType
from zoorik.kubernetes.collect import AUTO_MODE, COMPUTE_TYPE_LABEL, instance_id
from zoorik.kubernetes.extras import UNKNOWN_DISK, Extra, not_known, not_priced, not_readable, together, vcpus_of
from zoorik.kubernetes.model import ClusterId, ClusterRead, ClusterState, Machine
from zoorik.pricing.disks import DiskPrices, DiskSpec
from zoorik.pricing.fees import AwsFees

# A magnetic volume also costs something for each request, which no read gives, so what it costs isn't known.
MAGNETIC = "standard"
GP2, GP3 = "gp2", "gp3"
GP2_IOPS_PER_GIB, GP2_BURST_IOPS, GP2_MOST_IOPS = 3, 3000, 16000
# The largest gp2 volume with the smaller throughput, and both in MiB/s.
SMALL_GP2_GIB, SMALL_GP2_MBPS, LARGE_GP2_MBPS = 170, 128, 250

Item = TypeVar("Item", Ec2Instance, EbsVolume)


@dataclass(frozen=True)
class Months:
    """What volumes cost a month: as they are, and with a gp3 volume for each gp2 one that costs more."""

    now: float
    on_gp3: float

    @property
    def extra(self) -> Extra:
        """Give the volumes as a machine's own disk."""
        return Extra(disk=self.now, cheaper_disk=self.on_gp3 if self.on_gp3 < self.now else None)


@dataclass(frozen=True)
class OwnVolumes:
    """What a machine's own volumes cost: all of them, and those that are deleted with it."""

    cost: Months
    goes: Months


@dataclass(frozen=True)
class AutoMode:
    """What EKS Auto Mode charges for the machines of one cluster."""

    # The pools with a machine it runs.
    pools: FrozenSet[str]
    # By machine type, an hour; none when they couldn't be read.
    fees: Mapping[str, float]
    # By machine.
    vcpus: Mapping[str, int]

    def machine(self, machine: Machine) -> Extra:
        """Give the fee that goes when a machine goes; one that has no price here is uncounted."""
        if machine.labels.get(COMPUTE_TYPE_LABEL) != AUTO_MODE:
            return Extra()
        fee = self.fees.get(machine.machine_type or "")
        return Extra(uncounted=(0, self.vcpus[machine.name])) if fee is None else Extra(fee=fee)

    def new(self, pool: str, kind: MachineType) -> Optional[Extra]:
        """Give the fee of a new machine of a type in a pool; None for a type it has no fee for, so doesn't run."""
        if pool not in self.pools:
            return Extra()
        return Extra(fee=self.fees[kind.name]) if kind.name in self.fees else None


@dataclass(frozen=True)
class EksExtras:
    """What the machines of one EKS cluster cost besides their price."""

    notes: Tuple[str, ...]
    auto_mode: AutoMode
    # By machine, those whose own volumes are known.
    own: Mapping[str, OwnVolumes]
    # By pool, those with such a machine: the most that one's cost, as they are and on gp3.
    pools: Mapping[str, Months]

    def machine(self, machine: Machine) -> Extra:
        """Give what goes when a machine goes, as far as the run knows it."""
        return together(self._volumes(machine), self.auto_mode.machine(machine))

    def new(self, pool: str, kind: MachineType) -> Optional[Extra]:
        """Give what a new machine of a type would cost in a pool at most; None for one the pool doesn't run."""
        volumes = self.pools[pool].extra if pool in self.pools else Extra(uncounted=UNKNOWN_DISK)
        fee = self.auto_mode.new(pool, kind)
        return None if fee is None else together(volumes, fee)

    def _volumes(self, machine: Machine) -> Extra:
        """Give what goes with a machine's own volumes."""
        if machine.pool not in self.pools:
            return Extra(uncounted=UNKNOWN_DISK)
        own = self.own.get(machine.name)
        return Extra() if own is None else own.goes.extra


class AwsExtras:
    """Reads what EKS machines cost besides their price."""

    def __init__(self, cli: AwsCli, prices: DiskPrices, fees: AwsFees) -> None:
        """Read the machines through cli, their volumes and fees priced with prices and fees."""
        self._cli = cli
        self._prices = prices
        self._fees = fees

    def read(
        self, cluster: ClusterId, source: ClusterRead, state: ClusterState, types: Mapping[str, MachineType]
    ) -> EksExtras:
        """Read it for one cluster, from each machine that may have a price."""
        machines = [machine for machine in state.machines if not machine.note]
        volumes, notes = self._volumes(cluster.region, source, machines)
        own, unpriced = self._priced(cluster.region, volumes)
        pools: Dict[str, Months] = {}
        for machine in machines:
            if machine.name in own:
                cost = own[machine.name].cost
                most = pools.get(machine.pool, cost)
                pools[machine.pool] = Months(max(most.now, cost.now), max(most.on_gp3, cost.on_gp3))
        auto_mode, unpaid = self._auto_mode(cluster.region, source, machines)
        return EksExtras((*notes, *unpriced, *unpaid), auto_mode, own, pools)

    def _volumes(
        self, region: str, source: ClusterRead, machines: Sequence[Machine]
    ) -> Tuple[Dict[str, List[EbsVolume]], List[str]]:
        """Read the own volumes of machines by name, each machine's all known, and say why others aren't."""
        if not machines:
            return {}, []
        names = {machine.name for machine in machines}
        nodes = {node.name: instance_id(node) or "" for node in source.snapshot.nodes if node.name in names}
        claimed = {volume.handle for volume in source.snapshot.storage.volumes}
        try:
            instances, missed = every(
                {each for each in nodes.values() if each},
                self._cli.instances(region).read,
                lambda ids: self._cli.instances_by_id(region, ids),
            )
            volumes, missed_volumes = every(
                {each.volume for instance in instances.values() for each in instance.volumes} - claimed,
                self._cli.volumes(region).read,
                lambda ids: self._cli.volumes_by_id(region, ids),
            )
        except AssessmentError as error:
            return {}, [not_readable(error)]
        own = {name: own_volumes(instances.get(each), volumes, claimed) for name, each in nodes.items()}
        known = {name: found for name, found in own.items() if found}
        reasons = sorted({*missed, *missed_volumes})
        left = len(machines) - len(known)
        return known, reasons or ([not_known(left)] if left else [])

    def _priced(
        self, region: str, volumes: Mapping[str, Sequence[EbsVolume]]
    ) -> Tuple[Dict[str, OwnVolumes], List[str]]:
        """Price each machine's own volumes, and say why others have no price, each reason once."""
        own: Dict[str, OwnVolumes] = {}
        reasons: Set[str] = set()
        for name, found in volumes.items():
            try:
                now = [self._prices.monthly(region, spec(volume)) for volume in found]
            except AssessmentError as error:
                reasons.add(not_priced(error))
                continue
            try:
                on_gp3 = [self._on_gp3(region, volume, month) for volume, month in zip(found, now)]
            except AssessmentError as error:
                reasons.add(f"machine disks on gp3 not counted: {error}")
                on_gp3 = now
            costs = [Months(*each) for each in zip(now, on_gp3)]
            own[name] = OwnVolumes(added(costs), added([cost for cost, each in zip(costs, found) if goes(each)]))
        return own, sorted(reasons)

    def _on_gp3(self, region: str, volume: EbsVolume, now: float) -> float:
        """Give what a volume that costs now a month costs when a gp2 one becomes gp3, if that is less."""
        return now if volume.volume_type != GP2 else min(now, self._prices.monthly(region, as_gp3(volume.size_gib)))

    def _auto_mode(self, region: str, source: ClusterRead, machines: Sequence[Machine]) -> Tuple[AutoMode, List[str]]:
        """Give what EKS Auto Mode charges for machines, and say why its fees aren't known, when they aren't."""
        pools = frozenset(each.pool for each in machines if each.labels.get(COMPUTE_TYPE_LABEL) == AUTO_MODE)
        vcpus = vcpus_of(source)
        if not pools:
            return AutoMode(pools, {}, vcpus), []
        try:
            return AutoMode(pools, self._fees.auto_mode(region), vcpus), []
        except AssessmentError as error:
            return AutoMode(pools, {}, vcpus), [f"EKS Auto Mode fees not known: {error}"]


def every(
    ids: AbstractSet[str], listed: Sequence[Item], by_id: Callable[[List[str]], List[Item]]
) -> Tuple[Dict[str, Item], List[str]]:
    """Give the items of ids, those the region's list leaves out read by their ids, or why these couldn't be read."""
    found = {each.id: each for each in listed if each.id in ids}
    hidden = sorted(ids - found.keys())
    if not hidden:
        return found, []
    try:
        return {**found, **{each.id: each for each in by_id(hidden)}}, []
    except AssessmentError as error:
        return found, [not_readable(error)]


def own_volumes(
    instance: Optional[Ec2Instance], volumes: Mapping[str, EbsVolume], claimed: AbstractSet[str]
) -> List[EbsVolume]:
    """Give a machine's own volumes; none when one of them, or what it costs, isn't known.

    A machine that has none is one that has just gone, or that started from its instance store.
    """
    ids = [each.volume for each in (instance.volumes if instance else ()) if each.volume not in claimed]
    found = [volumes[each] for each in ids if each in volumes and volumes[each].volume_type != MAGNETIC]
    return found if len(found) == len(ids) else []


def goes(volume: EbsVolume) -> bool:
    """Tell whether a volume is deleted with the machine that holds it, which no other does."""
    return len(volume.holders) == 1 and volume.holders[0].own


def added(costs: Sequence[Months]) -> Months:
    """Add up what volumes cost."""
    return Months(sum(each.now for each in costs), sum(each.on_gp3 for each in costs))


def as_gp3(size_gib: int) -> DiskSpec:
    """Give the gp3 volume that does all that a gp2 volume of a size does."""
    iops = max(GP2_BURST_IOPS, min(GP2_MOST_IOPS, GP2_IOPS_PER_GIB * size_gib))
    return DiskSpec(GP3, size_gib, "", iops, SMALL_GP2_MBPS if size_gib <= SMALL_GP2_GIB else LARGE_GP2_MBPS)


def spec(volume: EbsVolume) -> DiskSpec:
    """Give a volume as its list price sees it."""
    return DiskSpec(volume.volume_type, volume.size_gib, "", volume.iops, volume.throughput)
