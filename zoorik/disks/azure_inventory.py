"""Azure's VMs with data disks, through Resource Graph, and what each VM's size allows, from the Compute SKUs.

The VMs of AKS clusters are left out: the Kubernetes part counts them, so each cost is counted once. A VM whose record
can't be read is named, and a disk whose record can't be read is one its VM has no record of.
"""

import re
from dataclasses import replace
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, Union

from zoorik.cloud.azure import (
    AzureCli,
    AzureScope,
    DataDiskRef,
    DiskRecord,
    ManagedGroup,
    RegionSkus,
    VmRecord,
    region_of,
)
from zoorik.cloud.fields import Listed
from zoorik.cloud.keys import AZURE
from zoorik.console import Progress
from zoorik.disks.facts import azure_limits
from zoorik.disks.model import DataDisk, Disk, Inventory, NotAssessed, ScopeRead, Unread, Vm
from zoorik.errors import AssessmentError
from zoorik.system.workers import parallel

# The resource type whose resource groups hold AKS node VMs, in lowercase: Azure compares resource types without case.
CLUSTER_NODES = "microsoft.containerservice/managedclusters"
PROVIDER_TYPE = re.compile(r"/providers/([^/]+/[^/]+)", re.IGNORECASE)
# The type of a resource group whose managedBy names none. It is no AKS cluster's: those name their type.
UNKNOWN = "unknown"
NOT_READABLE = "Resource Graph cannot read it (no Reader access?)"
UNMANAGED = "unmanaged (VHD) disk; not priced"
NO_RECORD = "disk details not readable"
NO_SIZE = "disk size not reported"
NO_NAME = "a VM with no name"

# The resource type that runs each managed resource group, by its subscription and lowercase name.
Services = Mapping[Tuple[str, str], str]


class AzureInventory:
    """Azure's VMs and managed disks in the signed-in directory's subscriptions."""

    def __init__(self, cli: AzureCli, scope: AzureScope) -> None:
        """Read through cli, in scope's subscriptions."""
        self._cli = cli
        self._scope = scope

    def read(self, progress: Progress) -> Inventory:
        """Read every VM with data disks, its disks and its size's limits, and count what each subscription holds."""
        names = {sub.id: sub.name for sub in self._scope.subscriptions}
        readable, unread = self._readable()
        if not readable:
            return Inventory((), (), (), tuple(unread), names)
        ids = [sub_id for sub_id in names if sub_id in readable]
        try:
            disks = self._cli.managed_disks(ids)
            records = self._cli.virtual_machines(ids)
        except AssessmentError as error:
            unread += [Unread(AZURE, names[sub_id], f"Resource Graph: {error}") for sub_id in ids]
            return Inventory((), (), (), tuple(unread), names)
        read = tuple(ScopeRead(names[sub_id], rows_of(sub_id, records), rows_of(sub_id, disks)) for sub_id in ids)
        with_data = [record for record in records.read if record.data_disks]
        try:
            services = managing_types(self._cli.managed_groups(ids))
        except AssessmentError as error:
            reason = f"could not tell which VMs are cluster nodes: {error}"
            unsure = tuple(NotAssessed(AZURE, vm.subscription, vm.location, vm.name, reason) for vm in with_data)
            return Inventory((), (*unsure, *unreadable_vms(records, ids, {})), read, tuple(unread), names)
        by_id = {disk.id.lower(): disk for disk in disks.read}
        vms = [
            make_vm(record, services.get((record.subscription, record.resource_group.lower())), by_id)
            for record in with_data
        ]
        kept = [vm for vm in vms if not cluster_node(vm.managed_by)]
        unreadable = unreadable_vms(records, ids, services)
        return Inventory(tuple(self._with_limits(kept, progress)), unreadable, read, tuple(unread), names)

    def _readable(self) -> Tuple[FrozenSet[str], List[Unread]]:
        """Give the subscriptions Resource Graph can read, and name the others with the reason."""
        subscriptions = self._scope.subscriptions
        if not subscriptions:
            return frozenset(), []
        try:
            readable = self._cli.readable_subscriptions([sub.id for sub in subscriptions])
        except AssessmentError as error:
            return frozenset(), [Unread(AZURE, sub.name, f"Resource Graph: {error}") for sub in subscriptions]
        return readable, [Unread(AZURE, sub.name, NOT_READABLE) for sub in subscriptions if sub.id not in readable]

    def _with_limits(self, vms: Sequence[Vm], progress: Progress) -> List[Vm]:
        """Give each VM what its size allows, from its subscription's Compute SKUs in its region, read in parallel."""
        keys = sorted({(vm.account, vm.region) for vm in vms})
        found = dict(zip(keys, parallel(self._skus, keys, progress)))
        return [with_limits(vm, found[(vm.account, vm.region)]) for vm in vms]

    def _skus(self, key: Tuple[str, str]) -> RegionSkus:
        """Read the Compute SKUs of one subscription and region."""
        return self._cli.compute_skus(*key)


