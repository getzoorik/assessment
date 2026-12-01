"""What each bill pays for a dollar of regular price, and the saving with the discounts it has today."""

import unittest
from datetime import datetime, timezone
from typing import Dict, List, Mapping, Tuple, Union

from tests.replay.bills import DAYS
from zoorik.account.billing import (
    Billing,
    BillRegions,
    Bills,
    Paid,
    a_month,
    added,
    bill_days,
    joined,
    read_bills,
    with_discounts,
)
from zoorik.cloud.cli import Window
from zoorik.errors import AccessDenied, AssessmentError, PriceListUnreachable, Throttled
from zoorik.savings import Item, Kind, Place, Saving

SUB = Place("azure", "sub-1", "westeurope", "cluster-1")
OTHER = Place("azure", "sub-2", "westeurope", "cluster-2")
ACCOUNT = Place("aws", "account-1", "eu-west-1", "cluster-3")
NOTHING = Paid(0.0, 0.0)


def row(place: Place, dollars: float) -> Saving:
    """Make a row of one cluster's whole dollars."""
    return Saving("Spare machines", "", "", (Item(Kind.CLUSTER, place.cluster, place, "", dollars),))


def disks(place: Place, *dollars: float) -> Saving:
    """Make the disks' row, of a VM for each figure."""
    return Saving("Disks", "", "", tuple(Item(Kind.VM, f"vm-{usd}", place, "", usd) for usd in dollars))


def bills(read: Mapping[Tuple[str, str], Billing], *unread: str) -> Bills:
    """Make the bills of 14 October to 12 November."""
    return Bills(DAYS, read, unread)


def bill(machines: Paid, disk: Paid = NOTHING, covered: float = 0.0) -> Billing:
    """Make one bill."""
    return Billing(machines, disk, covered)


class Reader:
    """A BillReader that answers from a table, and keeps what it was asked for."""

    def __init__(self, answers: Mapping[str, Union[Billing, AssessmentError]]) -> None:
        """Answer from answers: a bill, or a failure to raise."""
        self._answers = answers
        self.asked: List[Tuple[str, BillRegions, Window]] = []

    def read(self, account: str, regions: BillRegions, days: Window) -> Billing:
        """Keep what was asked for, and give the account's answer."""
        self.asked.append((account, regions, days))
        answer = self._answers[account]
        if isinstance(answer, AssessmentError):
            raise answer
        return answer


class PaidTest(unittest.TestCase):
    """Paid, and the sums of a bill's lines."""

    def test_the_ratio_is_what_is_paid_for_a_dollar_of_regular_price(self) -> None:
        """20 of 40 is 0.5. A bill that pays more than list pays the whole dollar, and so does one with no lines."""
        self.assertEqual(Paid(40.0, 20.0).ratio, 0.5)
        self.assertEqual(Paid(40.0, 46.0).ratio, 1.0)
        self.assertEqual(NOTHING.ratio, 1.0)

    def test_lines_are_added_on_both_sides(self) -> None:
        """40 + 10 at regular prices, 20 + 10 paid."""
        self.assertEqual(added([Paid(40.0, 20.0), Paid(10.0, 10.0)]), Paid(50.0, 30.0))
        self.assertEqual(added([]), NOTHING)

    def test_a_month_of_30_days_is_730_hours(self) -> None:
        """$72 over 720 hours is $73 over 730."""
        self.assertAlmostEqual(a_month(72.0), 73.0, places=9)

    def test_a_region_with_no_prices_leaves_the_others(self) -> None:
        """The price list of one region can't be read: its lines have no price, and the other region's keep theirs."""

        def read(region: str) -> Dict[str, float]:
            if region == "eastus":
                raise PriceListUnreachable("the public price list (prices.azure.com) is not reachable")
            return {f"meter-{region}": 0.2}

        prices = joined(read, ("eastus", "westeurope", "westus"))
        self.assertEqual(prices, {"meter-westeurope": 0.2, "meter-westus": 0.2})


