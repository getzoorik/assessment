"""An account's bill, from Cost Explorer, at the regular prices of the AWS Price List."""

import json
from typing import Dict, List, Sequence, Tuple

from tests.replay.bills import COMPUTE, DAYS, cost_and_usage, cost_month
from tests.replay.recording import Call
from tests.unit.clis import CloudTestCase, answer, aws, failing
from zoorik.account.aws_billing import AwsBills
from zoorik.account.billing import Billing, BillRegions, Paid
from zoorik.cloud.aws import AwsCli
from zoorik.cloud.started import StartedCommands
from zoorik.errors import AccessDenied, UnexpectedResponse
from zoorik.pricing.aws_ebs import AwsEbsPrices
from zoorik.pricing.machines import AwsMachinePrices

HERE = BillRegions(("eu-west-1",), ("eu-west-1",))
XLARGE = "EU-BoxUsage:m6i.xlarge"
USED = cost_and_usage(COMPUTE, ["Usage"], ["USAGE_TYPE", "OPERATION"])
COMMITTED = cost_and_usage(COMPUTE, ["DiscountedUsage", "SavingsPlanCoveredUsage"], ["USAGE_TYPE", "OPERATION"])
OTHER = cost_and_usage("EC2 - Other", ["Usage"], ["USAGE_TYPE"])
# A line of the bill: its usage type, its operation ("" where the read doesn't ask), its quantity, unit and cost.
Line = Tuple[str, str, str, str, str]


def bill(used: Sequence[Line], committed: Sequence[Line] = (), other: Sequence[Line] = ()) -> List[Call]:
    """Make the three reads of an account's bill, each in one month."""
    reads = ((USED, used), (COMMITTED, committed), (OTHER, other))
    return [answer(argv, {"ResultsByTime": [month(lines)]}) for argv, lines in reads]


def month(lines: Sequence[Line]) -> Dict[str, object]:
    """Make the month of one read."""
    return cost_month(
        [
            ((usage, operation) if operation else (usage,), quantity, unit, paid)
            for usage, operation, quantity, unit, paid in lines
        ]
    )


def price_list(terms: Dict[str, str], *prices: Tuple[Dict[str, str], str, str]) -> Call:
    """Make a read of the Price List, of products of attributes with a price in a unit."""
    filters = json.dumps(
        [{"Type": "TERM_MATCH", "Field": field, "Value": value} for field, value in terms.items()],
    )
    listed = ("pricing", "get-products", "--service-code", "AmazonEC2", "--format-version", "aws_v1")
    items = [
        json.dumps(
            {
                "product": {"attributes": attributes},
                "terms": {
                    "OnDemand": {"term": {"priceDimensions": {"d": {"unit": unit, "pricePerUnit": {"USD": usd}}}}}
                },
            }
        )
        for attributes, unit, usd in prices
    ]
    return answer(aws(*listed, "--filters", filters, "--region", "us-east-1"), {"PriceList": items})


LINUX_TERMS = {
    "regionCode": "eu-west-1",
    "operatingSystem": "Linux",
    "tenancy": "Shared",
    "preInstalledSw": "NA",
    "capacitystatus": "Used",
    "operation": "RunInstances",
}
WINDOWS_TERMS = {
    **LINUX_TERMS,
    "operatingSystem": "Windows",
    "operation": "RunInstances:0002",
    "licenseModel": "No License required",
}
MACHINE = {"instanceType": "m6i.xlarge", "usagetype": XLARGE}
# An m6i.xlarge machine costs $0.20 an hour, and $0.40 with Windows.
LINUX_LIST = price_list(LINUX_TERMS, (MACHINE, "Hrs", "0.2000000000"))
WINDOWS_LIST = price_list(WINDOWS_TERMS, (MACHINE, "Hrs", "0.4000000000"))
# gp3 costs $0.088 a GB, $0.0055 an IOPS and $40.96 a GiB/s, and io2 $0.138 a GB, which the list calls a GB-month.
EBS_LISTS = [
    price_list(
        {"regionCode": "eu-west-1", "productFamily": "Storage"},
        ({"volumeApiName": "gp3", "usagetype": "EU-EBS:VolumeUsage.gp3"}, "GB-Mo", "0.0880000000"),
        ({"volumeApiName": "io2", "usagetype": "EU-EBS:VolumeUsage.io2"}, "GB-month", "0.1380000000"),
    ),
    price_list(
        {"regionCode": "eu-west-1", "productFamily": "System Operation"},
        ({"volumeApiName": "gp3", "usagetype": "EU-EBS:VolumeP-IOPS.gp3"}, "IOPS-Mo", "0.0055000000"),
    ),
    price_list(
        {"regionCode": "eu-west-1", "productFamily": "Provisioned Throughput"},
        ({"volumeApiName": "gp3", "usagetype": "EU-EBS:VolumeP-Throughput.gp3"}, "GiBps-mo", "40.9600000000"),
    ),
]


