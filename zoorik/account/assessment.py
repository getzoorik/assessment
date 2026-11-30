"""The account part of the run: each cloud's disks, read beside the other parts, and what can be saved on them."""

from dataclasses import dataclass, replace
from typing import Sequence, Tuple

from zoorik.account.aws_inventory import AwsAccount
from zoorik.account.azure_inventory import AzureAccount
from zoorik.account.free_disks import free_disks
from zoorik.account.model import AccountEstate, AccountInventory
from zoorik.cloud.aws import AwsCli, AwsScope
from zoorik.cloud.azure import AzureCli, AzureScope
from zoorik.cloud.cli import Window
from zoorik.cloud.keys import AWS, AZURE
from zoorik.console import ConsolePart
from zoorik.metrics.model import metric_window
from zoorik.pricing.disks import DiskPrices
from zoorik.savings import Saving
from zoorik.system.clock import Clock


@dataclass(frozen=True)
class AccountCloud:
    """One cloud as the account part reads it: its disks and VMs, and its disks' list prices."""

    key: str
    inventory: AccountInventory
    # What the inventory reads a few at a time, for the status line.
    reads: str
    prices: DiskPrices


def azure_account(cli: AzureCli, scope: AzureScope, prices: DiskPrices) -> AccountCloud:
    """Read the disks and VMs of scope's subscriptions through cli, and price the disks with prices."""
    return AccountCloud(AZURE, AzureAccount(cli, scope), "VM size lists", prices)


def aws_account(cli: AwsCli, scope: AwsScope, prices: DiskPrices) -> AccountCloud:
    """Read the disks and VMs of scope's regions through cli, and price the disks with prices."""
    return AccountCloud(AWS, AwsAccount(cli, scope), "regions", prices)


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

    def count(self, account: AccountRead) -> Tuple[Saving, ...]:
        """Give what the customer can save on what was read, row by row."""
        disks = [disk for estate in account.estates for disk in estate.disks]
        prices = {cloud.key: cloud.prices for cloud in self._clouds}
        unread = tuple(text for estate in account.estates for text in estate.disks_unread)
        free = free_disks(disks, prices, self._console.progress("disk prices"))
        return (replace(free, unread=(*unread, *free.unread)),)
