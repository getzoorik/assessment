"""AWS's instance types as the account part compares them."""

import math
import unittest
from dataclasses import replace
from typing import Any, Dict, List, Tuple
from unittest import mock

from tests.unit.account import VIRGINIA
from tests.unit.ec2 import NO_TYPE_FACTS
from tests.unit.vms import machine
from zoorik.account.aws_machines import AwsVmTypes, vm_type
from zoorik.account.machines import Amounts, VmType
from zoorik.account.model import Feature
from zoorik.cloud.aws import AwsCli, InstanceType, TypeFacts
from zoorik.errors import TypeNotListed

ZONES = ("us-east-1a", "us-east-1b")
# What AWS's page on general-purpose types says of m5.2xlarge, read on 1 Dec 2026.
FACTS = TypeFacts(
    current=True,
    clock_ghz=3.1,
    threads=2,
    hypervisor="nitro",
    boot_modes=("legacy-bios", "uefi"),
    ena=True,
    tpm=True,
    network_gbps=2.5,
    network_burst_gbps=10.0,
    burst_iops=18750,
    burst_mbps=593.75,
    accelerators="",
)
M5 = InstanceType(
    name="m5.2xlarge",
    vcpus=8,
    memory_mib=32768,
    architectures=("x86_64",),
    burstable=False,
    gpu=False,
    hvm=True,
    max_attachments=27,
    attachment_limit="shared",
    ebs_nvme="required",
    baseline_iops=12000,
    baseline_mbps=287.5,
    store_disks=0,
    store_nvme=None,
    max_interfaces=4,
    ipv4_per_interface=15,
    facts=FACTS,
)
NITRO_HAS = frozenset((Feature.NITRO, Feature.LEGACY_BIOS, Feature.UEFI, Feature.ENA, Feature.TPM))


def kind(name: str = "m5.2xlarge", **changes: Any) -> InstanceType:
    """Make an instance type, with changes to it or to what its facts say."""
    facts = {key: changes.pop(key) for key in list(changes) if hasattr(FACTS, key)}
    return replace(M5, name=name, facts=replace(FACTS, **facts), **changes)


def made(name: str = "m5.2xlarge", sure: bool = True, **changes: Any) -> VmType:
    """Make the account part's type of an instance type that two zones offer."""
    return vm_type(kind(name, **changes), ZONES, sure)


