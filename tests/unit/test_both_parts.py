"""A made-up report of both parts, drawn whole: page 1, both tables, every item, and what couldn't be read."""

import unittest
from datetime import date
from typing import List

from tests.replay.golden import check, check_structure, pdf_facts, text
from zoorik.cloud.keys import AWS, AZURE
from zoorik.disks.model import DisksResult
from zoorik.kubernetes.model import KubernetesResult
from zoorik.report.blocks import Report
from zoorik.report.closing import closing, unread_rows
from zoorik.report.names import Names
from zoorik.report.part_one import page_one, saved_section
from zoorik.report.part_two import items_section, manual_section
from zoorik.report.parts import DISKS_ROW, Discount, gather
from zoorik.savings import DIRECT, INDIRECT, Item, Kind, Place, Saving

SUBSCRIPTIONS = {"sub-one": "subscription-one"}
AKS = Place(AZURE, "sub-one", "westeurope", "cluster-one")
EKS = Place(AWS, "123456789012", "us-east-1", "cluster-two")
APP = Place(AWS, "123456789012", "us-east-1", "cluster-two", "shop")
EAST = Place(AZURE, "sub-one", "eastus")
VMS = Place(AWS, "123456789012", "us-east-1")
# The names the customer chose, in the items, their places and their texts.
CHOSEN = (
    "subscription-one",
    "123456789012",
    "cluster-one",
    "cluster-two",
    "shop",
    "web",
    "vm-one",
    "old-disk",
    "sql-disk",
    "data-db",
)
METRICS = "metrics of eu-west-1 not read: access denied"
# The clusters' savings: 1,460 + 219 + 146 + 318 = $2,143.
KUBERNETES = (
    Saving(
        "smaller pods, spare machines and one big pool",
        "an app may run in any pool: a pool name in its settings ties it to nothing",
        DIRECT,
        (
            Item(Kind.CLUSTER, "cluster-one", AKS, "", 1100.0),
            Item(Kind.CLUSTER, "cluster-two", EKS, "", 360.0),
        ),
    ),
    Saving("cheaper machine types", "", DIRECT, ()),
    Saving(
        "fewer copies at quiet times",
        "2 copies hold each app for 12 hours a day",
        DIRECT,
        (Item(Kind.CLUSTER, "cluster-one", AKS, "", 219.0),),
    ),
    Saving(
        "pods that nothing recreates",
        "they are created again on other machines",
        INDIRECT,
        (Item(Kind.CLUSTER, "cluster-two", EKS, "", 146.0),),
    ),
    Saving("spot", "", DIRECT, (Item(Kind.CLUSTER, "cluster-one", AKS, "", 318.0),)),
)
# The disks' saving: $176.
DISKS = (Saving(DISKS_ROW, "", DIRECT, (Item(Kind.VM, "vm-one", EAST, "", 176.0),)),)
SCHEDULE = "Set a start and stop schedule: 12 hours, Monday to Friday."
NIGHTS = "nobody uses them outside 12 hours on weekdays"
# The manual steps: 73; 94 + 281.50 = 375.50, or 376; 160.98 + 94.88 = 255.86, or 256; the disks' 220.40, or 220;
# 53.07 + 10 = 63.07, or 63: 73 + 376 + 256 + 220 + 63 = $988.
MANUAL = (
    Saving(
        "Autoscalers in Git, Helm or KEDA",
        "2 copies hold each app for 12 hours a day",
        "Set each minimum to 2 in its own file.",
        (Item(Kind.WORKLOAD, "web", APP, "minimum 6 to 2", 73.0),),
    ),
    # Namespaces from the clusters' pods, and VMs from the account: one row.
    Saving(
        "Non-production off at nights and weekends",
        NIGHTS,
        SCHEDULE,
        (Item(Kind.NAMESPACE, "shop-dev", AKS, "on 60 of 168 hours", 94.0),),
    ),
    Saving(
        "Non-production off at nights and weekends",
        NIGHTS,
        SCHEDULE,
        (Item(Kind.VM, "vm-one", EAST, "on 60 of 168 hours", 281.5),),
    ),
    Saving(
        "A 1-year commitment",
        "these machines run all year",
        "Buy 1-year reservations (Azure; a savings plan for the sizes that have none) "
        "or a 1-year EC2 Instance Savings Plan (AWS), nothing upfront.",
        (
            Item(Kind.TYPE, "3 \xd7 D4s v5", EAST, "", 160.98),
            Item(Kind.TYPE, "2 \xd7 m6i.xlarge", VMS, "", 94.88),
        ),
    ),
    # 40 disks of $3.56, $3.66 and so on to $7.46: 40 x (3.56 + 7.46) / 2 = $220.40.
    Saving(
        "Disks attached to nothing",
        "nobody needs what is on them",
        "Delete them. Take a snapshot of any you are unsure of.",
        tuple(
            Item(
                Kind.DISK,
                f"old-disk-{number:02d}",
                EAST if number % 2 else VMS,
                "made for the volume claim shop/data-db-0" if number == 1 else "",
                3.56 + number / 10,
            )
            for number in range(40)
        ),
        ("no list price for UltraSSD_LRS in westus",),
    ),
    Saving(
        "Cheaper disk types",
        "the next 14 days are like the last 14",
        "Change each disk's type or speed (on Azure, stop the VM first).",
        (
            Item(Kind.DISK, "sql-disk-1", EAST, "P30 to Premium SSD v2, 3,000 IOPS", 53.07),
            Item(Kind.DISK, "sql-disk-2", VMS, "gp2 to gp3, 3,000 IOPS", 10.0),
        ),
        (METRICS,),
    ),
    Saving("Cheaper VM types", "", "Resize each VM.", (), (METRICS, 'the type of "vm-one" is in no offer')),
)
# The customer pays 70 cents for a dollar of the clusters' list price and 83 for one of the disks':
# 2,143 x 0.70 + 176 x 0.83 = 1,500.10 + 146.08 = 1,646.18, or $1,646.
DISCOUNT = Discount(1646, date(2026, 10, 14), date(2026, 11, 12))


