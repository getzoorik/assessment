"""The whole command without one of its permissions, or without a cloud: what each figure becomes, and what is named.

Each read of the whole estate is refused in turn. A row keeps what doesn't rest on the read, and the report names what
it couldn't count. The rows and the figures are those of whole_estate's docstring, in whole dollars a row.
"""

import json
import re
import unittest
from typing import Dict, List, Mapping, NamedTuple, Sequence, Tuple

from tests.replay.estates import whole_estate
from tests.replay.fake_cloud import FakeCloud
from tests.replay.test_cli import Finished, Harness
from zoorik.cloud.azure import AUTOSCALE_QUERY, CHANGES_QUERY, CONTAINERS_QUERY, DISK_QUERY, RESOURCES_QUERY
from zoorik.console import RUN
from zoorik.system.process import Completed

AZ_REFUSED = (
    "ERROR: (AuthorizationFailed) The client 'client-one' with object id 'object-one' does not have authorization to "
    "perform action 'action-one' over scope 'scope-one'.\n"
)
AWS_REFUSED = (
    "\nAn error occurred (AccessDenied) when calling the Action operation: User: user-one is not authorized to "
    "perform: action-one\n"
)
REFUSED: Mapping[str, Completed] = {"az": Completed(1, "", AZ_REFUSED), "aws": Completed(254, "", AWS_REFUSED)}
# What the whole estate saves, what that is worth with its discounts, and what its manual steps save.
SAVING, WORTH, MANUAL = 2563, 2015, 3771


class Refusal(NamedTuple):
    """What the calls that hold some words are refused, and what the run then gives."""

    # The words of the command, and what its body or address holds.
    words: Tuple[str, ...]
    saving: int
    worth: int
    manual: int
    # What "Not in the saving yet" then says.
    unread: Tuple[str, ...]


def graph(query: str) -> str:
    """Give a Resource Graph query as the body of its call has it."""
    return json.dumps(query)


# The rows that every read of the account's VMs, or of its disks, is for.
VMS = "Non-production off at nights and weekends; A 1-year commitment; Stopped VMs still billed; Cheaper VM types; "
VMS += "ARM VM types "
DISKS = "Disks attached to nothing; Cheaper disk types; Cheaper disks with a 99% speed promise "
BOTH = "Non-production off at nights and weekends; A 1-year commitment; Disks attached to nothing; Cheaper disk types; "
BOTH += "Cheaper disks with a 99% speed promise; Stopped VMs still billed; Cheaper VM types; ARM VM types"

