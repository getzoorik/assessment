"""The account part of the run: each cloud's disks and VMs, read beside the other parts, and what they can save."""

from dataclasses import dataclass, replace
from functools import partial
from typing import AbstractSet, Iterable, Sequence, Tuple

from zoorik.account.aws_disk_types import AwsDiskTypes
from zoorik.account.aws_inventory import AwsAccount
from zoorik.account.aws_machines import AwsVmTypes
from zoorik.account.azure_disk_types import AzureDiskTypes
from zoorik.account.azure_inventory import AzureAccount
from zoorik.account.azure_machines import AzureVmTypes
from zoorik.account.billing import Bills
from zoorik.account.cheaper_disks import CheaperDisks, CloudDisks
from zoorik.account.cheaper_machines import CheaperMachines
from zoorik.account.commitment import always_on, one_year
from zoorik.account.disk_loads import DiskLoads
from zoorik.account.free_disks import free_disks
from zoorik.account.machines import CloudMachines
from zoorik.account.model import AccountEstate, AccountInventory
from zoorik.account.reading import lowercase
from zoorik.account.running import read_fleet
from zoorik.account.scheduled_machines import scheduled_machines
from zoorik.account.stopped_machines import stopped_machines
from zoorik.cloud.aws import AwsCli, AwsScope
from zoorik.cloud.azure import AzureCli, AzureScope
from zoorik.cloud.cli import Window
from zoorik.cloud.keys import AWS, AZURE
from zoorik.console import ConsolePart
from zoorik.metrics.model import UseMetrics
from zoorik.pricing.azure_disks import AzureDiskPrices
from zoorik.pricing.disks import DiskPrices
from zoorik.pricing.machines import AllDay, MachinePrices
from zoorik.savings import Saving
from zoorik.system.workers import side_by_side


@dataclass(frozen=True)
class AccountCloud:
    """One cloud as the account part reads it: its disks and VMs, and what each of them are counted by."""

    key: str
    inventory: AccountInventory
    # What the inventory reads a few at a time, for the status line.
    reads: str
    disks: CloudDisks
    machines: CloudMachines


def azure_account(
    cli: AzureCli, scope: AzureScope, disk_prices: AzureDiskPrices, machine_prices: MachinePrices, metrics: UseMetrics
) -> AccountCloud:
    """Read the disks and VMs of scope's subscriptions through cli, and count them by their prices and metrics."""
    disks = CloudDisks(disk_prices, AzureDiskTypes(disk_prices, metrics), metrics)
    machines = CloudMachines(machine_prices, AzureVmTypes(cli), metrics)
    return AccountCloud(AZURE, AzureAccount(cli, scope), "VM size lists", disks, machines)


def aws_account(
    cli: AwsCli, scope: AwsScope, disk_prices: DiskPrices, machine_prices: MachinePrices, metrics: UseMetrics
) -> AccountCloud:
    """Read the disks and VMs of scope's regions through cli, and count them by their prices and metrics."""
    disks = CloudDisks(disk_prices, AwsDiskTypes(), metrics)
    machines = CloudMachines(machine_prices, AwsVmTypes(cli), metrics)
    return AccountCloud(AWS, AwsAccount(cli, scope), "regions", disks, machines)


@dataclass(frozen=True)
class AccountRead:
    """What each cloud's account holds."""

    estates: Tuple[AccountEstate, ...]

    def without(self, nodes: AbstractSet[str]) -> "AccountRead":
        """Leave out the VMs that are clusters' machines, by their ids: the clusters' part counts them."""
        return replace(self, estates=tuple(estate.without(nodes) for estate in self.estates))


@dataclass(frozen=True)
class AccountRows:
    """What the customer can save on an account, row by row in the report's order, and its VMs that run all day."""

    # On VMs that aren't production, at nights and weekends.
    scheduled: Saving
    # On disks: those attached to nothing, and the cheaper types of the others.
    disks: Tuple[Saving, ...]
    # On VMs: those that are stopped, and the cheaper types of the others.
    machines: Tuple[Saving, ...]
    all_day: Tuple[AllDay, ...]