class AwsTypeTest(unittest.TestCase):
    """vm_type."""

    def test_a_type_with_everything_it_lists(self) -> None:
        """8 vCPUs that are threads of a 3.1 GHz core are 1.55 each; 2.5 Gbit/s are 2,500 Mbit/s."""
        gives = Amounts(
            vcpus=8,
            vcpus_burst=8,
            memory=32,
            network=2500,
            network_burst=10_000,
            iops=12_000,
            iops_burst=18_750,
            mbps=287.5,
            mbps_burst=593.75,
            cached_iops=0,
            cached_mbps=0,
            temp_disk=0,
            slots=27,
            nics=4,
            addresses=15,
            core=1.55,
            generation=5,
        )
        expected = VmType("m5.2xlarge", "x86", 8, 2, gives, "", NITRO_HAS, frozenset(ZONES))
        self.assertEqual(made(), expected)

    def test_what_a_type_does_not_list_is_nothing_to_move_to_and_everything_to_move_from(self) -> None:
        """Its network and its EBS limits, and how fast its cores are; a burst is then what it gives all day."""
        names = ("network", "network_burst", "iops", "iops_burst", "mbps", "mbps_burst", "core")
        bare = replace(M5, baseline_iops=None, baseline_mbps=None, facts=NO_TYPE_FACTS)
        for sure, figure in ((True, 0.0), (False, math.inf)):
            gives = vm_type(bare, ZONES, sure).gives
            with self.subTest(sure):
                self.assertEqual([getattr(gives, name) for name in names], [figure] * len(names))

    def test_a_type_that_lists_its_clock_or_threads_as_none(self) -> None:
        """How fast its core is isn't known."""
        for changes in ({"threads": 0}, {"threads": None}, {"clock_ghz": 0.0}, {"clock_ghz": None}):
            for sure, core in ((True, 0.0), (False, math.inf)):
                with self.subTest(changes, sure=sure):
                    self.assertEqual(made(sure=sure, **changes).gives.core, core)

    def test_a_type_with_no_burst_gives_what_it_gives_all_day(self) -> None:
        """Its largest sizes list a baseline alone."""
        found = made(network_burst_gbps=0.0, burst_iops=None, burst_mbps=None).gives
        self.assertEqual((found.network_burst, found.iops_burst, found.mbps_burst), (2500, 12_000, 287.5))

    def test_how_much_a_type_runs_all_day(self) -> None:
        """A burstable one by its size, a flex one 40%, and any other all of its vCPUs."""
        for name, vcpus, all_day in (
            ("t3.nano", 2, 0.1),
            ("t3a.micro", 2, 0.2),
            ("t4g.small", 2, 0.4),
            ("t8i.medium", 2, 0.4),
            ("t3.large", 2, 0.6),
            ("t3.xlarge", 4, 1.6),
            ("t3.2xlarge", 8, 3.2),
            ("t2.micro", 1, 0.1),
            ("t2.large", 2, 0.6),
            ("t2.xlarge", 4, 0.9),
            ("t2.2xlarge", 8, 1.36),
            ("m7i-flex.large", 2, 0.8),
            ("c7i-flex.xlarge", 4, 1.6),
            ("m7i.large", 2, 2.0),
        ):
            for sure in (True, False):
                found = made(name, sure, vcpus=vcpus)
                with self.subTest(name, sure=sure):
                    self.assertAlmostEqual(found.gives.vcpus, all_day)
                    self.assertEqual((found.gives.vcpus_burst, found.vcpus), (vcpus, vcpus))

    def test_a_burstable_type_of_a_size_that_is_not_known(self) -> None:
        """It runs nothing all day that is sure, and may run all of its vCPUs."""
        for sure, vcpus in ((True, 0), (False, 16)):
            with self.subTest(sure):
                self.assertEqual(made("t9g.4xlarge", sure, vcpus=16).gives.vcpus, vcpus)

    def test_the_generation_of_a_core(self) -> None:
        """Its family's number; those of the burstable families up to t4g are of the others' 4th, 5th and 6th."""
        for name, generation in (
            ("m5.large", 5),
            ("c6gd.large", 6),
            ("r7iz.large", 7),
            ("m8i-flex.large", 8),
            ("t2.large", 4),
            ("t3.large", 5),
            ("t3a.large", 5),
            ("t4g.large", 6),
            ("t8i.medium", 8),
            ("u-3tb1.56xlarge", 3),
            ("odd", 0),
        ):
            with self.subTest(name):
                self.assertEqual(made(name).gives.generation, generation)

    def test_an_arm_type_and_a_type_of_whole_cores(self) -> None:
        """A 3.7 GHz core that is one vCPU, and a Graviton one."""
        amd = made("m7a.large", threads=1, clock_ghz=3.7)
        self.assertEqual((amd.architecture, amd.threads, amd.gives.core), ("x86", 1, 3.7))
        graviton = made("m7g.large", architectures=("arm64",), threads=1, clock_ghz=2.6)
        self.assertEqual((graviton.architecture, graviton.gives.core), ("arm64", 2.6))

    def test_a_type_of_neither_architecture(self) -> None:
        """Such as a Mac, which is no ARM type for Linux: nothing that lists one of the two is like it."""
        for listed in ((), ("i386",), ("arm64_mac",)):
            with self.subTest(listed):
                self.assertEqual(made(architectures=listed).architecture, "")

    def test_what_sets_a_type_apart(self) -> None:
        """The families c, m, r and t are alike; others go by their letters and accelerators, bare metal by its name."""
        cases: List[Tuple[str, Dict[str, Any], str]] = [
            ("c7i.large", {}, ""),
            ("m6id.large", {}, ""),
            ("r5.large", {}, ""),
            ("t3.large", {}, ""),
            ("x2iedn.xlarge", {}, "x "),
            ("g4dn.xlarge", {"accelerators": "1 x T4"}, "g 1 x T4"),
            ("i4i.large", {}, "i "),
            ("m5.metal", {"hypervisor": ""}, "m5.metal"),
        ]
        for name, changes, kin in cases:
            with self.subTest(name):
                self.assertEqual(made(name, **changes).kin, kin)

    def test_how_many_volumes_and_interfaces_a_type_takes(self) -> None:
        """What it lists; else 39 on Xen, and on Nitro the 28 less the first interface and the disks of its host."""
        for changes, slots in (
            ({"max_attachments": 63}, 63),
            ({"max_attachments": None, "ebs_nvme": "unsupported"}, 39),
            ({"max_attachments": None}, 27),
            ({"max_attachments": None, "store_disks": 2, "store_nvme": "required"}, 25),
            ({"max_attachments": None, "store_disks": 2, "store_nvme": "unsupported"}, 27),
        ):
            with self.subTest(changes):
                self.assertEqual(made(**changes).gives.slots, slots)

    def test_each_feature(self) -> None:
        """As the type lists it, and not otherwise."""
        for feature, changes in (
            (Feature.NITRO, {"hypervisor": "xen"}),
            (Feature.XEN, {}),
            (Feature.LEGACY_BIOS, {"boot_modes": ("uefi", "uefi-preferred")}),
            (Feature.UEFI, {"boot_modes": ("legacy-bios",)}),
            (Feature.ENA, {"ena": False}),
            (Feature.TPM, {"tpm": False}),
        ):
            with self.subTest(feature):
                self.assertNotIn(feature, made(**changes).has)
        self.assertEqual(made().has, NITRO_HAS)
        self.assertIn(Feature.XEN, made(hypervisor="xen").has)


