"""The disk part on made-up estates: each scenario's result, lines, questions and started commands, against goldens."""

import dataclasses
import tempfile
import unittest
from typing import Dict, List, Optional, Sequence, Tuple

from tests.replay import golden
from tests.replay.disks import SCENARIOS, DiskScenario
from tests.replay.fake_cloud import FakeRun
from tests.replay.replay import ReplayHttp, ReplayPrompt, ReplayRunner
from tests.replay.scenarios import FACTS
from zoorik.cloud.aws import AwsCli
from zoorik.cloud.azure import AzureCli
from zoorik.cloud.cli import Host
from zoorik.cloud.started import StartedCommands
from zoorik.disks.assessment import SHARED, DiskCloud, DisksAssessment, aws_disks, azure_disks
from zoorik.disks.model import DisksResult, Saving, VmResult
from zoorik.disks.pools import TOO_BUSY
from zoorik.metrics.aws import AwsUse
from zoorik.metrics.azure import AzureUse
from zoorik.metrics.model import metric_window
from zoorik.pricing.aws_ebs import AwsEbsPrices
from zoorik.pricing.azure_disks import AzureDiskPrices
from zoorik.report.parts import disks_saving

PART = "Disks"
BY_NAME = {scenario.name: scenario for scenario in SCENARIOS}


class AskedPrompt:
    """A prompt that gives the made-up answers in order, and keeps each question it is asked."""

    def __init__(self, answers: Sequence[Optional[bool]]) -> None:
        """Answer with answers, in order."""
        self._replay = ReplayPrompt(answers)
        self.questions: List[str] = []

    def ask(self, question: str) -> Optional[bool]:
        """Keep the question, and give the next answer."""
        self.questions.append(question)
        return self._replay.ask(question)

    def unused(self) -> List[str]:
        """Name each answer no question took."""
        return self._replay.unused()


@dataclasses.dataclass(frozen=True)
class Outcome:
    """A scenario's run: its result, the document its golden holds, and the answers it never used."""

    result: DisksResult
    document: Dict[str, object]
    unused: List[str]


def run(scenario: DiskScenario) -> Outcome:
    """Run the disk part on the scenario's answers."""
    with tempfile.TemporaryDirectory() as temp_root:
        fake = FakeRun(FACTS, temp_root)
        runner = ReplayRunner(scenario.calls, temp_root, fake.clock)
        http = ReplayHttp(scenario.fetches)
        prompt = AskedPrompt(scenario.answers)
        started = StartedCommands()
        host = Host(runner, fake.clock, temp_root, False)
        clouds: List[DiskCloud] = []
        if scenario.azure is not None:
            azure = AzureCli(host, started)
            use = AzureUse(azure, scenario.azure)
            clouds.append(azure_disks(azure, scenario.azure, AzureDiskPrices(http), use))
        if scenario.aws is not None:
            aws = AwsCli(host, started)
            clouds.append(aws_disks(aws, scenario.aws, AwsEbsPrices(aws), AwsUse(aws), fake.clock))
        result = DisksAssessment(clouds, metric_window(fake.clock), prompt, fake.console.part(PART)).run()
    document: Dict[str, object] = {
        "console": fake.console.lines.get(PART, []),
        "questions": prompt.questions,
        "started": started.note(),
        "result": {**dataclasses.asdict(result), "saving": totals(result)[1], "after": totals(result)[2]},
    }
    return Outcome(result, document, [*runner.unused(), *http.unused(), *prompt.unused()])


def result_of(name: str) -> DisksResult:
    """Give the result of the scenario called name."""
    return run(BY_NAME[name]).result


def totals(result: DisksResult) -> Tuple[int, int, int]:
    """Give the disks' cost a month today, the saving that page 1 counts on them, and the cost after it."""
    saving = disks_saving(result).month
    return result.today, saving, result.today - saving


def vm_named(result: DisksResult, name: str) -> VmResult:
    """Give the result of the VM called name."""
    return next(vm for vm in result.vms if vm.vm.name == name)


def saving_of(result: DisksResult, name: str) -> Saving:
    """Give the saving of the VM called name, which must have one."""
    saving = vm_named(result, name).saving
    if saving is None:
        raise AssertionError(f"{name} has no saving: {vm_named(result, name).reasons}")
    return saving


class DisksGoldenTest(unittest.TestCase):
    """Each scenario's run matches its golden, and takes every answer it was given."""

    def test_each_scenario_matches_its_golden(self) -> None:
        """The result, the lines, the questions and the started commands are each scenario's golden."""
        for scenario in SCENARIOS:
            with self.subTest(scenario.name):
                outcome = run(scenario)
                self.assertEqual(outcome.unused, [])
                golden.check(f"disks_{scenario.name.replace('-', '_')}", outcome.document)