AZURE: Tuple[Refusal, ...] = (
    # The bill: the Azure rows' 1,970 and 176 are worth what they save, 1,970 + 337.50 + 1 + 176 + 41 = 2,525.50, and
    # what the reservation paid for counts too, 3 x 43.80 + 102.20 + 87.60 = 321.20.
    Refusal(
        ("CostManagement/query",),
        SAVING,
        2526,
        MANUAL - 270 + 321,
        ("A 1-year commitment; Your current discounts Billing of 1 subscription not read (access denied): ",),
    ),
    # What uses nothing: the AWS half of the last row, 22.05, is left.
    Refusal(
        (graph(RESOURCES_QUERY),),
        SAVING,
        WORTH,
        MANUAL - 59 + 22,
        ("Unused resources Azure's unused resources not read: Resource Graph: access denied",),
    ),
    # Azure Monitor: the Azure VM has no pool, 176, worth 158.40. Of the rows, vm-build's 75 of the nights goes, and
    # vm-one's 102.20 of a commitment, whose row is 79.87 + 87.60, each VM's type and each Azure disk's.
    Refusal(
        ("metrics:getBatch",),
        SAVING - 176,
        1857,
        MANUAL - 75 - 270 + 167 - 20 - 9 - 146 - 29,
        (
            "/data stays on its disks: metrics not readable: access denied",
            "Cheaper disk types 1 attached disk not measured: access denied",
            "Cheaper VM types 2 VMs not counted: access denied",
        ),
    ),
    # The VMs' sizes: no pool, 176, and no cheaper machine type for a cluster, so all stays on D4s v5. cluster-public's
    # 830 goes to 498, 332, then 274 on spot: 556 in place of 586. cluster-steps' 1,660 goes to 1,494, then 1,260: 400
    # in place of 538. cluster-start's 996 goes to 830, 664 and 332: debug keeps apps-5, with three of api's, and the
    # fourth the System machine, so the quiet times save nothing, and spot leaves 166 + 49.20 = 215: 781 in place of
    # 824. cluster-dev saves nothing in place of 22. The clusters' 1,737 x 0.75 is 1,302.75, and all is worth 1,302.75 +
    # 337.50 + 1 + 41 = 1,682.25. Of the manual rows, the first is aks_own_steps' 332 + 152 = 484, and the second its
    # 249. No GPU machine and no ARM one is counted. At nights cluster-dev's pools of 146, 292 and 1,098.65 save 108/168
    # each, in whole dollars 94 + 188 + 707 = 989. vm-build has no cheaper type, so its nights save 0.40 x 469.29 =
    # 187.71, and the row 989 + 187.71 + 93.86. Of the 584 that the reservation leaves of three D4s v5's 438 and
    # vm-one's 292, a year saves 0.35, 204.40, and the row 292.
    Refusal(
        ("Microsoft.Compute/skus",),
        SAVING - 30 - 138 - 43 - 22 - 176,
        1682,
        MANUAL - 421 + 484 - 216 + 249 - 619 - 58 - 745 + 1271 - 270 + 292 - 146 - 29,
        (
            "Cheaper machine types not counted: machine types not readable for westeurope: access denied",
            f"{BOTH} Azure's VM sizes in westeurope not read: access denied",
        ),
    ),
    # Defender for Containers' plan: the estate has none to lose.
    Refusal(
        ("Microsoft.Security/pricings/Containers",),
        SAVING,
        WORTH,
        MANUAL,
        ("Defender for Containers fee not known: access denied",),
    ),
    # The changes of the last 14 days: without them no VM or disk is known to be as it was. No pool, 176; vm-build has
    # no cheaper type, as above, and no year for vm-one.
    Refusal(
        (graph(CHANGES_QUERY),),
        SAVING - 176,
        1857,
        MANUAL - 75 + 188 - 270 + 167 - 20 - 9 - 146 - 29,
        (f"{BOTH} What changed on Azure in the last 14 days not read: access denied",),
    ),
    # The tags and offers of what holds the VMs: whether cluster-dev's subscription pays for Windows isn't known, so the
    # machine that goes is worth 166 in place of 312, and the one left 146 x 108/168 at nights, so the cluster's 576 is
    # 94 less.
    Refusal(
        (graph(CONTAINERS_QUERY),),
        SAVING,
        WORTH,
        MANUAL - 312 + 166 - 94,
        (f"{VMS}Azure's tags and offers not read: access denied",),
    ),
    # The scale sets and their autoscale settings: nothing rests on them here, and they are named.
    Refusal(
        (graph(AUTOSCALE_QUERY),),
        SAVING,
        WORTH,
        MANUAL,
        (f"{VMS}Azure's autoscale settings not read: access denied",),
    ),
    # The disks: no pool, 176, and no row of them on Azure.
    Refusal(
        (graph(DISK_QUERY),),
        SAVING - 176,
        1857,
        MANUAL - 20 - 20 - 9,
        (
            "VMs not listed: Resource Graph: access denied",
            f"{DISKS}Azure's disks not read: access denied",
        ),
    ),
    # The directory: AWS alone is left, 375 + 1 + 41 = 417, worth 337.50 + 1 + 41 = 379.50.
    # 94 + 88 + 18 + 12 + 73 + 10 + 4 + 22 = 321.
    Refusal(("az", "account", "show"), 417, 380, 321, ("Azure Access denied",)),
)
AWS: Tuple[Refusal, ...] = (
    # The bill: AWS's machines' 375 are worth what they save: 1,477.50 + 375 + 1 + 158.40 + 41 = 2,052.90. The account
    # has no commitment.
    Refusal(
        ("ce", "get-cost-and-usage"),
        SAVING,
        2053,
        MANUAL,
        ("A 1-year commitment; Your current discounts Billing of 1 AWS account not read (access denied): ",),
    ),
    # CloudWatch: no pool for i-07, 41, whose vol-07 then goes to a gp3 with a gp2's 250 MB/s, 10 - 5 = 5, where the
    # root volume of i-09 isn't measured: 24 - 4 + 5. No nights for i-09, no year for i-07 and no idle load balancer.
    Refusal(
        ("cloudwatch", "get-metric-data"),
        SAVING - 41,
        1974,
        MANUAL - 94 - 270 + 182 - 24 + 25 - 59 + 40,
        (
            "/data stays on its disks: metrics not readable: access denied",
            "Shared load balancer (EKS) Requests of load balancers in eu-west-1: access denied",
            "Cheaper disk types 3 attached disks not measured: access denied",
            "Cheaper VM types 2 VMs not counted: access denied",
            "Unused resources 1 load balancer not counted: its metrics can't be read: access denied",
        ),
    ),
    # Which metrics there are: memory is kept as it is.
    Refusal(
        ("cloudwatch", "list-metrics"),
        SAVING,
        WORTH,
        MANUAL,
        ("Cheaper VM types 2 VMs kept at today's memory: memory use not readable: access denied",),
    ),
    # Which groups make machines again, or fewer of them by night: none of the estate's VMs is in one.
    Refusal(
        ("autoscaling", "describe-auto-scaling-groups"),
        SAVING,
        WORTH,
        MANUAL,
        (f"{VMS}AWS's Auto Scaling groups in eu-west-1 not read: access denied",),
    ),
    # The address of 3.65 a month: 58.55 - 3.65 = 54.90.
    Refusal(
        ("ec2", "describe-addresses"),
        SAVING,
        WORTH,
        MANUAL - 59 + 55,
        ("Unused resources Public IPs not listed in eu-west-1: access denied",),
    ),
    # The kinds of which the estate has none.
    Refusal(
        ("ec2", "describe-nat-gateways"),
        SAVING,
        WORTH,
        MANUAL,
        ("Unused resources NAT gateways not listed in eu-west-1: access denied",),
    ),
    Refusal(
        ("ec2", "describe-vpn-connections"),
        SAVING,
        WORTH,
        MANUAL,
        ("Unused resources VPN connections not listed in eu-west-1: access denied",),
    ),
    Refusal(
        ("ec2", "describe-capacity-reservations"),
        SAVING,
        WORTH,
        MANUAL,
        ("Unused resources Machine reservations not listed in eu-west-1: access denied",),
    ),
    Refusal(
        ("elb describe-load-balancers",),
        SAVING,
        WORTH,
        MANUAL,
        ("Unused resources Classic Load Balancers not listed in eu-west-1: access denied",),
    ),
    # The load balancers: none to share, 18, and none idle, 18.40.
    Refusal(
        ("elbv2", "describe-load-balancers"),
        SAVING,
        WORTH,
        MANUAL - 18 - 59 + 40,
        (
            "Shared load balancer (EKS) Load balancers in eu-west-1: access denied",
            "Unused resources Load balancers not listed in eu-west-1: access denied",
        ),
    ),
    # Where each machine type is sold: the EKS cluster and i-09 keep their types, as they do with it.
    Refusal(
        ("ec2", "describe-instance-type-offerings"),
        SAVING,
        WORTH,
        MANUAL,
        (
            "cheaper machine types not counted: machine types not readable for eu-west-1: access denied",
            "Cheaper VM types 2 VMs not counted: access denied",
        ),
    ),
    # The prices of Fargate: no pod on it is counted.
    Refusal(
        ("pricing", "get-products", "AmazonEKS", "tenancy"),
        SAVING,
        WORTH,
        MANUAL - 12,
        ("Fargate pods made smaller (EKS) Fargate prices not readable for eu-west-1: access denied",),
    ),
    # The prices of addresses: 58.55 - 3.65 = 54.90.
    Refusal(
        ("pricing", "get-products", "AmazonVPC"),
        SAVING,
        WORTH,
        MANUAL - 59 + 55,
        ("Unused resources 1 public IP not counted: access denied",),
    ),
    # The account, or its regions: Azure alone is left, 1,970 + 176 = 2,146, worth 1,477.50 + 158.40 = 1,635.90. Of the
    # manual rows i-09's 94 goes, i-07's 88, 18, 12, 73, 10, 4 and, of the last, 59 to 36.50, 22: 321.
    Refusal(("sts", "get-caller-identity"), 2146, 1636, MANUAL - 321, ("AWS Access denied",)),
    Refusal(
        ("ec2", "describe-regions"),
        2146,
        1636,
        MANUAL - 321,
        ("AWS Could not list the account's regions: access denied",),
    ),
)