class AwsTypesTest(unittest.TestCase):
    """AwsVmTypes."""

    def types(self, *kinds: InstanceType) -> AwsVmTypes:
        """Make the types of a region that lists these."""
        self.cli = mock.create_autospec(AwsCli, instance=True)
        self.cli.instance_types.return_value = {each.name: each for each in kinds}
        self.cli.type_zones.return_value = {"m5.2xlarge": ("us-east-1a",)}
        return AwsVmTypes(self.cli)

    def test_the_types_a_vm_may_take(self) -> None:
        """Those of the current generation, each in the zones that offer it, with what it is sure to give."""
        types = self.types(M5, kind("m6i.large", baseline_iops=None), kind("m4.large", current=False))
        found = [(each.name, each.zones, each.gives.iops) for each in types.offered(VIRGINIA)]
        self.assertEqual(found, [("m5.2xlarge", {"us-east-1a"}, 12_000), ("m6i.large", frozenset(), 0)])
        self.cli.instance_types.assert_called_with("us-east-1")
        self.cli.type_zones.assert_called_with("us-east-1")

    def test_a_vms_own_type(self) -> None:
        """With the most that it may give, and of any generation."""
        types = self.types(kind("m4.large", current=False, baseline_iops=None))
        found = types.today(machine(kind="m4.large", place=VIRGINIA))
        self.assertEqual((found.name, found.gives.iops), ("m4.large", math.inf))
        self.cli.type_zones.assert_not_called()

    def test_a_type_that_is_not_listed(self) -> None:
        """Its region doesn't have it."""
        with self.assertRaisesRegex(TypeNotListed, "^m4.large is not listed in us-east-1$"):
            self.types().today(machine(kind="m4.large", place=VIRGINIA))
