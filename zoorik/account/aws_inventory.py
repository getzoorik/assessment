"""AWS's disks and VMs for the account part, region by region.

The nodes of EKS clusters are left out: the Kubernetes part counts them, so each cost is counted once. A read that fails
leaves out only what can't be known without it, and is named once, by its region.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from zoorik.account.model import (
    AccountDisk,
    AccountEstate,
    DiskState,
    DiskTrait,
    Feature,
    Held,
    Machine,
    MachineDisk,
    Power,
    Stays,
)
from zoorik.account.reading import Unread, left_out, made_since, scheduled_on, unreadable
from zoorik.cloud.aws import (
    NAME_TAG,
    AttachedVolume,
    AutoScalingGroup,
    AwsCli,
    AwsScope,
    EbsVolume,
    Ec2Instance,
    InstanceType,
    VolumeHolder,
)
from zoorik.cloud.cli import Window, utc_text, utc_time
from zoorik.cloud.fields import Listed
from zoorik.cloud.keys import AWS
from zoorik.console import Progress
from zoorik.environment import Labels, non_production, tag_texts
from zoorik.errors import AssessmentError
from zoorik.metrics.model import OS_DISK, MetricKey
from zoorik.pricing.disks import DiskSpec
from zoorik.pricing.machines import Capacity
from zoorik.savings import Place
from zoorik.system.workers import parallel

NOT_SURE = "could not tell EKS nodes apart"
ELSEWHERE = "in a Local or Wavelength Zone or on an Outpost, at other prices than the region's"
# The tag of the Auto Scaling group an instance is in.
GROUP_TAG = "aws:autoscaling:groupName"
# The tags that EMR and Batch give their instances, whose sizes and number are theirs to set.
SERVICE_TAGS = ("aws:elasticmapreduce:job-flow-id", "AWSBatchServiceTag")
# The tags of a volume that was made for a Kubernetes volume claim.
CLAIM_NAMESPACE = "kubernetes.io/created-for/pvc/namespace"
CLAIM_NAME = "kubernetes.io/created-for/pvc/name"
SPOT = "spot"
CAPACITY_BLOCK = "capacity-block"
OWN_HARDWARE = ("dedicated", "host")
# What is charged for an instance that pays for Windows, and for nothing else of Microsoft's.
WINDOWS = "RunInstances:0002"
# A stopped instance isn't charged for, nor is one that is stopping.
CHARGED = ("pending", "running")
# What is in the name of the instance profile that lets an instance run Amazon ECS tasks.
ECS = "ecs"
LEGACY_BIOS = "legacy-bios"
UEFI = "uefi"
STATES = {"available": DiskState.FREE, "in-use": DiskState.ATTACHED}
# An instance's root volume is attached as it is made; one that starts this much later was started again.
FIRST_START = timedelta(minutes=10)


@dataclass(frozen=True)
class Known:
    """What a region's disks and VMs are told by; what couldn't be read is missing."""

    account: str
    region: str
    # When the metric window starts, in UTC.
    start: str
    instances: Mapping[str, Ec2Instance]
    # Whether each instance is an EKS cluster's node, by its id; one that can't be told is missing.
    nodes: Mapping[str, bool]
    types: Mapping[str, InstanceType]
    groups: Mapping[str, AutoScalingGroup]
    # The Auto Scaling groups with an instance that was started before the metric window.
    older: FrozenSet[str]

    @property
    def place(self) -> Place:
        """Give where the region's disks and VMs are."""
        return Place(AWS, self.account, self.region)