class BillDaysTest(unittest.TestCase):
    """The days a bill is read for."""

    def test_the_30_whole_days_end_3_days_before_the_run(self) -> None:
        """A run on 15 November at 17:20 reads 14 October to 12 November: 18 + 12 = 30 days."""
        days = bill_days(datetime(2026, 11, 15, 17, 20, 31, 5, tzinfo=timezone.utc))
        self.assertEqual(days, DAYS)
        self.assertEqual((days.end - days.start).days, 30)


class ReadBillsTest(unittest.TestCase):
    """read_bills."""

    def test_each_bill_is_read_once_for_the_regions_its_machines_and_disks_are_in(self) -> None:
        """sub-1 has machines in two regions and disks in one; account-1 has machines only."""
        azure = Reader({"sub-1": bill(Paid(40.0, 20.0), covered=73.0), "sub-2": bill(NOTHING, covered=10.0)})
        aws = Reader({"account-1": bill(Paid(10.0, 10.0), covered=5.0)})
        north = Place("azure", "sub-1", "northeurope")
        found = read_bills({"azure": azure, "aws": aws}, [SUB, north, SUB, ACCOUNT, OTHER], [SUB, SUB], DAYS)
        self.assertEqual(
            azure.asked,
            [
                ("sub-1", BillRegions(("northeurope", "westeurope"), ("westeurope",)), DAYS),
                ("sub-2", BillRegions(("westeurope",), ()), DAYS),
            ],
        )
        self.assertEqual(aws.asked, [("account-1", BillRegions(("eu-west-1",), ()), DAYS)])
        self.assertEqual(found.days, DAYS)
        self.assertEqual(found.unread, ())
        self.assertEqual(found.read["azure", "sub-1"], bill(Paid(40.0, 20.0), covered=73.0))

    def test_what_commitments_pay_for_is_added_for_each_cloud(self) -> None:
        """73 + 10 on Azure, 5 on AWS, and nothing on a cloud with no bill."""
        read = {
            ("azure", "sub-1"): bill(NOTHING, covered=73.0),
            ("azure", "sub-2"): bill(NOTHING, covered=10.0),
            ("aws", "account-1"): bill(NOTHING, covered=5.0),
        }
        self.assertEqual(bills(read).covered("azure"), 83.0)
        self.assertEqual(bills(read).covered("aws"), 5.0)
        self.assertEqual(bills({}).covered("aws"), 0.0)

    def test_bills_that_cannot_be_read_are_named_by_their_reason_once(self) -> None:
        """Two subscriptions refuse, one is throttled, and the account refuses; the fifth bill is read all the same."""
        throttled = Throttled("Azure is throttling requests; try again later")
        azure = Reader(
            {
                "sub-1": AccessDenied("access denied"),
                "sub-2": throttled,
                "sub-3": AccessDenied("access denied"),
                "sub-4": bill(Paid(40.0, 20.0)),
            }
        )
        aws = Reader({"account-1": AccessDenied("access denied")})
        places = [Place("azure", f"sub-{n}", "westeurope") for n in (1, 2, 3, 4)]
        found = read_bills({"azure": azure, "aws": aws}, [*places, ACCOUNT], [], DAYS)
        self.assertEqual(
            found.unread,
            (
                "Billing of 1 AWS account not read (access denied): it counts with no discount",
                "Billing of 2 subscriptions not read (access denied): they count with no discount",
                "Billing of 1 subscription not read (Azure is throttling requests; try again later): "
                "it counts with no discount",
            ),
        )
        self.assertEqual(found.read, {("azure", "sub-4"): bill(Paid(40.0, 20.0))})
        self.assertEqual(found.covered("azure"), 0.0)

    def test_a_bill_with_nothing_that_has_a_list_price_counts_as_unread(self) -> None:
        """One figure is enough: sub-1 has machines, sub-2 disks, sub-3 what commitments pay for, and sub-4 nothing.

        Its lines may have names this doesn't know, so they can't say that nothing is paid for with a commitment.
        """
        read = {
            "sub-1": bill(Paid(40.0, 20.0)),
            "sub-2": bill(NOTHING, Paid(40.0, 20.0)),
            "sub-3": bill(NOTHING, covered=73.0),
            "sub-4": bill(NOTHING),
        }
        places = [Place("azure", account, "westeurope") for account in read]
        found = read_bills({"azure": Reader(read)}, places, [], DAYS)
        self.assertEqual([account for _, account in found.read], ["sub-1", "sub-2", "sub-3"])
        self.assertEqual(
            found.unread, ("Billing of 1 subscription shows nothing with a list price: it counts with no discount",)
        )


