"""The account part of the run: what it reads, and the rows it gives, on made-up accounts."""

import io
from datetime import timedelta
from typing import AbstractSet, List, Sequence

from tests.replay.fake_cloud import CapturingConsole
from tests.replay.scenarios import ACCOUNT, AZURE_SCOPE, EU
from tests.unit import test_account_aws as aws_account_tests
from tests.unit import test_account_azure as azure_account_tests
from tests.unit.account import (
    EASTUS,
    TO_V2,
    VIRGINIA,
    EbsPrices,
    Inventory,
    Uses,
    azure_prices,
    busy,
    disk,
    estate,
    free,
    spec,
)
from tests.unit.clis import CloudTestCase
from zoorik.account.assessment import AccountAssessment, AccountCloud, aws_account, azure_account
from zoorik.account.aws_disk_types import AwsDiskTypes
from zoorik.account.azure_disk_types import AzureDiskTypes
from zoorik.account.cheaper_disks import CloudDisks
from zoorik.account.model import AccountEstate, Held
from zoorik.cloud.aws import AwsCli, AwsScope
from zoorik.cloud.azure import AzureCli
from zoorik.cloud.cli import Window
from zoorik.cloud.keys import AWS, AZURE
from zoorik.cloud.started import StartedCommands
from zoorik.console import Console
from zoorik.metrics.model import Average
from zoorik.savings import Saving

P10 = spec("Premium_LRS", 128, "P10")
GP3 = spec("gp3", 100, iops=3000, mbps=125)


NOTHING = Uses({})


def azure_cloud(found: AccountEstate, uses: Uses = NOTHING) -> AccountCloud:
    """Make an Azure account that holds found, with East US's prices."""
    prices = azure_prices()
    return AccountCloud(
        AZURE, Inventory(found), "VM size lists", CloudDisks(prices, AzureDiskTypes(prices, uses), uses)
    )


def aws_cloud(found: AccountEstate, uses: Uses = NOTHING) -> AccountCloud:
    """Make an AWS account that holds found, with us-east-1's prices."""
    return AccountCloud(AWS, Inventory(found), "regions", CloudDisks(EbsPrices(), AwsDiskTypes(), uses))


