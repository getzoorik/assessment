"""Azure's disks and VMs for the account part, through Resource Graph, with each VM size's part in them.

The VMs of AKS clusters are left out: the Kubernetes part counts them, so each cost is counted once. A read that fails
leaves out only what can't be known without it, and is named once.
"""

import re
from collections import Counter
from dataclasses import astuple, dataclass
from typing import Callable, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple, TypeVar, Union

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
from zoorik.cloud.azure import (
    AzureCli,
    AzureScope,
    Changes,
    Container,
    DiskRecord,
    RegionSkus,
    ScaleSet,
    Terms,
    VmRecord,
    cluster_node,
    in_uniform_set,
    managing_types,
)
from zoorik.cloud.cli import Window, utc_text
from zoorik.cloud.fields import Listed, Unreadable
from zoorik.cloud.keys import AZURE
from zoorik.cloud.premium_v2 import takes_premium_v2
from zoorik.console import Progress
from zoorik.environment import Labels, non_production, tag_texts
from zoorik.errors import AssessmentError
from zoorik.format import count
from zoorik.metrics.model import METRIC_DAYS, OS_DISK, MetricKey
from zoorik.pricing.disks import DiskSpec
from zoorik.pricing.machines import Capacity
from zoorik.savings import Place
from zoorik.system.workers import parallel

NO_SIZE = "disk size not reported"
NO_SET = "scale set not readable"
NO_GRAPH = "Resource Graph cannot read it (no Reader access?)"
# Site Recovery and Azure Backup write to a disk with one of these tags, or whose name starts so, while no VM holds it.
COPY_TAGS = frozenset(("asr-replicadisk", "asrseeddisk", "rsvaultbackup"))
COPY_NAMES = ("ms-asr-", "asrseeddisk-")
# The tags of a disk that was made for a Kubernetes volume claim.
CLAIM_NAMESPACE = "kubernetes.io-created-for-pvc-namespace"
CLAIM_NAME = "kubernetes.io-created-for-pvc-name"
SECTOR = 512
TWO_KEYS = "EncryptionAtRestWithPlatformAndCustomerKeys"
# The types of disk that only a VM whose size takes premium disks holds.
PREMIUM_TYPES = ("premium", "ultrassd")
CONFIDENTIAL = "ConfidentialVM"
TRUSTED_LAUNCH = "TrustedLaunch"
NVME = "NVMe"
# The size of a scale set whose VMs are of several.
MIX = "Mix"
SPOT_PRIORITIES = ("Spot", "Low")
WINDOWS_LICENCES = ("Windows_Server", "Windows_Client")
# The ids of the Dev/Test offers hold the first of these, in some case. The subscriptions of an offer whose id holds any
# of them pay for a Windows VM what a Linux VM costs.
TEST_OFFER = "devtest"
NO_WINDOWS_PRICE = re.compile(r"devtest|msdn|mpn|bizspark", re.IGNORECASE)
GENERATIONS = {"V1": Feature.GENERATION_1, "V2": Feature.GENERATION_2}
# A VM that is starting is charged for; one that is stopping or deallocating soon may not be.
POWERS = {"PowerState/running": Power.ON, "PowerState/starting": Power.ON, "PowerState/stopped": Power.STOPPED}
STATES = {"Attached": DiskState.ATTACHED, "Reserved": DiskState.ATTACHED, "Unattached": DiskState.FREE}

Value = TypeVar("Value")
# The region's VM sizes and disk types as each subscription gets them, or why they couldn't be read.
Skus = Mapping[Tuple[str, str], Union[RegionSkus, AssessmentError]]
# A subscription's id and a resource group's name in it, "" for the subscription itself, in lowercase.
Holder = Tuple[str, str]


class Unread:
    """What couldn't be read, for the disks and for the VMs, each once."""

    def __init__(self) -> None:
        """Start with everything read."""
        self.disks: List[str] = []
        self.machines: List[str] = []

    def attempt(self, what: str, read: Callable[[], Value], *lists: List[str]) -> Optional[Value]:
        """Give what read gives; when it fails, None, and why in each of the lists."""
        try:
            return read()
        except AssessmentError as error:
            for each in lists:
                each.append(f"{what} not read: {error}")
            return None