class WithDiscountsTest(unittest.TestCase):
    """with_discounts."""

    def test_the_saving_is_worth_what_the_bill_pays_for_it(self) -> None:
        """4 machines cost $40 at regular prices and $20 on the bill: a saving of $40 is worth 40 x 0.5 = $20."""
        found = with_discounts([row(SUB, 40.0)], [], bills({("azure", "sub-1"): bill(Paid(40.0, 20.0))}))
        self.assertEqual(found.month, 20)
        self.assertEqual(found.line, "With your current discounts: $20 a month.")
        self.assertEqual(
            found.assumption,
            "Your bill pays 50 cents for each dollar of regular price, and the discount stays the same on the "
            "machines that are left (14 Oct to 12 Nov).",
        )
        self.assertEqual(found.unread, ())

    def test_disks_have_their_own_discount(self) -> None:
        """40 x 0.5 + 30 at list = $50 of the $70, 71 cents of each dollar."""
        read = {("azure", "sub-1"): bill(Paid(40.0, 20.0), Paid(60.0, 60.0))}
        found = with_discounts([row(SUB, 40.0)], [disks(SUB, 10.0, 20.0)], bills(read))
        self.assertEqual(found.month, 50)
        self.assertIn("Your bill pays 71 cents for each dollar", found.assumption)
        # The machines at list and the disks at a third: 40 + 30 / 3 = $50.
        read = {("azure", "sub-1"): bill(Paid(40.0, 40.0), Paid(60.0, 20.0))}
        self.assertEqual(with_discounts([row(SUB, 40.0)], [disks(SUB, 10.0, 20.0)], bills(read)).month, 50)

    def test_each_thing_is_worth_what_its_own_bill_pays(self) -> None:
        """Two rows on three bills: (100 + 20) x 0.5 + 60 x 0.25 + 80 = 60 + 15 + 80 = $155 of $260."""
        read = {
            ("azure", "sub-1"): bill(Paid(200.0, 100.0)),
            ("azure", "sub-2"): bill(Paid(100.0, 25.0)),
            ("aws", "account-1"): bill(Paid(100.0, 100.0)),
        }
        rows = [row(SUB, 100.0), row(OTHER, 60.0), row(ACCOUNT, 80.0), row(SUB, 20.0)]
        self.assertEqual(with_discounts(rows, [], bills(read)).month, 155)

    def test_no_discount_is_no_second_line(self) -> None:
        """A bill at list, one that pays more, and one that isn't read: the saving stays $40, at 100 cents a dollar."""
        for paid in (40.0, 46.0):
            found = with_discounts([row(SUB, 40.0)], [], bills({("azure", "sub-1"): bill(Paid(40.0, paid))}))
            self.assertEqual((found.month, found.line, found.assumption, found.unread), (40, "", "", ()))
        unread = "Billing of 1 subscription not read (access denied): it counts with no discount"
        found = with_discounts([row(SUB, 40.0)], [], bills({}, unread))
        self.assertEqual((found.month, found.line, found.assumption, found.unread), (40, "", "", (unread,)))

    def test_a_discount_of_less_than_half_a_dollar_is_no_second_line(self) -> None:
        """40 x 0.99 = 39.6 rounds to the same $40; 40 x 0.98 = 39.2 rounds to $39."""
        for paid, month, shown in ((99.0, 40, False), (98.0, 39, True)):
            found = with_discounts([row(SUB, 40.0)], [], bills({("azure", "sub-1"): bill(Paid(100.0, paid))}))
            self.assertEqual((found.month, bool(found.line)), (month, shown))

    def test_the_second_figure_never_passes_the_first(self) -> None:
        """Two disk rows of $10.40 are $10 each, $20 in all; their 20.80 at list, rounded once, would be $21."""
        rows = [disks(SUB, 10.4), disks(SUB, 10.4)]
        found = with_discounts([], rows, bills({("azure", "sub-1"): bill(NOTHING, Paid(50.0, 50.0))}))
        self.assertEqual((found.month, found.line), (20, ""))
        # At 98 cents they are worth 20.384, the $20 that the report says already.
        found = with_discounts([], rows, bills({("azure", "sub-1"): bill(NOTHING, Paid(50.0, 49.0))}))
        self.assertEqual((found.month, found.line), (20, ""))
        # At half of list they are worth 20.80 x 0.5 = $10.40, 50 cents of each dollar.
        found = with_discounts([], rows, bills({("azure", "sub-1"): bill(NOTHING, Paid(50.0, 25.0))}))
        self.assertEqual(found.month, 10)
        self.assertIn("Your bill pays 50 cents for", found.assumption)

    def test_rows_that_round_up_are_no_discount(self) -> None:
        """Two disk rows of $10.50 are $11 each, $22 in all; their 21.00 at list, rounded once, is no discount.

        At 96 cents they are worth 21.00 x 0.96 = 20.16, $20, which is one.
        """
        rows = [disks(SUB, 10.5), disks(SUB, 10.5)]
        found = with_discounts([], rows, bills({("azure", "sub-1"): bill(NOTHING, Paid(50.0, 50.0))}))
        self.assertEqual((found.month, found.line, found.assumption), (22, "", ""))
        found = with_discounts([], rows, bills({("azure", "sub-1"): bill(NOTHING, Paid(50.0, 48.0))}))
        self.assertEqual(found.line, "With your current discounts: $20 a month.")

    def test_a_discount_never_costs_the_whole_dollar(self) -> None:
        """$10,000 at 99.6 cents is $9,960: the line says 99 cents, never 100. At 1 cent, a dollar costs 1 cent."""
        found = with_discounts([row(SUB, 10000.0)], [], bills({("azure", "sub-1"): bill(Paid(1000.0, 996.0))}))
        self.assertEqual(found.month, 9960)
        self.assertIn("Your bill pays 99 cents for", found.assumption)
        found = with_discounts([row(SUB, 10000.0)], [], bills({("azure", "sub-1"): bill(Paid(1000.0, 10.0))}))
        self.assertEqual(found.line, "With your current discounts: $100 a month.")
        self.assertIn("Your bill pays 1 cent for", found.assumption)

    def test_a_bill_that_prices_nothing_a_saving_is_on_is_named(self) -> None:
        """sub-1's bill prices no machine, sub-2's and account-1's no disk: both count with no discount, and say so.

        40 + 100 x 0.5 + 30 + 20 + 10 = $150 of $200. A bill that isn't read is named apart, and sub-2's disks aren't
        named where no saving is on them.
        """
        read = {
            ("azure", "sub-1"): bill(NOTHING, Paid(60.0, 60.0)),
            ("azure", "sub-2"): bill(Paid(100.0, 50.0)),
            ("aws", "account-1"): bill(Paid(10.0, 10.0)),
        }
        machines = [row(SUB, 40.0), row(OTHER, 100.0)]
        found = with_discounts(machines, [disks(SUB, 30.0), disks(OTHER, 20.0), disks(ACCOUNT, 10.0)], bills(read))
        self.assertEqual(found.month, 150)
        self.assertEqual(
            found.unread,
            (
                "Billing of 1 subscription shows no regular machine with a list price: "
                "its machines count with no discount",
                "Billing of 1 AWS account shows no disk with a list price: its disks count with no discount",
                "Billing of 1 subscription shows no disk with a list price: its disks count with no discount",
            ),
        )
        read = {("azure", "sub-1"): bill(NOTHING), ("azure", "sub-2"): bill(NOTHING)}
        unread = "Billing of 1 AWS account not read (access denied): it counts with no discount"
        self.assertEqual(
            with_discounts([*machines, row(ACCOUNT, 5.0)], [], bills(read, unread)).unread,
            (
                unread,
                "Billing of 2 subscriptions shows no regular machine with a list price: "
                "their machines count with no discount",
            ),
        )
        self.assertEqual(with_discounts([], [disks(OTHER, 20.0)], bills({})).unread, ())


if __name__ == "__main__":
    unittest.main()