class AccountAssessmentTest(CloudTestCase):
    """AccountAssessment."""

    def assessed(self, clouds: Sequence[AccountCloud], taken: AbstractSet[str] = frozenset()) -> List[Saving]:
        """Read and count the accounts of clouds, without the disks in taken."""
        part = AccountAssessment(clouds, self.clock, CapturingConsole().part("Account"))
        return list(part.count(part.read(), taken))

    def test_both_clouds_disks_are_in_one_row(self) -> None:
        """19.71 + 8.00 = 27.71, $28. What couldn't be read comes first, then what isn't counted."""
        azure = estate(free("a", P10, EASTUS), free("b", P10, EASTUS, held=Held.UNKNOWN), unread=("one not read",))
        aws = estate(free("c", GP3, VIRGINIA), unread=("another not read",))
        row, _, _ = self.assessed([azure_cloud(azure), aws_cloud(aws)])
        self.assertEqual((row.row, row.month), ("Disks attached to nothing", 28))
        self.assertEqual([(item.name, item.place.cloud) for item in row.items], [("a", AZURE), ("c", AWS)])
        unsure = "1 unattached disk not counted: could not tell what a cluster or another service manages"
        self.assertEqual(row.unread, ("one not read", "another not read", unsure))

    def test_the_attached_disks_are_a_row_of_their_own(self) -> None:
        """Both clouds': 9.43 for a P10 and 10.00 for 500 GiB of gp2. What couldn't be read comes first in it too."""
        azure = estate(disk("a", P10, EASTUS, has=TO_V2), unread=("one not read",))
        aws = estate(disk("b", spec("gp2", 500), VIRGINIA, held=Held.UNKNOWN), disk("c", spec("gp2", 500), VIRGINIA))
        uses = Uses({"a": busy(EASTUS, 100, 10), "c": busy(VIRGINIA, 100, 10)})
        _, row, _ = self.assessed([azure_cloud(azure, uses), aws_cloud(aws, uses)])
        self.assertEqual((row.row, [item.name for item in row.items]), ("Cheaper disk types", ["c", "a"]))
        self.assertEqual(sum(item.dollars for item in row.items), 19.43)
        unsure = "1 attached disk not counted: could not tell what a cluster or another service manages"
        self.assertEqual(row.unread, ("one not read", unsure))

    def test_a_disk_that_is_saved_on_elsewhere_is_in_no_row(self) -> None:
        """The disk part's pool takes it, so its whole cost is in that saving."""
        azure = estate(disk("a", P10, EASTUS, has=TO_V2), free("b", P10, EASTUS))
        rows = self.assessed([azure_cloud(azure)], taken={"/disks/a", "/disks/b"})
        self.assertEqual([row.items for row in rows], [(), (), ()])

    def test_the_metrics_are_those_of_the_window_that_was_read(self) -> None:
        """Even when they are read after the hour has passed."""
        uses = Uses({})
        part = AccountAssessment(
            [azure_cloud(estate(disk("a", P10, EASTUS)), uses)], self.clock, CapturingConsole().part("Account")
        )
        found = part.read()
        self.clock.sleep(3600)
        part.count(found, frozenset())
        self.assertEqual([asked[3] for asked in uses.asked], [found.window])

    def test_a_99_percent_promise_is_a_row_of_its_own(self) -> None:
        """An OS disk's E10 with no operations is $9.60: 19.71 - 9.60 = $10.11. What couldn't be read is in it too."""
        azure = estate(disk("a", P10, EASTUS), unread=("one not read",))
        uses = Uses({"a": busy(EASTUS, 100, 10)}, {0: Average(0.0, 0.0)})
        *_, row = self.assessed([azure_cloud(azure, uses)])
        self.assertEqual(row.row, "Cheaper disks with a 99% speed promise")
        self.assertEqual([(item.name, item.dollars) for item in row.items], [("a", 10.11)])
        self.assertEqual(row.unread, ("one not read",))

    def test_the_account_is_read_for_the_last_14_days(self) -> None:
        """Every cloud for the same window, which what was read keeps; the status line shows each read."""
        inventory = Inventory(estate())
        out = io.StringIO()
        console = Console(out, terminal=True)
        prices = azure_prices()
        disks = CloudDisks(prices, AzureDiskTypes(prices, NOTHING), NOTHING)
        cloud = AccountCloud(AZURE, inventory, "VM size lists", disks)
        found = AccountAssessment([cloud], self.clock, console.part("Account")).read()
        end = self.clock.now().replace(minute=0, second=0, microsecond=0)
        window = Window(end - timedelta(days=14), end)
        self.assertEqual((found.window, found.estates, inventory.windows), (window, (estate(),), [window]))
        self.assertIn("Account 1/1 VM size lists", out.getvalue())

    def test_azures_disks_from_its_records(self) -> None:
        """One of two unattached P10s counts, $19.71, as one is uploaded to.

        The attached one needs 130 IOPS and 13 MB/s: 19.71 - 128 x 0.00011 x 730 = 19.71 - 10.28 = $9.43.
        """
        rows = [
            azure_account_tests.data("left", "", tier="P10", sizeGb=128, state="Unattached"),
            azure_account_tests.data("upload", "", tier="P10", sizeGb=128, state="ActiveUpload"),
            azure_account_tests.data(tier="P10", sizeGb=128),
        ]
        account = azure_account_tests.Account({"disks": rows, "vms": [azure_account_tests.vm()]})
        host, _ = self.host(account.calls)
        uses = Uses({"data-one": busy(EASTUS, 100, 10)})
        cloud = azure_account(AzureCli(host, StartedCommands()), AZURE_SCOPE, azure_prices(), uses)
        free_row, cheaper_row, _ = self.assessed([cloud])
        self.assertEqual([(item.name, item.dollars) for item in free_row.items], [("left", 19.71)])
        self.assertEqual([(item.name, item.dollars) for item in cheaper_row.items], [("data-one", 9.43)])
        self.assertEqual((free_row.unread, cheaper_row.unread), ((), ()))

    def test_awss_volumes_from_its_records(self) -> None:
        """The available 500 GiB of gp3 is $40.00, and the instance's gp2 saves 500 x 0.02 = $10.00."""
        rows = [
            aws_account_tests.data("vol-left", State="available"),
            aws_account_tests.data("vol-data-01", aws_account_tests.on(), State="in-use", VolumeType="gp2", Iops=1500),
        ]
        host, _ = self.host(aws_account_tests.Account([aws_account_tests.vm()], rows).calls)
        cli = AwsCli(host, StartedCommands())
        uses = Uses({"vol-data-01": busy(VIRGINIA, 100, 10)})
        free_row, cheaper_row, _ = self.assessed([aws_account(cli, AwsScope(ACCOUNT, (EU,)), EbsPrices(), uses)])
        self.assertEqual([(item.name, item.dollars) for item in free_row.items], [("vol-left", 40.0)])
        self.assertEqual([(item.name, item.dollars) for item in cheaper_row.items], [("vol-data-01", 10.0)])
        self.assertEqual((free_row.unread, cheaper_row.unread), ((), ()))