class AwsBillsTest(CloudTestCase):
    """AwsBills."""

    def read(self, calls: Sequence[Call], regions: BillRegions = HERE) -> Billing:
        """Read the account's bill from calls."""
        host, self.runner = self.host(calls)
        cli = AwsCli(host, StartedCommands())
        return AwsBills(cli, AwsMachinePrices(cli, self.clock), AwsEbsPrices(cli)).read("account-one", regions, DAYS)

    def test_a_bill_gives_what_is_paid_for_machines_and_disks(self) -> None:
        """Two machines on demand, one on a Reserved Instance and half a month of one on a Savings Plan.

        Regular: (1,440 + 720 + 360) x 0.20 = 288 + 144 + 72 = $504; paid 288 + 90 + 45 = $423. Covered: 144 + 72 =
        216 in 720 hours, 216 x 730 / 720 = $219 a month. Disks: 1,000 x 0.088 + 2,000 x 0.0055 + 0.25 x 40.96 +
        100 x 0.138 = 88 + 11 + 10.24 + 13.80 = $123.04, paid 80 + 10 + 10.24 + 13.80 = $114.04.
        """
        calls = bill(
            [(XLARGE, "RunInstances", "1440.0000000000", "Hrs", "288.0000000000")],
            [(XLARGE, "RunInstances", "720", "Hrs", "90"), (XLARGE, "RunInstances", "360", "Hrs", "45")],
            [
                ("EU-EBS:VolumeUsage.gp3", "", "1000", "GB-Mo", "80"),
                ("EU-EBS:VolumeP-IOPS.gp3", "", "2000", "IOPS-Mo", "10"),
                ("EU-EBS:VolumeP-Throughput.gp3", "", "0.25", "GiBps-Mo", "10.24"),
                ("EU-EBS:VolumeUsage.io2", "", "100", "GB-Mo", "13.8"),
                ("EU-NatGateway-Hours", "", "720", "Hrs", "34.56"),
            ],
        )
        found = self.read([*calls, LINUX_LIST, *EBS_LISTS])
        self.assertAlmostEqual(found.machines.regular, 504.0, places=9)
        self.assertAlmostEqual(found.machines.paid, 423.0, places=9)
        self.assertAlmostEqual(found.covered, 219.0, places=9)
        self.assertAlmostEqual(found.disks.regular, 123.04, places=9)
        self.assertAlmostEqual(found.disks.paid, 114.04, places=9)
        asked = [argv for argv in self.runner.argvs if argv[1] == "ce"]
        self.assertEqual(asked, [USED, COMMITTED, OTHER])

    def test_what_a_commitment_pays_for_is_valued_with_its_own_system(self) -> None:
        """Every operation but Windows's is at the Linux price: 720 x 0.20 for Linux and for Red Hat, 720 x 0.40.

        144 + 144 + 288 = 576 in 720 hours, 576 x 730 / 720 = $584. The ratio is of the Linux machines alone, whose
        price holds nothing else: 144 on demand and 144 covered, for 144 + 90 paid.
        """
        calls = bill(
            [
                (XLARGE, "RunInstances", "720", "Hrs", "144"),
                (XLARGE, "RunInstances:0010", "720", "Hrs", "180"),
                (XLARGE, "RunInstances:0002", "720", "Hrs", "288"),
                ("EU-SpotUsage:m6i.xlarge", "RunInstances", "720", "Hrs", "50"),
                ("EU-DedicatedUsage:m6i.xlarge", "RunInstances", "720", "Hrs", "160"),
            ],
            [
                (XLARGE, "RunInstances", "720", "Hrs", "90"),
                (XLARGE, "RunInstances:0010", "720", "Hrs", "126"),
                (XLARGE, "RunInstances:0002", "720", "Hrs", "234"),
            ],
        )
        found = self.read([*calls, LINUX_LIST, WINDOWS_LIST, *EBS_LISTS])
        self.assertEqual((found.machines.regular, found.machines.paid), (288.0, 234.0))
        self.assertAlmostEqual(found.covered, 584.0, places=9)

    def test_only_the_lists_a_bill_needs_are_read(self) -> None:
        """No Windows machine is covered and no disk is looked for: the Linux list is read alone, after the bill.

        Where disks alone are looked for, the machines' list isn't read.
        """
        calls = bill(
            [(XLARGE, "RunInstances", "720", "Hrs", "144"), (XLARGE, "RunInstances:0002", "720", "Hrs", "288")],
            [],
            [("EU-EBS:VolumeUsage.gp3", "", "100", "GB-Mo", "8")],
        )
        found = self.read([*calls, LINUX_LIST], BillRegions(("eu-west-1",), ()))
        self.assertEqual(found, Billing(Paid(144.0, 144.0), Paid(0, 0), 0.0))
        found = self.read([*calls, *EBS_LISTS], BillRegions((), ("eu-west-1",)))
        self.assertEqual((found.machines, found.disks.paid), (Paid(0, 0), 8.0))

    def test_a_usage_type_of_a_region_not_looked_at_is_in_no_figure(self) -> None:
        """us-west-2 has its own usage types: what its commitments pay for is used there, and is no failure here."""
        calls = bill(
            [
                (XLARGE, "RunInstances", "720", "Hrs", "144"),
                ("USW2-BoxUsage:m6i.xlarge", "RunInstances", "9", "Hrs", "1"),
            ],
            [("USW2-BoxUsage:m6i.xlarge", "RunInstances", "720", "Hrs", "90")],
        )
        found = self.read([*calls, LINUX_LIST, *EBS_LISTS])
        self.assertEqual(found, Billing(Paid(144.0, 144.0), Paid(0, 0), 0.0))

    def test_a_region_whose_price_list_cannot_be_read_prices_nothing(self) -> None:
        """The bill is read all the same, and the disks keep their prices."""
        denied = failing(LINUX_LIST.argv, "An error occurred (AccessDeniedException) when calling the GetProducts")
        calls = bill(
            [(XLARGE, "RunInstances", "720", "Hrs", "144")], [], [("EU-EBS:VolumeUsage.gp3", "", "100", "GB-Mo", "8")]
        )
        found = self.read([*calls, denied, *EBS_LISTS])
        self.assertEqual(found.machines, Paid(0, 0))
        self.assertEqual((round(found.disks.regular, 9), found.disks.paid), (8.8, 8.0))

    def test_a_disks_quantity_in_another_unit_is_in_no_figure(self) -> None:
        """100 GB as 72,000 GB-Hours, or throughput in MiB/s, isn't what the price is for; one with no unit is.

        2,000 x 0.0055 + 100 x 0.138 = 11 + 13.80 = $24.80; paid 10 + 13.80 = $23.80.
        """
        disks = [
            ("EU-EBS:VolumeUsage.gp3", "", "72000", "GB-Hours", "8.8"),
            ("EU-EBS:VolumeP-Throughput.gp3", "", "256", "MiBps-Mo", "10.24"),
            ("EU-EBS:VolumeP-IOPS.gp3", "", "2000", "N/A", "10"),
            ("EU-EBS:VolumeUsage.io2", "", "100", "GB-Month", "13.8"),
        ]
        found = self.read([*bill([], [], disks), LINUX_LIST, *EBS_LISTS])
        self.assertEqual((round(found.disks.regular, 9), round(found.disks.paid, 9)), (24.8, 23.8))

    def test_machines_counted_in_another_unit_fail_the_bill(self) -> None:
        """What commitments pay for would be left out, as if there were none; hours with no unit are hours."""
        minutes = [(XLARGE, "RunInstances", "43200", "Minutes", "90")]
        reason = r"^unexpected answer: Cost Explorer counts the hours of machines in Minutes$"
        for calls in (bill([], minutes), bill(minutes)):
            with self.assertRaisesRegex(UnexpectedResponse, reason):
                self.read([*calls, LINUX_LIST, *EBS_LISTS])
        hours = [(XLARGE, "RunInstances", "720", "N/A", "90")]
        found = self.read([*bill([], hours), LINUX_LIST, *EBS_LISTS])
        self.assertEqual((found.machines, round(found.covered, 9)), (Paid(144.0, 90.0), 146.0))

    def test_reserved_capacity_no_machine_uses_is_covered_at_its_machines_price(self) -> None:
        """Once nothing is reserved, what pays for it moves to the machines: 720 x 0.20 = $144, and 720 x 0.40 = $288.

        432 in 720 hours, 432 x 730 / 720 = $438. It is no machine at work, so the ratio is the machine's: 144 of 144.
        """
        unused = "EU-UnusedBox:m6i.xlarge"
        calls = bill(
            [(XLARGE, "RunInstances", "720", "Hrs", "144"), (unused, "RunInstances", "720", "Hrs", "130")],
            [(unused, "RunInstances", "720", "Hrs", "90"), (unused, "RunInstances:0002", "720", "Hrs", "234")],
        )
        found = self.read([*calls, LINUX_LIST, WINDOWS_LIST, *EBS_LISTS])
        self.assertEqual(found.machines, Paid(144.0, 144.0))
        self.assertAlmostEqual(found.covered, 438.0, places=9)

    def test_commitments_that_pay_for_dedicated_machines_alone_cover_none_of_the_others(self) -> None:
        """Dedicated machines and hosts have prices of their own, so nothing of theirs is in a figure."""
        calls = bill(
            [(XLARGE, "RunInstances", "720", "Hrs", "144")],
            [("EU-DedicatedUsage:m6i.xlarge", "RunInstances", "720", "Hrs", "100")],
        )
        found = self.read([*calls, LINUX_LIST, *EBS_LISTS])
        self.assertEqual(found, Billing(Paid(144.0, 144.0), Paid(0, 0), 0.0))
        for other in ("EU-HostUsage:m6i", "EU-UnusedDed:m6i.xlarge"):
            calls = bill([], [(other, "RunInstances", "720", "Hrs", "900")])
            self.assertEqual(self.read([*calls, LINUX_LIST, *EBS_LISTS]).covered, 0.0)

    def test_commitments_that_name_no_machine_fail_the_bill(self) -> None:
        """A name this rule doesn't know must not pass as an account with no commitments."""
        calls = bill(
            [(XLARGE, "RunInstances", "720", "Hrs", "144")],
            [("EU-HeavyUsage:m6i.xlarge", "RunInstances", "720", "Hrs", "90")],
        )
        reason = r"^unexpected answer: Cost Explorer names no machine its commitments pay for$"
        with self.assertRaisesRegex(UnexpectedResponse, reason):
            self.read([*calls, LINUX_LIST, *EBS_LISTS])

    def test_a_bill_that_may_not_be_read_says_why(self) -> None:
        """The sign-in has no ce:GetCostAndUsage."""
        denied = "An error occurred (AccessDeniedException) when calling the GetCostAndUsage operation: not authorized"
        with self.assertRaisesRegex(AccessDenied, "^access denied$"):
            self.read([failing(USED, denied)])