class AwsAccount:
    """AWS's disks and VMs in the account's enabled regions."""

    def __init__(self, cli: AwsCli, scope: AwsScope) -> None:
        """Read through cli, in scope's regions."""
        self._cli = cli
        self._scope = scope

    def read(self, window: Window, progress: Progress) -> AccountEstate:
        """Read every disk, and every VM that isn't a cluster's machine; what changed since window's start is new."""
        start = utc_text(window.start)
        found = parallel(lambda region: self._region(region, start), self._scope.regions, progress)
        estates = [each for each in found if isinstance(each, AccountEstate)]
        return AccountEstate(
            disks=tuple(disk for estate in estates for disk in estate.disks),
            machines=tuple(machine for estate in estates for machine in estate.machines),
            disks_unread=tuple(text for estate in estates for text in estate.disks_unread),
            machines_unread=tuple(text for estate in estates for text in estate.machines_unread),
        )

    def _region(self, region: str, start: str) -> AccountEstate:
        """Read one region's disks and VMs."""
        unread = Unread()
        instances, volumes = self._instances(region, unread), self._volumes(region, unread)
        nodes = self._nodes(region, instances.read, unread)
        others = [instance for instance in instances.read if nodes.get(instance.id) is False]
        machines = [each for each in others if priced_here(region, each.facts.zone, each.facts.outpost)]
        disks = [volume for volume in volumes.read if priced_here(region, volume.zone, volume.outpost)]
        known = Known(
            account=self._scope.account,
            region=region,
            start=start,
            instances={instance.id: instance for instance in instances.read},
            nodes=nodes,
            types=self._types(region, unread) if instances.read else {},
            groups=self._groups(region, unread) if any(group_of(each) for each in machines) else {},
            older=frozenset(group_of(each) for each in machines if not made_since(each.facts.launched, start)) - {""},
        )
        where = f" in {region}"
        unread.disks += unreadable("disk", volumes.unreadable, where)
        unread.disks += left_out("disk", len(volumes.read) - len(disks), ELSEWHERE, where)
        unread.machines += unreadable("VM", instances.unreadable, where)
        unread.machines += left_out("VM", len(others) - len(machines), ELSEWHERE, where)
        return AccountEstate(
            disks=tuple(disk_of(volume, known) for volume in disks),
            machines=tuple(machine_of(instance, known) for instance in machines),
            disks_unread=tuple(unread.disks),
            machines_unread=tuple(unread.machines),
        )

    def _instances(self, region: str, unread: Unread) -> Listed[Ec2Instance]:
        """Read a region's instances; none when they can't be read."""
        what = f"AWS's instances in {region}"
        found = unread.attempt(what, lambda: self._cli.instances(region), unread.disks, unread.machines)
        return found or Listed((), ())

    def _volumes(self, region: str, unread: Unread) -> Listed[EbsVolume]:
        """Read a region's volumes; none when they can't be read."""
        found = unread.attempt(f"AWS's volumes in {region}", lambda: self._cli.volumes(region), unread.disks)
        return found or Listed((), ())

    def _nodes(self, region: str, instances: Sequence[Ec2Instance], unread: Unread) -> Dict[str, bool]:
        """Tell the instances that are EKS nodes, and those that aren't; one that can't be told is left out."""
        found: Dict[str, bool] = {}
        unsure: List[str] = []
        for instance in instances:
            try:
                found[instance.id] = self._cli.eks_node(region, instance)
            except AssessmentError as error:
                unsure.append(f"{NOT_SURE}: {error}")
        for reason, n in Counter(unsure).items():
            unread.machines += left_out("VM", n, reason, f" in {region}")
        return found

    def _types(self, region: str, unread: Unread) -> Mapping[str, InstanceType]:
        """Read a region's instance types; none when they can't be read."""
        what = f"AWS's instance types in {region}"
        return unread.attempt(what, lambda: self._cli.instance_types(region), unread.disks, unread.machines) or {}

    def _groups(self, region: str, unread: Unread) -> Mapping[str, AutoScalingGroup]:
        """Read a region's Auto Scaling groups; none when they can't be read."""
        what = f"AWS's Auto Scaling groups in {region}"
        return unread.attempt(what, lambda: self._cli.auto_scaling_groups(region), unread.machines) or {}


def priced_here(region: str, zone: str, outpost: str) -> bool:
    """Tell whether a disk or VM has its region's prices: it is in one of the region's own zones, and on no Outpost."""
    return not outpost and zone[:-1] in ("", region)


def serviced(instance: Ec2Instance) -> bool:
    """Tell whether a service of AWS's manages an instance."""
    return instance.facts.managed or any(tag in (instance.tags or {}) for tag in SERVICE_TAGS)