class RefusingCloud(FakeCloud):
    """The estate's fake cloud, which refuses the calls that hold some words."""

    def __init__(self, harness: Harness, program: str, words: Sequence[str]) -> None:
        """Answer as harness's estate says, but refuse program's calls that hold words, all of them."""
        super().__init__(harness.estate.scenario, harness.temp_root, harness.fake.clock)
        self._program = program
        self._words = words
        self.refused = 0

    def run(self, argv: Sequence[str], timeout: float, overrides: Mapping[str, str]) -> Completed:
        """Refuse a call that holds the words; answer any other as the estate says."""
        command = " ".join(argv)
        if argv[0] == self._program and all(word in command for word in self._words):
            self.refused += 1
            return REFUSED[self._program]
        return super().run(argv, timeout, overrides)


def without(program: str, words: Sequence[str]) -> Tuple[int, Finished]:
    """Run the whole estate with the calls that hold words refused; give how many were, and the run."""
    harness = Harness(whole_estate())
    cloud = RefusingCloud(harness, program, words)
    harness.cloud = cloud
    try:
        code = harness.run()
        return cloud.refused, Finished(code, harness)
    finally:
        harness.close()


def figures(run_of: Finished) -> Dict[str, str]:
    """Give the figures of the lines that end a run, by what each is."""
    figure = re.compile(r"(Saving|With your current discounts|With a few manual steps): \$([\d,]+)")
    found = map(figure.match, run_of.lines[RUN])
    return {match[1]: match[2].replace(",", "") for match in found if match}


