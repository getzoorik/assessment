"""The account part of the run: what it reads, and the rows it gives, on made-up accounts."""

import io
from datetime import timedelta
from typing import List, Sequence

from tests.replay.fake_cloud import CapturingConsole
from tests.replay.scenarios import ACCOUNT, AZURE_SCOPE, EU
from tests.unit import test_account_aws as aws_account_tests
from tests.unit import test_account_azure as azure_account_tests
from tests.unit.account import EASTUS, VIRGINIA, EbsPrices, Inventory, azure_prices, estate, free, spec
from tests.unit.clis import CloudTestCase
from zoorik.account.assessment import AccountAssessment, AccountCloud, aws_account, azure_account
from zoorik.account.model import Held
from zoorik.cloud.aws import AwsCli, AwsScope
from zoorik.cloud.azure import AzureCli
from zoorik.cloud.cli import Window
from zoorik.cloud.keys import AWS, AZURE
from zoorik.cloud.started import StartedCommands
from zoorik.console import Console
from zoorik.savings import Saving

P10 = spec("Premium_LRS", 128, "P10")
GP3 = spec("gp3", 100, iops=3000, mbps=125)


class AccountAssessmentTest(CloudTestCase):
    """AccountAssessment."""

    def assessed(self, clouds: Sequence[AccountCloud]) -> List[Saving]:
        """Read and count the accounts of clouds."""
        part = AccountAssessment(clouds, self.clock, CapturingConsole().part("Account"))
        return list(part.count(part.read()))

    def test_both_clouds_disks_are_in_one_row(self) -> None:
        """19.71 + 8.00 = 27.71, $28. What couldn't be read comes first, then what isn't counted."""
        azure = estate(free("a", P10, EASTUS), free("b", P10, EASTUS, held=Held.UNKNOWN), unread=("one not read",))
        aws = estate(free("c", GP3, VIRGINIA), unread=("another not read",))
        (row,) = self.assessed(
            [
                AccountCloud(AZURE, Inventory(azure), "VM size lists", azure_prices()),
                AccountCloud(AWS, Inventory(aws), "regions", EbsPrices()),
            ]
        )
        self.assertEqual((row.row, row.month), ("Disks attached to nothing", 28))
        self.assertEqual([(item.name, item.place.cloud) for item in row.items], [("a", AZURE), ("c", AWS)])
        unsure = "1 disk not counted: could not tell what a cluster or another service manages"
        self.assertEqual(row.unread, ("one not read", "another not read", unsure))

    def test_the_account_is_read_for_the_last_14_days(self) -> None:
        """Every cloud for the same window, which what was read keeps; the status line shows each read."""
        inventory = Inventory(estate())
        out = io.StringIO()
        console = Console(out, terminal=True)
        cloud = AccountCloud(AZURE, inventory, "VM size lists", azure_prices())
        found = AccountAssessment([cloud], self.clock, console.part("Account")).read()
        end = self.clock.now().replace(minute=0, second=0, microsecond=0)
        window = Window(end - timedelta(days=14), end)
        self.assertEqual((found.window, found.estates, inventory.windows), (window, (estate(),), [window]))
        self.assertIn("Account 1/1 VM size lists", out.getvalue())

    def test_azures_unattached_disks_from_its_records(self) -> None:
        """One of three P10s counts, $19.71: a deallocated VM's is reserved, and one is uploaded to."""
        rows = [
            azure_account_tests.data("left", "", tier="P10", sizeGb=128, state="Unattached"),
            azure_account_tests.data("kept", tier="P10", sizeGb=128, state="Reserved"),
            azure_account_tests.data("upload", "", tier="P10", sizeGb=128, state="ActiveUpload"),
        ]
        account = azure_account_tests.Account({"disks": rows, "vms": [azure_account_tests.vm()]})
        host, _ = self.host(account.calls)
        cloud = azure_account(AzureCli(host, StartedCommands()), AZURE_SCOPE, azure_prices())
        (row,) = self.assessed([cloud])
        self.assertEqual([(item.name, item.dollars) for item in row.items], [("left", 19.71)])
        self.assertEqual(row.unread, ())

    def test_awss_available_volumes_from_its_records(self) -> None:
        """The available 500 GiB of gp3 is $40.00, and the instance's isn't counted."""
        rows = [
            aws_account_tests.data("vol-left", State="available"),
            aws_account_tests.data("vol-data-01", aws_account_tests.on(), State="in-use"),
        ]
        host, _ = self.host(aws_account_tests.Account([aws_account_tests.vm()], rows).calls)
        cli = AwsCli(host, StartedCommands())
        cloud = aws_account(cli, AwsScope(ACCOUNT, (EU,)), EbsPrices())
        (row,) = self.assessed([cloud])
        self.assertEqual([(item.name, item.dollars) for item in row.items], [("vol-left", 40.0)])
        self.assertEqual(row.unread, ())