def root_of(instance: Ec2Instance) -> Optional[AttachedVolume]:
    """Give an instance's root volume; None where its record doesn't name it, or it is its host's."""
    return next((each for each in instance.volumes if each.device == instance.root_device), None)


def lun_of(instance: Ec2Instance, volume: str) -> int:
    """Give OS_DISK for an instance's root volume, and 0 for any other: AWS's volumes have no LUN."""
    root = root_of(instance)
    return OS_DISK if root is not None and root.volume == volume else 0


# ---------------------------------------------------------------- disks


def disk_of(volume: EbsVolume, known: Known) -> AccountDisk:
    """Build one disk from its volume and the instances that hold it."""
    holders = [known.instances.get(holder.instance) for holder in volume.holders]
    # A volume on more than one instance is shared by them, so one's metrics don't hold its activity.
    vm = holders[0] if len(holders) == 1 and not volume.multi_attach else None
    return AccountDisk(
        id=volume.id,
        name=volume.tags.get(NAME_TAG) or volume.id,
        place=known.place,
        spec=DiskSpec(volume.volume_type, volume.size_gib, "", volume.iops, volume.throughput),
        state=STATES.get(volume.state, DiskState.BUSY),
        vm=None if vm is None else MetricKey(vm.id, known.account, known.region),
        lun=OS_DISK if vm is None else lun_of(vm, volume.id),
        cached=False,
        new=made_since(volume.created, known.start),
        held=held_by(volume, known),
        claim=claim_of(volume.tags),
        has=traits(volume, holders, known.types),
    )


def held_by(volume: EbsVolume, known: Known) -> Optional[Held]:
    """Tell why a volume isn't the customer's to change."""
    state = STATES.get(volume.state, DiskState.BUSY)
    if volume.managed or any(not holder.instance for holder in volume.holders):
        return Held.SERVICE
    if state is DiskState.ATTACHED and not volume.holders:
        return Held.UNKNOWN
    return next((held for held in (held_with(holder, known) for holder in volume.holders) if held), None)


def held_with(holder: VolumeHolder, known: Known) -> Optional[Held]:
    """Tell why a volume isn't the customer's to change, by one instance that holds it; it may come and go with it."""
    if not holder.own:
        return None
    instance, node = known.instances.get(holder.instance), known.nodes.get(holder.instance)
    if instance is None or node is None:
        return Held.UNKNOWN
    if node:
        return Held.MACHINE
    return Held.SERVICE if serviced(instance) else None


def claim_of(tags: Mapping[str, str]) -> str:
    """Name the Kubernetes volume claim a volume was made for; "" for none."""
    namespace, name = tags.get(CLAIM_NAMESPACE, ""), tags.get(CLAIM_NAME, "")
    return f"{namespace}/{name}" if namespace and name else ""


def traits(
    volume: EbsVolume, holders: Sequence[Optional[Ec2Instance]], types: Mapping[str, InstanceType]
) -> FrozenSet[DiskTrait]:
    """Tell what a volume and the instances that hold it have; what isn't known of one of them, it has not."""
    kinds = [None if instance is None else types.get(instance.instance_type) for instance in holders]
    found = {
        DiskTrait.DATA: bool(holders) and all(each is not None and is_data(volume.id, each) for each in holders),
        DiskTrait.SHARED: volume.multi_attach,
        DiskTrait.NITRO: bool(kinds) and all(kind is not None and kind.nitro for kind in kinds),
    }
    return frozenset(trait for trait, has in found.items() if has)


def is_data(volume: str, instance: Ec2Instance) -> bool:
    """Tell whether a volume is sure not to be an instance's root volume."""
    root = root_of(instance)
    return root is not None and root.volume != volume


# ---------------------------------------------------------------- VMs


def group_of(instance: Ec2Instance) -> str:
    """Name the Auto Scaling group an instance is in; "" for none."""
    return (instance.tags or {}).get(GROUP_TAG, "")


