"""The machines that run all day at their regular price, and what committing to them for a year saves."""

import unittest
from dataclasses import replace
from typing import Any, List, Mapping, Optional, Sequence

from tests.replay.bills import DAYS
from tests.replay.fake_cloud import CapturingConsole
from tests.unit.account import VIRGINIA
from tests.unit.vms import Prices, Types, VmUses, machine
from zoorik.account.billing import Billing, Bills, Paid
from zoorik.account.commitment import always_on, one_year
from zoorik.account.machines import CloudMachines
from zoorik.account.model import Stays
from zoorik.account.running import Running
from zoorik.cloud.keys import AWS, AZURE
from zoorik.errors import PriceListUnreachable
from zoorik.pricing.machines import AllDay, Capacity, Committed, System
from zoorik.savings import Item, Kind, Place, Saving

D4S, M5 = "Standard_D4s_v5", "m5.large"
# East US's prices on 1 Dec 2026: a 1-year reservation is $1,038 a year, and pays for no Windows licence.
RESERVED = Committed(0.192, 1038 / 8760)
PRICES = {
    AZURE: Prices({}, {D4S: RESERVED, f"Windows {D4S}": RESERVED}),
    AWS: Prices({}, {M5: Committed(0.096, 0.0605), f"Windows {M5}": Committed(0.188, 0.1525)}),
}


def line(kind: str = D4S, count: int = 1, cloud: str = AZURE, region: str = "eastus", windows: bool = False) -> AllDay:
    """Make machines that run all day."""
    return AllDay(cloud, region, kind, count, System.WINDOWS if windows else System.LINUX)


def bills(covered: float = 0.0, cloud: str = AZURE, unread: Sequence[str] = ()) -> Bills:
    """Make the bills of one subscription or account, whose commitments pay for covered dollars a month."""
    nothing = Paid(0.0, 0.0)
    return Bills(DAYS, {(cloud, "one"): Billing(nothing, nothing, covered)}, tuple(unread), {})


def counted(
    *machines: AllDay, covered: Optional[Bills] = None, prices: Optional[Mapping[str, Prices]] = None
) -> Saving:
    """Give the row of machines."""
    found = {cloud: CloudMachines(each, Types(), VmUses({})) for cloud, each in (prices or PRICES).items()}
    return one_year(machines, found, covered or bills(), CapturingConsole().part("Account"))


def dollars(saving: Saving) -> List[float]:
    """Give what each item saves."""
    return [item.dollars for item in saving.items]


class OneYearTest(unittest.TestCase):
    """one_year."""

    def test_machines_of_one_type_are_one_item(self) -> None:
        """One is 0.192 x 730 = $140.16 a month, and 1,038 / 12 = $86.50 reserved: 3 x 53.66 = $160.98."""
        items = (Item(Kind.TYPE, f"3 \xd7 {D4S}", Place(AZURE, "", "eastus"), "", 160.98),)
        expected = Saving(
            "A 1-year commitment",
            "these machines run all year, and have no commitment where the last 7 days on the bill show none",
            "Buy 1-year reservations (Azure; a savings plan for the sizes that have none) "
            "or a 1-year EC2 Instance Savings Plan (AWS), nothing upfront.",
            items,
        )
        self.assertEqual(counted(line(count=3)), expected)

    def test_they_are_added_up_whichever_part_of_the_run_they_are_of(self) -> None:
        """A type is one however its name is written; another region's, and another system's, are items of their own."""
        row = counted(line(count=2), line(D4S.lower()), line(count=1, region="westus2"), line(count=1, windows=True))
        self.assertEqual(
            [(item.name, item.place.region, item.change, item.dollars) for item in row.items],
            [
                (f"3 \xd7 {D4S}", "eastus", "", 160.98),
                (f"1 \xd7 {D4S}", "eastus", "with Windows", 53.66),
                (f"1 \xd7 {D4S}", "westus2", "", 53.66),
            ],
        )

    def test_a_number_of_machines_has_its_separators(self) -> None:
        """1,200 x 53.66 = $64,392."""
        (item,) = counted(line(count=1200)).items
        self.assertEqual((item.name, item.dollars), (f"1,200 \xd7 {D4S}", 64392.0))

    def test_on_aws_a_commitment_pays_for_windows_too(self) -> None:
        """(0.096 - 0.0605) x 730 = $25.915, $25.92, and (0.188 - 0.1525) x 730 the same, each at its own price."""
        row = counted(line(M5, 1, AWS, "us-east-1"), line(M5, 1, AWS, "us-east-1", windows=True))
        self.assertEqual([(item.change, item.dollars) for item in row.items], [("", 25.92), ("with Windows", 25.92)])

    def test_a_commitment_that_lowers_nothing_is_not_counted(self) -> None:
        """Its price is the regular one, or above it, whatever today's commitments pay for."""
        for hourly, covered in ((0.192, 0.0), (0.2, 0.0), (0.2, 1000.0)):
            prices = {AZURE: Prices({}, {D4S: Committed(0.192, hourly)})}
            with self.subTest((hourly, covered)):
                self.assertEqual(counted(line(), covered=bills(covered), prices=prices).items, ())

    def test_machines_without_a_1_year_price_are_named(self) -> None:
        """Each of them, by the reason; so are those of a region whose price list can't be read."""
        row = counted(line("Standard_X", 2), line("Standard_Y"), line())
        texts = (
            "2 machines not counted: no 1-year price for Standard_X in eastus",
            "1 machine not counted: no 1-year price for Standard_Y in eastus",
        )
        self.assertEqual((set(row.unread), dollars(row)), (set(texts), [53.66]))
        failing = {AZURE: Prices({}, failing=PriceListUnreachable("no answer"))}
        text = "1 machine not counted: price list not readable for eastus: no answer"
        self.assertEqual(counted(line(), prices=failing).unread, (text,))


