"""An account's bill, from Cost Explorer, at the prices of the AWS Price List."""

from dataclasses import replace
from typing import Iterable, List, Mapping, Tuple

from zoorik.account.billing import Billing, BillRegions, Paid, a_month, added, joined
from zoorik.cloud.aws import AwsCli, AwsCost, PriceDimension
from zoorik.cloud.cli import Window
from zoorik.errors import UnexpectedResponse
from zoorik.pricing.aws_ebs import GB_MONTH_UNITS, AwsEbsPrices
from zoorik.pricing.machines import AwsMachinePrices, System

# How Cost Explorer names the lines: what machines use, what their disks and network use, and what pays for it.
MACHINES = ("Amazon Elastic Compute Cloud - Compute",)
DISKS = ("EC2 - Other",)
USED = ("Usage",)
COMMITTED = ("DiscountedUsage", "SavingsPlanCoveredUsage")
# The operations of a Linux and of a Windows machine with no other software in their price.
LINUX = "RunInstances"
WINDOWS = "RunInstances:0002"
# What the usage type of a machine's hours holds, and that of the capacity reserved for one while none uses it.
BOX = "BoxUsage"
UNUSED_BOX = "UnusedBox"
# The same for all machines: those on hardware of their own, and their hosts, have prices of their own.
MACHINE_HOURS = (BOX, UNUSED_BOX, "DedicatedUsage", "UnusedDed", "HostUsage")
HOURS = "Hrs"
# The unit of a figure that has none.
NO_UNIT = "N/A"


class AwsBills:
    """AWS's bills: one for each account."""

    def __init__(self, cli: AwsCli, machines: AwsMachinePrices, disks: AwsEbsPrices) -> None:
        """Read the bills through cli, at the regular prices of machines and disks."""
        self._cli = cli
        self._machines = machines
        self._disks = disks

    def read(self, account: str, regions: BillRegions, days: Window) -> Billing:
        """Read what an account's Linux machines, at their regular price or with a commitment, and disks cost.

        Cost Explorer is asked three times. Every machine a commitment pays for, and the capacity reserved for one,
        counts as covered at its price with Linux, or with Windows; what other software is in its price doesn't count.
        """
        by_machine = ("USAGE_TYPE", "OPERATION")
        all_used = self._cli.cost_rows(account, {"SERVICE": MACHINES, "RECORD_TYPE": USED}, by_machine, days)
        all_committed = self._cli.cost_rows(account, {"SERVICE": MACHINES, "RECORD_TYPE": COMMITTED}, by_machine, days)
        disks = self._cli.cost_rows(account, {"SERVICE": DISKS, "RECORD_TYPE": USED}, ("USAGE_TYPE",), days)
        used, committed = machine_hours(all_used), machine_hours(all_committed)
        if all_committed and not committed:
            raise UnexpectedResponse("unexpected answer: Cost Explorer names no machine its commitments pay for")
        windows = [as_used(row) for row in committed if row.keys[1] == WINDOWS]
        others = [as_used(row) for row in committed if row.keys[1] != WINDOWS]
        linux = joined(lambda region: self._machines.usage(region, System.LINUX), regions.machines)
        covered = [paid for _, paid in priced(others, linux)]
        if windows:
            licensed = joined(lambda region: self._machines.usage(region, System.WINDOWS), regions.machines)
            covered += [paid for _, paid in priced(windows, licensed)]
        return Billing(
            machines=added(paid for row, paid in priced([*used, *committed], linux) if row.keys[1] == LINUX),
            disks=added(paid for _, paid in priced(disks, joined(self._disks.usage, regions.disks))),
            covered=a_month(added(covered).regular),
        )


def machine_hours(rows: Iterable[AwsCost]) -> List[AwsCost]:
    """Give the rows of the hours of machines or of their hosts; one in another unit is unexpected."""
    found = [row for row in rows if any(hours in row.keys[0] for hours in MACHINE_HOURS)]
    for row in found:
        if not same_unit(row.unit, HOURS):
            raise UnexpectedResponse(f"unexpected answer: Cost Explorer counts the hours of machines in {row.unit}")
    return found


def as_used(row: AwsCost) -> AwsCost:
    """Give a row with the usage type of machines at work: reserved capacity that none uses has the same price."""
    return replace(row, keys=(row.keys[0].replace(UNUSED_BOX, BOX), row.keys[1]))


def priced(rows: Iterable[AwsCost], prices: Mapping[str, PriceDimension]) -> List[Tuple[AwsCost, Paid]]:
    """Give the rows whose usage type has a price in their unit, each with what it costs at it and what is paid."""
    return [
        (row, Paid(row.quantity * prices[row.keys[0]].usd, row.paid))
        for row in rows
        if row.keys[0] in prices and same_unit(row.unit, prices[row.keys[0]].unit)
    ]


def same_unit(billed: str, listed: str) -> bool:
    """Tell whether a bill's unit is the price list's, however each writes it; a bill may give none."""
    units = {billed.lower(), listed.lower()}
    return billed == NO_UNIT or len(units) == 1 or units <= GB_MONTH_UNITS