@dataclass(frozen=True)
class Reads:
    """What Resource Graph gave of the subscriptions; None for what couldn't be read."""

    disks: Listed[DiskRecord]
    # The VMs of Uniform scale sets too.
    vms: Listed[VmRecord]
    sets: Mapping[str, ScaleSet]
    # What an autoscale setting sets the size of, by its id in lowercase.
    autoscaled: Optional[FrozenSet[str]]
    # The resource type that runs each managed resource group, by its subscription and lowercase name.
    services: Optional[Mapping[Tuple[str, str], str]]
    holders: Mapping[Holder, Container]
    changes: Optional[Changes]

    def service(self, subscription: str, group: str) -> Optional[str]:
        """Give the resource type that runs a resource group; None when none does, or that isn't known."""
        return None if self.services is None else self.services.get((subscription, group.lower()))

    def changed(self, resource: str) -> bool:
        """Tell whether a resource changed in the last 14 days, or may have."""
        return self.changes is None or resource.lower() in self.changes.changed


@dataclass(frozen=True)
class Known:
    """What the account's disks and VMs are told by: the reads, the VMs by their ids, their sizes, and the window."""

    reads: Reads
    vms: Mapping[str, VmRecord]
    # The disks' types, by their ids in lowercase.
    types: Mapping[str, str]
    skus: Skus
    # When the metric window starts, in UTC.
    start: str
    # The scale sets with a VM that was made before that.
    older: FrozenSet[str]

    def sizes(self, vm: VmRecord) -> Optional[RegionSkus]:
        """Give the VM sizes and disk types of a VM's region; None when they couldn't be read."""
        found = self.skus[(vm.subscription, vm.location)]
        return None if isinstance(found, AssessmentError) else found

    def vm_disks(self, vm: VmRecord) -> List[Optional[str]]:
        """Give the types of a VM's disks; None for one that has no record."""
        ids = (vm.facts.os_disk, *(ref.managed_disk or "" for ref in vm.data_disks))
        return [self.types.get(each.lower()) for each in ids]


class AzureAccount:
    """Azure's disks and VMs in the signed-in directory's subscriptions."""

    def __init__(self, cli: AzureCli, scope: AzureScope) -> None:
        """Read through cli, in scope's subscriptions."""
        self._cli = cli
        self._scope = scope

    def read(self, window: Window, progress: Progress) -> AccountEstate:
        """Read every disk, and every VM that isn't a cluster's machine; what changed since window's start is new."""
        unread = Unread()
        reads = self._reads(unread)
        machines = [] if reads.services is None else [vm for vm in reads.vms.read if not in_cluster(reads, vm)]
        vms = {vm.id.lower(): vm for vm in reads.vms.read}
        holding = [vms[disk.holder.lower()] for disk in reads.disks.read if disk.holder.lower() in vms]
        types = {disk.id.lower(): disk.sku for disk in reads.disks.read}
        skus = self._skus([*machines, *holding], unread, progress)
        start = utc_text(window.start)
        older = frozenset(set_of(vm) for vm in reads.vms.read if not made_since(vm.facts.created, start))
        known = Known(reads, vms, types, skus, start, older - {""})
        disks = [disk_of(disk, known) for disk in reads.disks.read]
        kept = [machine_of(vm, known) for vm in machines]
        unread.disks += unreadable("disk", reads.disks.unreadable)
        unread.disks += left_out("disk", disks.count(None), NO_SIZE)
        unread.machines += unreadable("VM", (row for row in reads.vms.unreadable if not in_cluster_group(reads, row)))
        unread.machines += left_out("VM", kept.count(None), NO_SET)
        return AccountEstate(
            disks=tuple(disk for disk in disks if disk is not None),
            machines=tuple(machine for machine in kept if machine is not None),
            disks_unread=tuple(unread.disks),
            machines_unread=tuple(unread.machines),
        )

    def _reads(self, unread: Unread) -> Reads:
        """Ask Resource Graph for each kind of thing; one that fails leaves the others as they are."""
        cli, disks, machines = self._cli, unread.disks, unread.machines
        asked = tuple(sub.id for sub in self._scope.subscriptions)
        found = unread.attempt("Azure's subscriptions", lambda: cli.readable_subscriptions(asked), disks, machines)
        subs = found or ()
        if found is not None:
            closed = left_out("subscription", len(asked) - len(subs), NO_GRAPH)
            disks.extend(closed)
            machines.extend(closed)
        vms = unread.attempt("Azure's VMs", lambda: cli.virtual_machines(subs), disks, machines)
        set_vms = unread.attempt("Azure's scale-set VMs", lambda: cli.set_virtual_machines(subs), disks, machines)
        groups = unread.attempt("Azure's managed resource groups", lambda: cli.managed_groups(subs), disks, machines)
        holders = unread.attempt("Azure's tags and offers", lambda: cli.containers(subs), machines) or []
        return Reads(
            disks=unread.attempt("Azure's disks", lambda: cli.managed_disks(subs), disks) or Listed((), ()),
            vms=joined(each for each in (vms, set_vms) if each is not None),
            sets=unread.attempt("Azure's scale sets", lambda: cli.scale_sets(subs), machines) or {},
            autoscaled=unread.attempt("Azure's autoscale settings", lambda: cli.autoscaled(subs), machines),
            services=None if groups is None else managing_types(groups),
            holders={(each.subscription.lower(), each.name.lower() if each.group else ""): each for each in holders},
            changes=unread.attempt(
                f"What changed on Azure in the last {METRIC_DAYS} days", lambda: cli.changes(subs), disks, machines
            ),
        )

    def _skus(self, vms: Iterable[VmRecord], unread: Unread, progress: Progress) -> Skus:
        """Read the Compute SKUs of each subscription and region that has one of the VMs, in parallel."""
        keys = sorted({(vm.subscription, vm.location) for vm in vms})
        found = parallel(lambda key: self._cli.compute_skus(*key), keys, progress)
        failed = [(region, skus) for (_, region), skus in zip(keys, found) if isinstance(skus, AssessmentError)]
        for text in dict.fromkeys(f"Azure's VM sizes in {region} not read: {error}" for region, error in failed):
            unread.disks.append(text)
            unread.machines.append(text)
        return dict(zip(keys, found))