def machine_of(instance: Ec2Instance, known: Known) -> Machine:
    """Build one VM from its instance and its Auto Scaling group's record."""
    group = group_of(instance)
    its_group = known.groups.get(group)
    return Machine(
        id=instance.id,
        name=instance.name,
        place=known.place,
        zone=instance.facts.zone,
        kind=instance.instance_type,
        linux=instance.platform is None,
        windows=instance.facts.operation == WINDOWS,
        capacity=Capacity.SPOT if instance.lifecycle == SPOT else Capacity.REGULAR,
        power=Power.ON if instance.state in CHARGED else Power.OFF,
        stays=stays_of(instance, its_group, known.types.get(instance.instance_type)),
        group=f"{known.region}/{group}" if group else "",
        fixed=is_fixed(instance, its_group),
        new=is_new(instance, known),
        disks=disks_of(instance),
        # A network interface after the first takes a disk's place.
        slots=len(instance.volumes) + max(0, instance.interfaces - 1),
        nics=instance.interfaces,
        addresses=instance.facts.addresses,
        has=features(instance),
        non_production=non_production(Labels((tag_texts(instance.tags or {}), (instance.name,)), False)),
    )


def stays_of(
    instance: Ec2Instance, its_group: Optional[AutoScalingGroup], kind: Optional[InstanceType]
) -> FrozenSet[Stays]:
    """Tell what keeps a VM at its size, or on, or may: its type and its Auto Scaling group may not be known."""
    facts = instance.facts
    found = {
        Stays.SPOT: instance.lifecycle == SPOT,
        Stays.HOST: facts.tenancy in OWN_HARDWARE,
        Stays.RESERVATION: facts.reservation != "" or instance.lifecycle == CAPACITY_BLOCK,
        Stays.PLACEMENT: facts.placement_group != "",
        Stays.LOCAL_DISK: kind is None or kind.store_disks > 0,
        Stays.OS_ON_HOST: facts.root_on_host,
        Stays.SERVICE: serviced(instance),
        Stays.MIXED: group_of(instance) != "" and (its_group is None or its_group.mixed),
        Stays.HIBERNATION: facts.hibernation,
        Stays.ENCLAVE: facts.enclave,
        Stays.IMAGE: facts.limited_image,
        Stays.PROCESSOR: facts.processor_feature,
        Stays.NETWORK: facts.network_feature,
        Stays.ENDS: instance.lifecycle == SPOT and not group_of(instance),
    }
    return frozenset(stay for stay, said in found.items() if said)


def is_fixed(instance: Ec2Instance, its_group: Optional[AutoScalingGroup]) -> bool:
    """Tell whether no autoscaler or scheduler goes by a VM's size, as far as can be read."""
    if group_of(instance) and (its_group is None or its_group.least != its_group.most):
        return False
    return not scheduled_on(instance.tags or {}) and ECS not in instance.facts.profile.lower()


def is_new(instance: Ec2Instance, known: Known) -> bool:
    """Tell whether a VM was made or given another type in the metric window, or may have been.

    A type changes only while the VM is stopped. A VM that its group made in the window does what the older ones did.
    """
    if not made_since(instance.facts.launched, known.start):
        return False
    return group_of(instance) not in known.older or started_again(instance)


def started_again(instance: Ec2Instance) -> bool:
    """Tell whether a VM was stopped and started after it was made, or may have been."""
    root = root_of(instance)
    launched, attached = utc_time(instance.facts.launched), utc_time("" if root is None else root.attached)
    return launched is None or attached is None or launched - attached > FIRST_START


def disks_of(instance: Ec2Instance) -> Tuple[MachineDisk, ...]:
    """List a VM's disks; AWS caches none."""
    volumes = [attached.volume for attached in instance.volumes]
    return tuple(MachineDisk(volume, lun_of(instance, volume), cached=False) for volume in volumes)


def features(instance: Ec2Instance) -> FrozenSet[Feature]:
    """Tell what a VM has that its type must offer; one whose boot mode isn't known needs both."""
    found = {
        Feature.ENA: instance.facts.ena,
        Feature.LEGACY_BIOS: instance.facts.boot_mode != UEFI,
        Feature.UEFI: instance.facts.boot_mode != LEGACY_BIOS,
        Feature.TPM: instance.facts.tpm,
    }
    return frozenset(feature for feature, has in found.items() if has)