class CoveredTest(unittest.TestCase):
    """What today's commitments pay for is taken off before anything is counted."""

    def test_what_they_pay_for_saves_nothing_more(self) -> None:
        """Three machines are $420.48, of which a reservation saves 53.66 / 140.16 = 0.382848.

        Of $140.16 covered, 280.32 are left: $107.32; of $200, 220.48: $84.41; of $500, nothing.
        """
        for covered, left in ((0.0, [160.98]), (140.16, [107.32]), (200.0, [84.41]), (420.48, []), (500.0, [])):
            with self.subTest(covered):
                self.assertEqual(dollars(counted(line(count=3), covered=bills(covered))), left)

    def test_they_pay_for_what_saves_the_largest_share_first(self) -> None:
        """Whichever order the machines come in, and however much they save.

        Two machines of $292 (0.4 x 730) of which half is saved, five of $73 (0.1 x 730) of which a fifth is. Of $300,
        the first two keep 584 - 300 = 284, half of it $142, and the five save 365 x 0.2 = $73. Of $700, the first keep
        nothing, and the five 365 - 116 = 249 x 0.2 = $49.80.
        """
        prices = {AZURE: Prices({}, {"half": Committed(0.4, 0.2), "fifth": Committed(0.1, 0.08)})}
        two, five = line("half", 2), line("fifth", 5)
        for machines in ((two, five), (five, two)):
            for covered, left in ((300.0, [142.0, 73.0]), (700.0, [49.8])):
                with self.subTest((machines[0].kind, covered)):
                    self.assertEqual(dollars(counted(*machines, covered=bills(covered), prices=prices)), left)

    def test_machines_of_one_share_are_paid_for_in_one_order(self) -> None:
        """By region, then by type: $140.16 are the first one's."""
        for machines in ((line(), line(region="westus2")), (line(region="westus2"), line())):
            (left,) = counted(*machines, covered=bills(140.16)).items
            self.assertEqual((left.place.region, left.dollars), ("westus2", 53.66))
        prices = {AZURE: Prices({}, {"one": RESERVED, "two": RESERVED})}
        for machines in ((line("one"), line("two")), (line("two"), line("one"))):
            (left,) = counted(*machines, covered=bills(140.16), prices=prices).items
            self.assertEqual(left.name, "1 \xd7 two")

    def test_the_windows_licence_is_none_of_what_they_pay_for_on_azure(self) -> None:
        """$140.16 of the machine is covered, all that a reservation pays for."""
        self.assertEqual(dollars(counted(line(windows=True), covered=bills(140.16))), [])

    def test_one_clouds_commitments_pay_for_nothing_of_the_others(self) -> None:
        """The whole of AWS's m5.large is covered, and of Azure's machine nothing."""
        row = counted(line(), line(M5, 1, AWS, "us-east-1"), covered=bills(70.08, AWS))
        self.assertEqual([(item.name, item.dollars) for item in row.items], [(f"1 \xd7 {D4S}", 53.66)])

    def test_bills_that_were_not_read_are_named(self) -> None:
        """Their machines count with no discount; where there are no machines, nothing is said."""
        text = "Billing of 1 subscription not read (access denied): it counts with no discount"
        row = counted(line(), line("Standard_X"), covered=bills(unread=[text]))
        reason = "1 machine not counted: no 1-year price for Standard_X in eastus"
        self.assertEqual((dollars(row), row.unread), ([53.66], (reason, text)))
        self.assertEqual(counted(covered=bills(unread=[text])).unread, ())