def said(run_of: Finished) -> str:
    """Give the report's text in one line, as it reads: a page's end and a name's hyphens part no words."""
    lines: List[str] = []
    for page in run_of.pages:
        # Each page after the first opens with the report's title and date, and ends with its footer.
        lines += page[3 if lines else 0 : -2]
    text = " ".join(lines).replace("\u00a0", " ")
    return re.sub(r"(?<=\w-) (?=\w)", "", text)


class AccessTest(unittest.TestCase):
    """The whole estate without each read that a permission of its own opens."""

    def assert_run(self, program: str, refusal: Refusal) -> None:
        """Check the figures that a run without a read gives, and what its report names."""
        refused, run_of = without(program, refusal.words)
        self.assertGreater(refused, 0)
        self.assertEqual(run_of.code, 0)
        expected = {
            "Saving": str(refusal.saving),
            "With your current discounts": str(refusal.worth),
            "With a few manual steps": str(refusal.manual),
        }
        self.assertEqual(figures(run_of), expected)
        text = said(run_of)
        for why in refusal.unread:
            self.assertIn(why, text)

    def test_each_azure_read_that_is_refused_leaves_the_others(self) -> None:
        """One read refused at a time."""
        for refusal in AZURE:
            with self.subTest(refusal.words):
                self.assert_run("az", refusal)

    def test_each_aws_read_that_is_refused_leaves_the_others(self) -> None:
        """One read refused at a time."""
        for refusal in AWS:
            with self.subTest(refusal.words):
                self.assert_run("aws", refusal)