def made_since(created: str, start: str) -> bool:
    """Tell whether a resource was created since start, or may have been; both times are in UTC."""
    seconds = len("2026-01-05T09:00:00")
    return not created or created[:seconds] >= start[:seconds]


def joined(lists: Iterable[Listed[VmRecord]]) -> Listed[VmRecord]:
    """Join several lists of VMs."""
    parts = tuple(lists)
    return Listed(
        tuple(vm for part in parts for vm in part.read), tuple(row for part in parts for row in part.unreadable)
    )


def in_cluster(reads: Reads, vm: VmRecord) -> bool:
    """Tell whether a VM is an AKS cluster's node."""
    return cluster_node(reads.service(vm.subscription, vm.resource_group))


def left_out(what: str, n: int, reason: str) -> Tuple[str, ...]:
    """Say how many things aren't counted, and why; nothing when there are none."""
    return (f"{count(n, what)} not counted: {reason}",) if n else ()


def unreadable(what: str, rows: Iterable[Unreadable]) -> Tuple[str, ...]:
    """Say how many things' rows can't be read, by the reason."""
    reasons = Counter(row.reason for row in rows)
    return tuple(text for reason, n in sorted(reasons.items()) for text in left_out(what, n, reason))


def in_cluster_group(reads: Reads, row: Unreadable) -> bool:
    """Tell whether a VM whose row can't be read is an AKS cluster's node, by what the row does give."""
    return cluster_node(reads.service(row.record.known_text("subscriptionId"), row.record.known_text("resourceGroup")))


# ---------------------------------------------------------------- disks


@dataclass(frozen=True)
class Attached:
    """Where a disk is attached: its VM, its LUN, how it is cached, and whether it comes and goes with its VM."""

    vm: VmRecord
    lun: int
    cached: bool
    own: bool


def disk_of(record: DiskRecord, known: Known) -> Optional[AccountDisk]:
    """Build one disk from its record and the VM that holds it; None for one that doesn't give its size."""
    if record.size_gb is None:
        return None
    state = state_of(record)
    place = attached_to(record, known.vms)
    shared = record.max_shares is not None and record.max_shares > 1
    return AccountDisk(
        id=record.id,
        name=record.id.split("/")[-1],
        place=Place(AZURE, record.subscription, record.location),
        spec=DiskSpec(record.sku, record.size_gb, record.tier, record.iops, record.mbps),
        state=state,
        # A shared disk's activity is spread over its VMs.
        vm=None if place is None or shared else MetricKey(place.vm.id, place.vm.subscription, place.vm.location),
        lun=OS_DISK if place is None else place.lun,
        cached=place is None or place.cached,
        new=made_since(record.created, known.start) or known.reads.changed(record.id),
        held=held_by(record, state, place, known.reads),
        claim=claim_of(record.tags),
        has=traits(record, place, known),
    )


def state_of(record: DiskRecord) -> DiskState:
    """Tell what holds a disk; one that Site Recovery or Azure Backup writes to is busy though no VM holds it."""
    state = STATES.get(record.state, DiskState.BUSY)
    name = record.id.split("/")[-1].lower()
    copied = name.startswith(COPY_NAMES) or any(tag.lower() in COPY_TAGS for tag in record.tags)
    if state is DiskState.FREE and (record.holder or copied):
        return DiskState.BUSY
    return state


