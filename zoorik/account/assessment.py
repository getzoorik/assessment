"""The account part of the run: each cloud's disks, read beside the other parts, and what can be saved on them."""

from dataclasses import dataclass, replace
from typing import AbstractSet, Sequence, Tuple

from zoorik.account.aws_disk_types import AwsDiskTypes
from zoorik.account.aws_inventory import AwsAccount
from zoorik.account.azure_disk_types import AzureDiskTypes
from zoorik.account.azure_inventory import AzureAccount
from zoorik.account.cheaper_disks import CheaperDisks, CloudDisks
from zoorik.account.free_disks import free_disks
from zoorik.account.model import AccountEstate, AccountInventory
from zoorik.cloud.aws import AwsCli, AwsScope
from zoorik.cloud.azure import AzureCli, AzureScope
from zoorik.cloud.cli import Window
from zoorik.cloud.keys import AWS, AZURE
from zoorik.console import ConsolePart
from zoorik.metrics.model import UseMetrics, metric_window
from zoorik.pricing.azure_disks import AzureDiskPrices
from zoorik.pricing.disks import DiskPrices
from zoorik.savings import Saving
from zoorik.system.clock import Clock


@dataclass(frozen=True)
class AccountCloud:
    """One cloud as the account part reads it: its disks and VMs, and what its disks are counted by."""

    key: str
    inventory: AccountInventory
    # What the inventory reads a few at a time, for the status line.
    reads: str
    disks: CloudDisks


def azure_account(cli: AzureCli, scope: AzureScope, prices: AzureDiskPrices, metrics: UseMetrics) -> AccountCloud:
    """Read the disks and VMs of scope's subscriptions through cli, and count the disks by prices and metrics."""
    disks = CloudDisks(prices, AzureDiskTypes(prices, metrics), metrics)
    return AccountCloud(AZURE, AzureAccount(cli, scope), "VM size lists", disks)


def aws_account(cli: AwsCli, scope: AwsScope, prices: DiskPrices, metrics: UseMetrics) -> AccountCloud:
    """Read the disks and VMs of scope's regions through cli, and count the disks by prices and metrics."""
    return AccountCloud(AWS, AwsAccount(cli, scope), "regions", CloudDisks(prices, AwsDiskTypes(), metrics))


@dataclass(frozen=True)
class AccountRead:
    """What each cloud's account holds, and the metric window it was read for."""

    window: Window
    estates: Tuple[AccountEstate, ...]


class AccountAssessment:
    """The account part: reads each cloud's disks and VMs, and works out what the customer can save on them."""

    def __init__(self, clouds: Sequence[AccountCloud], clock: Clock, console: ConsolePart) -> None:
        """Assess the accounts of clouds, in their order, writing to console."""
        self._clouds = tuple(clouds)
        self._clock = clock
        self._console = console

    def read(self) -> AccountRead:
        """Read every cloud's disks and VMs."""
        window = metric_window(self._clock)
        found = [cloud.inventory.read(window, self._console.progress(cloud.reads)) for cloud in self._clouds]
        return AccountRead(window, tuple(found))

    def count(self, account: AccountRead, taken: AbstractSet[str]) -> Tuple[Saving, ...]:
        """Give what the customer can save on what was read, row by row; the disks in taken are saved on elsewhere."""
        disks = [disk for estate in account.estates for disk in estate.disks if disk.id not in taken]
        clouds = {cloud.key: cloud.disks for cloud in self._clouds}
        unread = tuple(text for estate in account.estates for text in estate.disks_unread)
        prices = {key: cloud.prices for key, cloud in clouds.items()}
        rows = (
            free_disks(disks, prices, self._console.progress("unattached disk prices")),
            *CheaperDisks(clouds, account.window, self._console).savings(disks),
        )
        return tuple(replace(row, unread=(*unread, *row.unread)) for row in rows)