def both_parts(names: Names) -> bytes:
    """Draw the made-up report: $4,100 of clusters and $900 of disks today."""
    parts = gather((4100, 900), KUBERNETES, DISKS, MANUAL, DISCOUNT)
    report = Report("Cloud cost assessment", "Azure and AWS", "5 January 2026", "Example footer")
    page_one(report, parts, "What is counted today, and at which prices.")
    saved_section(report, 1, parts)
    manual_section(report, 2, parts)
    items_section(report, 3, parts, SUBSCRIPTIONS, names)
    nothing_read = KubernetesResult((), (), (), {}), DisksResult((), (), (), {}, {})
    closing(report, 4, unread_rows(parts.unread, names), *nothing_read)
    return report.pdf()


def words(pdf: bytes) -> str:
    """Give a PDF's text as drawn, without the spaces its words are parted by."""
    pages: List[List[str]] = text(pdf)
    return "".join(word for page in pages for word in page).replace(" ", "")


class BothPartsTest(unittest.TestCase):
    """The made-up report of both parts."""

    def test_the_report_is_a_whole_pdf_that_matches_its_golden(self) -> None:
        """It passes the structure check and gives its golden: its pages, its text and its normalized hash."""
        pdf = both_parts(Names("0123456789abcdef", anonymize=False))
        check_structure(pdf)
        check("both_parts", pdf_facts(pdf))

    def test_under_anonymize_no_page_holds_a_name_the_customer_chose(self) -> None:
        """Every chosen name is in the report, and none is when it hides them, in any cell or text."""
        shown = words(both_parts(Names("0123456789abcdef", anonymize=False)))
        hidden = words(both_parts(Names("0123456789abcdef", anonymize=True)))
        self.assertEqual([name for name in CHOSEN if name not in shown], [])
        self.assertEqual([name for name in CHOSEN if name in hidden], [])