def attached_to(record: DiskRecord, vms: Mapping[str, VmRecord]) -> Optional[Attached]:
    """Find a disk on the VM that holds it; None where the VM or the disk on it has no record."""
    vm = vms.get(record.holder.lower())
    if vm is None:
        return None
    if vm.facts.os_disk.lower() == record.id.lower():
        return Attached(vm, OS_DISK, vm.facts.os_cached, own=True)
    for ref in vm.data_disks:
        if ref.managed_disk is not None and ref.managed_disk.lower() == record.id.lower():
            return Attached(vm, ref.lun, ref.cached, ref.own)
    return None


def held_by(record: DiskRecord, state: DiskState, place: Optional[Attached], reads: Reads) -> Optional[Held]:
    """Tell why a disk isn't the customer's to change; a cluster's volume is, wherever it is attached."""
    if reads.services is None:
        return Held.UNKNOWN
    service = reads.service(record.subscription, record.resource_group)
    if service is not None and not cluster_node(service):
        return Held.SERVICE
    if cluster_node(service) and record.os_type and state is not DiskState.FREE:
        return Held.MACHINE
    if in_uniform_set(record.holder) and (place is None or place.own):
        return Held.SCALE_SET
    return None


def claim_of(tags: Mapping[str, str]) -> str:
    """Name the Kubernetes volume claim a disk was made for; "" for none."""
    namespace, name = tags.get(CLAIM_NAMESPACE, ""), tags.get(CLAIM_NAME, "")
    return f"{namespace}/{name}" if namespace and name else ""


def traits(record: DiskRecord, place: Optional[Attached], known: Known) -> FrozenSet[DiskTrait]:
    """Tell what a disk and the VM that holds it have."""
    skus = None if place is None else known.sizes(place.vm)
    size = None if place is None or skus is None else skus.vm_sizes.get(place.vm.size.lower())
    found = {
        DiskTrait.DATA: not record.os_type,
        DiskTrait.SECTORS_512: record.sector in (None, SECTOR),
        DiskTrait.NO_IMAGE: not record.image,
        DiskTrait.NO_ADE: not record.ade,
        DiskTrait.ONE_ENCRYPTION: record.encryption != TWO_KEYS,
        DiskTrait.V2_OFFERED: place is not None and skus is not None and v2_offered(place.vm, skus),
        DiskTrait.PREMIUM_VM: size is not None and size.premium_io is True,
        DiskTrait.BURSTING: record.bursting,
        DiskTrait.SHARED: record.max_shares is not None and record.max_shares > 1,
    }
    return frozenset(trait for trait, has in found.items() if has)


def v2_offered(vm: VmRecord, skus: RegionSkus) -> bool:
    """Tell whether a VM can take Premium SSD v2 disks where it is."""
    return takes_premium_v2(skus, zone_of(vm) or None, vm.location, vm.in_set)


def zone_of(vm: VmRecord) -> str:
    """Give a VM's availability zone; "" for a VM in none."""
    return ",".join(vm.zones or ())


# ---------------------------------------------------------------- VMs


def set_of(vm: VmRecord) -> str:
    """Give the id of the scale set a VM is in, in lowercase; "" for none."""
    name = vm.id.lower()
    return name.split("/virtualmachines/")[0] if in_uniform_set(name) else vm.facts.scale_set.lower()


def machine_of(record: VmRecord, known: Known) -> Optional[Machine]:
    """Build one VM from its record and its scale set's; None for a Uniform set's VM whose set can't be read."""
    reads, group = known.reads, set_of(record)
    its_set = reads.sets.get(group)
    if its_set is None and in_uniform_set(record.id):
        return None
    terms = record.facts.terms if its_set is None else either(record.facts.terms, its_set.terms)
    return Machine(
        id=record.id,
        name=record.name,
        place=Place(AZURE, record.subscription, record.location),
        zone=zone_of(record),
        kind=record.size,
        windows=pays_windows(record, terms.licence, reads.holders),
        capacity=Capacity.SPOT if terms.priority in SPOT_PRIORITIES else Capacity.REGULAR,
        power=POWERS.get(record.power, Power.OFF),
        stays=stays_of(record, terms, its_set, known),
        group=group,
        fixed=not group or is_fixed(its_set, reads.autoscaled),
        # A VM that a scale set made in the window does what the older ones did.
        new=(made_since(record.facts.created, known.start) and group not in known.older)
        or any(reads.changed(each) for each in (record.id, group)),
        disks=disks_of(record),
        nics=record.facts.interfaces,
        has=features(record, known.vm_disks(record)),
        non_production=non_production(labels_of(record, its_set, reads.holders)),
    )