class AccountAssessment:
    """The account part: reads each cloud's disks and VMs, and works out what the customer can save on them."""

    def __init__(self, clouds: Sequence[AccountCloud], window: Window, console: ConsolePart) -> None:
        """Assess the accounts of clouds, in their order, with window's metrics, writing to console."""
        self._clouds = tuple(clouds)
        self._window = window
        self._console = console

    def read(self) -> AccountRead:
        """Read every cloud's disks and VMs."""
        reads = ((cloud.inventory.read, self._console.progress(cloud.reads)) for cloud in self._clouds)
        return AccountRead(side_by_side(*(partial(read, self._window, progress) for read, progress in reads)))

    def count(self, account: AccountRead, taken: AbstractSet[str], pooled_vms: AbstractSet[str]) -> AccountRows:
        """Give what the customer can save on what was read, but for a commitment.

        The disks in taken are saved on elsewhere, in pools of the VMs in pooled_vms, both by their ids.
        """
        (scheduled, machines, all_day), disks = side_by_side(
            lambda: self._on_machines(account, pooled_vms), lambda: tuple(self._on_disks(account, taken))
        )
        return AccountRows(scheduled, disks, machines, all_day)

    def commitment(self, account: AccountRead, all_day: Sequence[AllDay], bills: Bills) -> Saving:
        """Give what a 1-year commitment saves on the machines of all_day, beyond what the bills' commitments pay."""
        unread = [text for estate in account.estates for text in estate.machines_unread]
        clouds = {cloud.key: cloud.machines for cloud in self._clouds}
        return lacking(unread, one_year(all_day, clouds, bills, self._console))

    def _on_machines(
        self, account: AccountRead, pooled_vms: AbstractSet[str]
    ) -> Tuple[Saving, Tuple[Saving, ...], Tuple[AllDay, ...]]:
        """Give the VMs' row of nights and weekends, their other rows, and those that run all day."""
        machines = [machine for estate in account.estates for machine in estate.machines]
        clouds = {cloud.key: cloud.machines for cloud in self._clouds}
        unread = [text for estate in account.estates for text in estate.machines_unread]
        stopped = stopped_machines(machines, clouds, self._console)
        fleet = read_fleet(machines, clouds, self._window, self._console)
        disks = {cloud.key: cloud.disks for cloud in self._clouds}
        every = [disk for estate in account.estates for disk in estate.disks]
        loads = DiskLoads(disks, every, self._window)
        cheaper, on_arm, after = CheaperMachines(clouds, loads, pooled_vms, self._console).savings(machines, fleet)
        rows = tuple(lacking(unread, row) for row in (stopped, cheaper, on_arm))
        return lacking(unread, scheduled_machines(after)), rows, tuple(always_on(after))

    def _on_disks(self, account: AccountRead, taken: AbstractSet[str]) -> Iterable[Saving]:
        """Give what can be saved on the disks."""
        elsewhere = lowercase(taken)
        disks = [disk for estate in account.estates for disk in estate.disks]
        clouds = {cloud.key: cloud.disks for cloud in self._clouds}
        prices = {key: cloud.prices for key, cloud in clouds.items()}
        unread = [text for estate in account.estates for text in estate.disks_unread]
        free = [disk for disk in disks if disk.id.lower() not in elsewhere]
        yield lacking(unread, free_disks(free, prices, self._console.progress("unattached disk prices")))
        for row in CheaperDisks(clouds, self._window, self._console).savings(disks, elsewhere):
            yield lacking(unread, row)


def lacking(unread: Iterable[str], saving: Saving) -> Saving:
    """Say first what couldn't be read of the account, in what a saving lacks."""
    return replace(saving, unread=(*unread, *saving.unread))
