"""A subscription's bill, from Cost Management, at the regular prices of the Azure Retail Prices API."""

import urllib.parse
from typing import Dict, List

from tests.replay.bills import COSTS_URL, DAYS, Row, cost_page, cost_query
from tests.replay.recording import Call
from tests.unit.clis import CloudTestCase, PriceServer, answer, failing
from zoorik.account.azure_billing import AzureBills
from zoorik.account.billing import Billing, BillRegions, Paid
from zoorik.cloud.azure import AzureCli
from zoorik.cloud.started import StartedCommands
from zoorik.errors import AccessDenied, AssessmentError, PriceListUnreachable, UnexpectedResponse
from zoorik.pricing.azure_disks import AzureDiskPrices
from zoorik.pricing.machines import AzureMachinePrices
from zoorik.pricing.retail import RETAIL_PRICES_URL

HERE = BillRegions(("westeurope",), ("westeurope",))
COSTS = cost_query(COSTS_URL)


def bill(*rows: Row) -> Call:
    """Make the subscription's bill, in one page."""
    return answer(COSTS, cost_page(rows))


def machines_url(region: str) -> str:
    """Give the URL of a region's machine prices."""
    query = (
        f"armRegionName eq '{region}' and serviceName eq 'Virtual Machines' and "
        "(priceType eq 'Consumption' or (priceType eq 'Reservation' and reservationTerm eq '1 Year'))"
    )
    return RETAIL_PRICES_URL + "?" + urllib.parse.urlencode({"$filter": query})


def disks_url(region: str) -> str:
    """Give the URL of a region's disk prices."""
    query = (
        f"armRegionName eq '{region}' and priceType eq 'Consumption' and (productName eq 'Premium SSD Managed Disks' "
        "or productName eq 'Standard SSD Managed Disks' or productName eq 'Standard HDD Managed Disks' "
        "or productName eq 'Azure Premium SSD v2' or productName eq 'Ultra Disks')"
    )
    return RETAIL_PRICES_URL + "?" + urllib.parse.urlencode({"$filter": query})


def item(meter_id: str, product: str, meter: str, unit: str, price: float) -> Dict[str, object]:
    """Make one item of a price list."""
    return {
        "meterId": meter_id,
        "armSkuName": "Standard_D4s_v5",
        "productName": product,
        "meterName": meter,
        "unitOfMeasure": unit,
        "unitPrice": price,
        "tierMinimumUnits": 0.0,
    }


# A D4s v5 machine costs $0.10 an hour, $0.29 with Windows and $0.02 on spot; a P10 disk $20 a month, and 1 GiB of
# Premium SSD v2 $0.0001 an hour.
MACHINES: List[Dict[str, object]] = [
    item("M-LINUX", "Virtual Machines Dsv5 Series", "D4s v5", "1 Hour", 0.10),
    item("M-WINDOWS", "Virtual Machines Dsv5 Series Windows", "D4s v5", "1 Hour", 0.29),
    item("M-SPOT", "Virtual Machines Dsv5 Series", "D4s v5 Spot", "1 Hour", 0.02),
    {**item("M-HOST", "Dsv5 Series DedicatedHost", "DSv5_Type1", "1 Hour", 5.0), "armSkuName": "DSv5_Type1"},
]
DISKS: List[Dict[str, object]] = [
    item("D-P10", "Premium SSD Managed Disks", "P10 LRS Disk", "1/Month", 20.0),
    item("D-GIB", "Azure Premium SSD v2", "Premium LRS Provisioned Capacity", "1 GiB/Hour", 0.0001),
]


