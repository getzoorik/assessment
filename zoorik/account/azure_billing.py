"""A subscription's bill, from Cost Management, at the prices of the Azure Retail Prices API."""

from typing import List, Tuple

from zoorik.account.billing import Billing, BillRegions, Paid, a_month, added, joined
from zoorik.cloud.azure import AzureCli, AzureCost
from zoorik.cloud.cli import Window
from zoorik.errors import UnexpectedResponse
from zoorik.pricing.azure_disks import AzureDiskPrices
from zoorik.pricing.machines import AzureMachinePrices, MachineMeter, System

# How Cost Management names a machine that a commitment pays for, and one on spot capacity.
COMMITMENTS = ("Reservation", "SavingsPlan", "FlexPlan")
SPOT = ("Spot", "SpotPlus")
ON_DEMAND = "OnDemand"
# No bill pays this many times the regular price: its quantities would be in another unit than the price list's.
ANOTHER_UNIT = 10

# A line of a bill, and the meter of machines it is for.
MachineLine = Tuple[AzureCost, MachineMeter]


class AzureBills:
    """Azure's bills: one for each subscription."""

    def __init__(self, cli: AzureCli, machines: AzureMachinePrices, disks: AzureDiskPrices) -> None:
        """Read the bills through cli, at the regular prices of machines and disks."""
        self._cli = cli
        self._machines = machines
        self._disks = disks

    def read(self, account: str, regions: BillRegions, days: Window) -> Billing:
        """Read what a subscription's Linux machines, at their regular price or with a commitment, and disks cost.

        A commitment pays for a Windows machine too, but never for its licence, so it counts at its Linux price.
        """
        meters = joined(self._machines.meters, regions.machines)
        prices = joined(self._disks.meters, regions.disks)
        rows = [(row, row.meter.lower()) for row in self._cli.cost_rows(account, days) if row.pricing not in SPOT]
        machines = [(row, meters[meter]) for row, meter in rows if meter in meters]
        disks = added(Paid(row.quantity * prices[meter], row.paid) for row, meter in rows if meter in prices)
        check_units(at_linux_price(machines))
        check_units(disks)
        return Billing(
            machines=at_linux_price([line for line in machines if line[1].system is System.LINUX]),
            disks=disks,
            covered=a_month(at_linux_price(committed(machines)).regular, days),
        )


def at_linux_price(machines: List[MachineLine]) -> Paid:
    """Give what machines cost at their regular price with Linux, and what is paid for them."""
    return added(Paid(row.quantity * meter.linux, row.paid) for row, meter in machines)


def committed(machines: List[MachineLine]) -> List[MachineLine]:
    """Give the machines a commitment pays for; a pricing model it can't tell is unexpected."""
    for row, _ in machines:
        if row.pricing != ON_DEMAND and row.pricing not in COMMITMENTS:
            raise UnexpectedResponse(f"unexpected answer: Cost Management names the pricing model {row.pricing}")
    return [line for line in machines if line[0].pricing in COMMITMENTS]


def check_units(found: Paid) -> None:
    """Raise when the quantities can't be in the price list's units, for what is paid."""
    if found.paid > ANOTHER_UNIT * found.regular:
        raise UnexpectedResponse("unexpected answer: Cost Management's quantities are not in the price list's units")