class AssumptionTest(unittest.TestCase):
    """What the row says it takes for granted of the commitments that the machines have today."""

    def said(self, read: Sequence[str], missing: Mapping[str, int]) -> str:
        """Give what the row of an Azure machine says, where a bill of these clouds was read and others weren't."""
        bill = Billing(Paid(0.0, 0.0), Paid(0.0, 0.0), 0.0)
        return counted(line(), covered=Bills(DAYS, {(cloud, "one"): bill for cloud in read}, (), missing)).assumption

    def test_every_bill_was_read(self) -> None:
        """AWS's bill is of no machine here."""
        shown = "these machines run all year, and have no commitment where the last 7 days on the bill show none"
        self.assertEqual(self.said([AZURE], {}), shown)
        self.assertEqual(self.said([AZURE], {AWS: 1}), shown)

    def test_some_bills_were_read(self) -> None:
        """The others' machines are taken to have none."""
        expected = (
            "these machines run all year, and have no commitment where the last 7 days on the bill show none; "
            "the bill of 2 subscriptions wasn't read, so the machines there are taken to have no commitment today"
        )
        self.assertEqual(self.said([AZURE], {AZURE: 2}), expected)

    def test_no_bill_was_read(self) -> None:
        """No bill shows anything, so none is spoken of; AWS's was read, and is of no machine here."""
        expected = (
            "these machines run all year; "
            "the bill of 1 subscription wasn't read, so the machines there are taken to have no commitment today"
        )
        self.assertEqual(self.said([], {AZURE: 1}), expected)
        self.assertEqual(self.said([AWS], {AZURE: 1}), expected)


class AlwaysOnTest(unittest.TestCase):
    """always_on."""

    def runs(self, hours: float = 336, **changes: Any) -> Running:
        """Make a VM that ran some of the window's hours."""
        return Running(machine("one", D4S, **changes), D4S, 0.192, hours)

    def test_a_vm_that_runs_all_day(self) -> None:
        """Of the type that the rows before leave it at; its Windows is part of it."""
        today = self.runs()
        windows = self.runs(windows=True, linux=False, place=VIRGINIA)
        moved = replace(today, kind="Standard_D4as_v5")
        self.assertEqual(
            always_on([today, windows, moved]),
            [line(), line(D4S, 1, AWS, "us-east-1", windows=True), line("Standard_D4as_v5")],
        )

    def test_all_but_3_of_the_hours_are_all_of_them(self) -> None:
        """A VM that ran 320 of 336 hours is charged for fewer than a commitment pays for."""
        for hours, found in ((336, 1), (333, 1), (332.9, 0), (320, 0)):
            with self.subTest(hours):
                self.assertEqual(len(always_on([self.runs(hours)])), found)

    def test_a_vm_whose_price_or_type_may_be_another_tomorrow_is_not_one(self) -> None:
        """One on spot, and one that was made or resized in the window."""
        self.assertEqual(always_on([self.runs(capacity=Capacity.SPOT), self.runs(new=True)]), [])

    def test_a_vm_that_a_schedule_turns_off_is_not_one(self) -> None:
        """But a non-production one that can't be turned off is."""
        stays = self.runs(non_production=True, stays=frozenset((Stays.OS_ON_HOST,)))
        self.assertEqual(always_on([self.runs(non_production=True), stays]), [line()])