class AzureBillsTest(CloudTestCase):
    """AzureBills."""

    def read(self, call: Call, regions: BillRegions = HERE) -> Billing:
        """Read the subscription's bill from call, at the prices of the regions; eastus's lists can't be read."""
        unreachable: AssessmentError = PriceListUnreachable("the public price list is not reachable")
        self.server = PriceServer(
            {
                machines_url("westeurope"): {"Items": MACHINES},
                disks_url("westeurope"): {"Items": DISKS},
                machines_url("eastus"): unreachable,
                disks_url("eastus"): unreachable,
            }
        )
        host, self.runner = self.host([call])
        bills = AzureBills(
            AzureCli(host, StartedCommands()), AzureMachinePrices(self.server), AzureDiskPrices(self.server)
        )
        return bills.read("sub-one", regions, DAYS)

    def test_a_bill_gives_what_is_paid_for_machines_and_disks(self) -> None:
        """Two machines on demand, one on a reservation, and half a month of one on a savings plan and of a Flex Plan's.

        Regular: (1,440 + 720 + 360 + 360) x 0.10 = 144 + 72 + 36 + 36 = $288; paid 144 + 45 + 26 + 25 = $240.
        Covered: 72 + 36 + 36 = 144 in 720 hours, 144 x 730 / 720 = $146 a month. Disks: 2 x 20 + 184,320 x 0.0001 =
        $58.432, paid 30 + 18.432 = $48.432.
        """
        found = self.read(
            bill(
                (144.0, 1440.0, "OnDemand", "m-linux"),
                (45.0, 720.0, "Reservation", "m-linux"),
                (26.0, 360.0, "SavingsPlan", "M-LINUX"),
                (25.0, 360.0, "FlexPlan", "m-linux"),
                (30.0, 2.0, "OnDemand", "d-p10"),
                (18.432, 184320.0, "OnDemand", "d-gib"),
            )
        )
        self.assertAlmostEqual(found.machines.regular, 288.0, places=9)
        self.assertAlmostEqual(found.machines.paid, 240.0, places=9)
        self.assertAlmostEqual(found.covered, 146.0, places=9)
        self.assertAlmostEqual(found.disks.regular, 58.432, places=9)
        self.assertAlmostEqual(found.disks.paid, 48.432, places=9)

    def test_a_reserved_disk_is_paid_as_its_reservation_says(self) -> None:
        """2 disks at $20 a month cost $31 on a disk reservation, which pays for no machine."""
        found = self.read(bill((31.0, 2.0, "Reservation", "d-p10")))
        self.assertEqual(found, Billing(Paid(0, 0), Paid(40.0, 31.0), 0.0))

    def test_a_windows_machine_counts_only_in_what_is_covered(self) -> None:
        """Its price on demand says nothing of a Linux machine's, so the ratio is the Linux machines': 72 of 72.

        A reservation pays for the machine and never for its licence: 720 hours at 0.10, 72 x 730 / 720 = $73.
        """
        found = self.read(
            bill(
                (72.0, 720.0, "OnDemand", "m-linux"),
                (208.8, 720.0, "OnDemand", "m-windows"),
                (45.0, 720.0, "Reservation", "m-windows"),
            )
        )
        self.assertEqual(found.machines, Paid(72.0, 72.0))
        self.assertAlmostEqual(found.covered, 73.0, places=9)

    def test_a_whole_host_is_in_no_figure(self) -> None:
        """A host of $5 an hour has a price of its own, so what is paid for it is no discount and no commitment here.

        A reserved one, $3,600 at its regular price and $2,160 paid, would make 72 + 3,600 of regular price cost 2,232,
        61 cents a dollar, and $3,650 a month covered, where the machines are at list and nothing pays for them.
        """
        machine = (72.0, 720.0, "OnDemand", "m-linux")
        found = self.read(bill(machine, (2160.0, 720.0, "Reservation", "m-host")))
        self.assertEqual(found, Billing(Paid(72.0, 72.0), Paid(0, 0), 0.0))
        # On demand, it would hide that a machine is reserved at half its price: 36 + 3,600 of 72 + 3,600.
        found = self.read(bill((36.0, 720.0, "Reservation", "m-linux"), (3600.0, 720.0, "OnDemand", "m-host")))
        self.assertEqual(found.machines, Paid(72.0, 36.0))

    def test_spot_is_in_no_figure(self) -> None:
        """Spot machines, by their meter or by their pricing model, are no discount and no commitment."""
        found = self.read(
            bill(
                (72.0, 720.0, "OnDemand", "m-linux"),
                (14.4, 720.0, "Spot", "m-spot"),
                (14.4, 720.0, "Spot", "m-linux"),
                (16.0, 720.0, "SpotPlus", "m-linux"),
            )
        )
        self.assertEqual(found, Billing(Paid(72.0, 72.0), Paid(0, 0), 0.0))

    def test_a_row_with_no_list_price_is_in_no_figure(self) -> None:
        """A meter of another region or kind, and a row that names none, whatever its pricing model."""
        found = self.read(
            bill(
                (72.0, 720.0, "OnDemand", "m-linux"),
                (500.0, 720.0, "Reservation", "m-elsewhere"),
                (12.0, 100.0, "", "d-operations"),
                (3.0, 1.0, "OnDemand", None),
                (3.0, 1.0, "OnDemand", ""),
            )
        )
        self.assertEqual(found, Billing(Paid(72.0, 72.0), Paid(0, 0), 0.0))

    def test_only_the_lists_of_its_regions_price_a_bill(self) -> None:
        """With machines alone in westeurope, its disk list isn't read. A region whose lists can't be read adds none."""
        rows = bill((72.0, 720.0, "Reservation", "m-linux"), (20.0, 1.0, "OnDemand", "d-p10"))
        found = self.read(rows, BillRegions(("westeurope",), ()))
        self.assertEqual((found.machines, found.disks), (Paid(72.0, 72.0), Paid(0, 0)))
        self.assertEqual(self.server.urls, [machines_url("westeurope")])
        found = self.read(rows, BillRegions((), ("westeurope",)))
        self.assertEqual((found.machines, found.disks, found.covered), (Paid(0, 0), Paid(20.0, 20.0), 0.0))
        found = self.read(rows, BillRegions(("eastus", "westeurope"), ("eastus", "westeurope")))
        self.assertEqual((found.machines, found.disks), (Paid(72.0, 72.0), Paid(20.0, 20.0)))

    def test_a_pricing_model_it_cannot_tell_fails_the_bill(self) -> None:
        """It could be a commitment, so a machine's isn't taken as regular."""
        with self.assertRaisesRegex(
            UnexpectedResponse, r"^unexpected answer: Cost Management names the pricing model Lease$"
        ):
            self.read(bill((72.0, 720.0, "OnDemand", "m-linux"), (45.0, 720.0, "Lease", "m-linux")))

    def test_quantities_in_another_unit_fail_the_bill(self) -> None:
        """7.2 times 100 hours, for $72: at $0.10 an hour they would cost $0.72, and nothing would be a discount.

        With Windows alone, what commitments pay for would be as little. 1.1 times the list, a partner's margin, is no
        other unit, and neither is a Windows machine at 2.9 times its Linux price.
        """
        reason = r"^unexpected answer: Cost Management's quantities are not in the price list's units$"
        for row in (
            (72.0, 7.2, "OnDemand", "m-linux"),
            (45.0, 7.2, "Reservation", "m-windows"),
            (30.0, 0.02, "OnDemand", "d-p10"),
        ):
            with self.assertRaisesRegex(UnexpectedResponse, reason):
                self.read(bill(row))
        self.assertEqual(self.read(bill((79.2, 720.0, "OnDemand", "m-linux"))).machines.ratio, 1.0)
        self.assertEqual(self.read(bill((208.8, 720.0, "OnDemand", "m-windows"))).machines, Paid(0, 0))

    def test_a_bill_that_may_not_be_read_says_why(self) -> None:
        """The sign-in has no role that shows costs, or the enrollment's view charges are off."""
        with self.assertRaisesRegex(AccessDenied, "^access denied$"):
            self.read(failing(COSTS, 'Forbidden({"error":{"code":"RBACAccessDenied","message":"..."}})'))
        with self.assertRaisesRegex(AccessDenied, "^view charges is off$"):
            self.read(failing(COSTS, 'Unauthorized({"error":{"code":"AccountCostDisabled","message":"..."}})'))