def either(vm: Terms, its_set: Terms) -> Terms:
    """Give a VM's terms: its own, or its scale set's where it has none of its own."""
    return Terms(*(own or sets for own, sets in zip(astuple(vm), astuple(its_set))))


def pays_windows(vm: VmRecord, licence: str, holders: Mapping[Holder, Container]) -> bool:
    """Tell whether a VM is sure to pay for Windows: no licence or offer of the customer's covers it."""
    subscription = holders.get((vm.subscription.lower(), ""))
    if subscription is None or not subscription.offer or NO_WINDOWS_PRICE.search(subscription.offer):
        return False
    return vm.os_type == "Windows" and licence not in WINDOWS_LICENCES


def stays_of(vm: VmRecord, terms: Terms, its_set: Optional[ScaleSet], known: Known) -> FrozenSet[Stays]:
    """Tell what keeps a VM at its size, or on, or may: its size and its scale set may not be known."""
    skus = known.sizes(vm)
    size = None if skus is None else skus.vm_sizes.get(vm.size.lower())
    found = {
        Stays.SPOT: terms.priority in SPOT_PRIORITIES,
        Stays.HOST: terms.host != "",
        Stays.RESERVATION: terms.reservation != "",
        Stays.PLACEMENT: terms.proximity != "",
        Stays.CONFIDENTIAL: vm.facts.security == CONFIDENTIAL,
        Stays.LOCAL_DISK: size is None or size.local_nvme,
        Stays.OS_ON_HOST: vm.facts.os_on_host,
        Stays.SERVICE: known.reads.service(vm.subscription, vm.resource_group) is not None,
        Stays.MIXED: set_of(vm) != "" and (its_set is None or its_set.size == MIX),
    }
    return frozenset(stay for stay, said in found.items() if said)


def is_fixed(its_set: Optional[ScaleSet], autoscaled: Optional[FrozenSet[str]]) -> bool:
    """Tell whether nothing sets how many VMs a scale set has by their load, as far as can be read."""
    return its_set is not None and autoscaled is not None and its_set.id not in autoscaled


def disks_of(vm: VmRecord) -> Tuple[MachineDisk, ...]:
    """List a VM's disks, the OS disk first."""
    data = (MachineDisk(ref.managed_disk or "", ref.lun, ref.cached) for ref in vm.data_disks)
    return (MachineDisk(vm.facts.os_disk, OS_DISK, vm.facts.os_cached), *data)


def features(vm: VmRecord, types: Sequence[Optional[str]]) -> FrozenSet[Feature]:
    """Tell what a VM has that its size must offer; types are its disks' types, None for one that isn't known."""
    facts = vm.facts
    generation = GENERATIONS.get(facts.generation)
    found = {
        Feature.NVME if facts.controller == NVME else Feature.SCSI: True,
        # A VM whose generation isn't known needs a size that takes both.
        Feature.GENERATION_1: generation is not Feature.GENERATION_2,
        Feature.GENERATION_2: generation is not Feature.GENERATION_1,
        Feature.PREMIUM: any(kind is None or kind.lower().startswith(PREMIUM_TYPES) for kind in types),
        Feature.ULTRA: facts.ultra,
        Feature.HOST_ENCRYPTION: facts.host_encryption,
        Feature.TRUSTED_LAUNCH: facts.security == TRUSTED_LAUNCH,
    }
    return frozenset(feature for feature, has in found.items() if has)


def labels_of(vm: VmRecord, its_set: Optional[ScaleSet], holders: Mapping[Holder, Container]) -> Labels:
    """Give what says whether a VM is production: its own tags and name alone where those of what holds it aren't known.

    A scale set's tags are its VMs' too.
    """
    own = (*tag_texts(vm.facts.tags), *(() if its_set is None else tag_texts(its_set.tags)))
    levels: Tuple[Tuple[str, ...], ...] = (own, (vm.name,))
    group = holders.get((vm.subscription.lower(), vm.resource_group.lower()))
    subscription = holders.get((vm.subscription.lower(), ""))
    if group is None or subscription is None:
        return Labels(levels, False)
    for holder in (group, subscription):
        levels = (*levels, tag_texts(holder.tags), (holder.name,))
    return Labels(levels, TEST_OFFER in subscription.offer.lower())