def managing_types(groups: Sequence[ManagedGroup]) -> Dict[Tuple[str, str], str]:
    """Give the resource type that runs each managed resource group, by its subscription and lowercase name."""
    types: Dict[Tuple[str, str], str] = {}
    for group in groups:
        match = PROVIDER_TYPE.search(group.managed_by)
        types[(group.subscription, group.name.lower())] = UNKNOWN if match is None else match.group(1)
    return types


def cluster_node(managed_by: Optional[str]) -> bool:
    """Tell whether a VM is an AKS cluster's node, from the resource type that runs its resource group."""
    return managed_by is not None and managed_by.lower() == CLUSTER_NODES


def rows_of(subscription: str, rows: Union[Listed[VmRecord], Listed[DiskRecord]]) -> int:
    """Count a subscription's rows, with those that can't be read."""
    read = sum(1 for record in rows.read if record.subscription == subscription)
    return read + sum(1 for row in rows.unreadable if row.record.known_text("subscriptionId") == subscription)


def unreadable_vms(rows: Listed[VmRecord], subscriptions: Sequence[str], services: Services) -> Tuple[NotAssessed, ...]:
    """Name the VMs whose record can't be read, by what it does give.

    A cluster's node is left out, as the others are, and so is a row that names none of the subscriptions.
    """
    named: List[NotAssessed] = []
    for row in rows.unreadable:
        subscription = row.record.known_text("subscriptionId")
        service = services.get((subscription, row.record.known_text("resourceGroup").lower()))
        if subscription in subscriptions and not cluster_node(service):
            region, name = region_of(row.record.known_text("location")), row.record.known_text("name") or NO_NAME
            named.append(NotAssessed(AZURE, subscription, region, name, row.reason))
    return tuple(named)


def make_vm(record: VmRecord, managed_by: Optional[str], disks: Mapping[str, DiskRecord]) -> Vm:
    """Build one VM from its record, its data disks from their own records."""
    return Vm(
        id=record.id,
        name=record.name,
        cloud=AZURE,
        account=record.subscription,
        region=record.location,
        zone=",".join(record.zones) if record.zones else None,
        in_set=record.in_set,
        size=record.size,
        os_type=record.os_type,
        power=record.power.split("/")[-1].capitalize(),
        data=tuple(sorted((data_disk(ref, disks) for ref in record.data_disks), key=lambda disk: disk.lun)),
        managed_by=managed_by,
        channel=None,
        limits=None,
        facts_note="",
    )


def data_disk(ref: DataDiskRef, disks: Mapping[str, DiskRecord]) -> DataDisk:
    """Build one data disk: a managed disk takes its size from its own record, an unmanaged VHD from the VM's."""
    if ref.managed_disk is None:
        return DataDisk(ref.lun, ref.size_gb, None, UNMANAGED, "")
    record = disks.get(ref.managed_disk.lower())
    if record is None:
        return DataDisk(ref.lun, None, None, NO_RECORD, "")
    if record.size_gb is None:
        return DataDisk(ref.lun, None, None, NO_SIZE, "")
    disk = Disk(
        id=record.id,
        cloud=AZURE,
        region=record.location,
        sku=record.sku,
        size_gb=record.size_gb,
        tier=record.tier,
        iops=record.iops,
        mbps=record.mbps,
        ade=record.ade is True,
        shared=record.max_shares is not None and record.max_shares > 1,
    )
    return DataDisk(ref.lun, record.size_gb, disk, "", "")


def with_limits(vm: Vm, skus: Union[RegionSkus, AssessmentError]) -> Vm:
    """Give the VM what its size allows, or the reason that isn't known."""
    if isinstance(skus, AssessmentError):
        return replace(vm, facts_note=str(skus))
    if not vm.size:
        return replace(vm, facts_note="size not reported")
    limits = azure_limits(vm, skus)
    if limits is None:
        return replace(vm, facts_note=f"{vm.size} not listed in {vm.region}")
    return replace(vm, limits=limits)