class DisksFiguresTest(unittest.TestCase):
    """The figures each scenario's docstring works out by hand."""

    def test_a_linux_vm_in_a_zone_saves_on_premium_ssd_v2(self) -> None:
        """328 GB on Premium SSD v2 at 23.93, against 200 of disks: 176.07; page 1 rounds each VM's figures first."""
        result = result_of("linux-vm")
        saving = saving_of(result, "vm-one")
        self.assertEqual((saving.pool_gb, saving.pool_cost, saving.today, saving.monthly), (328, 23.93, 200.0, 176.07))
        self.assertEqual(totals(result), (200, 176, 24))

    def test_the_cost_today_counts_a_shared_disk_once_and_a_half_priced_vms_priced_disk(self) -> None:
        """The shared P20 counts once beside the P30 (70 + 130); a VM with an unpriced disk adds its priced one."""
        shared = result_of("shared-disk")
        self.assertEqual(shared.today, 200)
        self.assertEqual(vm_named(shared, "vm-two").reasons, (SHARED,))
        half = result_of("priced-and-unpriced")
        self.assertEqual(half.today, 130)
        self.assertIsNone(vm_named(half, "vm-one").current)

    def test_mounts_on_a_disk_with_no_price_stay_and_the_pool_takes_the_others(self) -> None:
        """The pool takes /data alone: 200 GB at 14.59 against the P30's 130, a saving of 115.41, and $15 after."""
        result = result_of("priced-and-unpriced")
        saving = saving_of(result, "vm-one")
        self.assertEqual([disk.id.rsplit("/", 1)[-1] for disk in saving.pooled], ["data-one"])
        self.assertEqual((saving.pool_gb, saving.pool_cost, saving.monthly), (200, 14.59, 115.41))
        left = "/archive stays on its disks: no list price for E30 LRS in westeurope"
        self.assertEqual(vm_named(result, "vm-one").left, (left,))
        self.assertEqual(totals(result), (130, 115, 15))

    def test_a_vm_in_an_availability_set_saves_on_premium_ssd(self) -> None:
        """Three P10s at 20 against a P30 at 130: 70, beside the shared disk, which stays."""
        saving = saving_of(result_of("shared-disk"), "vm-one")
        self.assertEqual((saving.pool_gb, saving.pool_cost, saving.today, saving.monthly), (384, 60.0, 130.0, 70.0))
        self.assertEqual(saving.staying, ())

    def test_a_disk_with_no_record_is_left_out_of_the_figures(self) -> None:
        """The pool replaces the P30 alone: 200 GB at 14.59, a saving of 115.41; the cost today is the P30's."""
        result = result_of("missing-disk-record")
        saving = saving_of(result, "vm-one")
        self.assertEqual((saving.pool_gb, saving.pool_cost, saving.monthly), (200, 14.59, 115.41))
        self.assertEqual((result.today, vm_named(result, "vm-one").price_note), (130, "disk details not readable"))

    def test_a_row_that_cannot_be_read_leaves_out_only_its_vm_or_disk(self) -> None:
        """One VM saves 130 - 14.59 = 115.41, one is named, and one has a disk with no record; page 1 rounds to 115."""
        result = result_of("unreadable-rows")
        self.assertEqual(saving_of(result, "vm-one").monthly, 115.41)
        self.assertEqual(totals(result), (130, 115, 15))
        named = [(vm.name, vm.reason) for vm in result.not_assessed]
        self.assertEqual(named, [("vm-two", "its record can't be read: dataDisks[0].lun is missing")])
        self.assertEqual(vm_named(result, "vm-three").price_note, "disk details not readable")

    def test_an_hour_with_no_maximum_is_left_out(self) -> None:
        """The pool is sized on the other hour alone, on Premium SSD v2: 200 GB at 14.59 against the P30's 130."""
        saving = saving_of(result_of("hour-without-maximum"), "vm-one")
        self.assertEqual((saving.pool_gb, saving.pool_cost, saving.monthly), (200, 14.59, 115.41))

    def test_the_pool_is_sized_for_the_busiest_minute_and_not_for_the_hours_average(self) -> None:
        """2,561 IOPS x 1.3 = 3,329.3 is more than the three P10s' 1,500, which 917 x 1.3 = 1,192.1 is not."""
        result = result_of("busiest-minute")
        self.assertEqual(totals(result), (130, 0, 130))
        self.assertEqual(vm_named(result, "vm-one").reasons, (TOO_BUSY,))

    def test_only_a_disk_that_came_from_another_vm_is_not_measured(self) -> None:
        """/data's disk, attached to nothing before, goes on the pool: 115.41; /logs's, let go by vm-two, stays."""
        result = result_of("moved-disks")
        self.assertEqual(saving_of(result, "vm-one").monthly, 115.41)
        left = "/logs stays on its disks: its disk was detached in the last 14 days, so its activity is not known"
        self.assertEqual(vm_named(result, "vm-one").left, (left,))

    def test_an_instance_saves_on_gp3(self) -> None:
        """Two 58 GiB gp3 volumes at 9.28 against a 500 GiB gp2 at 50: 40.72."""
        saving = saving_of(result_of("self-managed-node"), "i-01")
        self.assertEqual((saving.pool_gb, saving.pool_cost, saving.today, saving.monthly), (116, 9.28, 50.0, 40.72))

    def test_an_instance_that_cannot_be_read_leaves_out_only_itself(self) -> None:
        """One instance saves 50 - 9.28 = 40.72, two are named, and one has a volume with no record.

        Page 1 rounds the pool to 9, so it saves 41.
        """
        result = result_of("unreadable-records")
        self.assertEqual(saving_of(result, "i-01").monthly, 40.72)
        self.assertEqual(totals(result), (50, 41, 9))
        self.assertEqual(
            [(vm.name, vm.reason) for vm in result.not_assessed],
            [
                ("i-03", "its root volume is not named"),
                ("i-02", "its record can't be read: NetworkInterfaces is missing"),
            ],
        )
        self.assertEqual(vm_named(result, "i-04").price_note, "volume details not readable")

    def test_gp2_gp3_and_io1_volumes_go_on_one_gp3_pool(self) -> None:
        """Two 252 GiB gp3 volumes at 156 MiB/s, 42.80, against 420 of volumes: 377.20."""
        saving = saving_of(result_of("ebs-types"), "i-01")
        self.assertEqual((saving.pool_gb, saving.pool_cost, saving.today, saving.monthly), (504, 42.8, 420.0, 377.2))
