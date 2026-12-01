"""Azure's VM sizes as the account part compares them."""

import math
import unittest
from typing import Any, Dict, FrozenSet, List, Tuple
from unittest import mock

from tests.unit.account import EASTUS
from tests.unit.vms import machine
from zoorik.account.azure_machines import AzureVmTypes, SizeName, size_name, vm_type
from zoorik.account.machines import Amounts, VmType
from zoorik.account.model import Feature
from zoorik.cloud.azure import AzureCli, ComputeSku, RegionSkus
from zoorik.errors import TypeNotListed

# What Azure listed of Standard_D4s_v5 on 1 Dec 2026.
D4S: Dict[str, str] = {
    "vCPUsAvailable": "4",
    "MemoryGB": "16",
    "CpuArchitectureType": "x64",
    "vCPUsPerCore": "2",
    "MaxDataDiskCount": "8",
    "MaxNetworkInterfaces": "2",
    "UncachedDiskIOPS": "6400",
    "UncachedDiskBytesPerSecond": "145000000",
    "CombinedTempDiskAndCachedIOPS": "19000",
    "CombinedTempDiskAndCachedReadBytesPerSecond": "250000000",
    "CombinedTempDiskAndCachedWriteBytesPerSecond": "250000000",
    "MaxResourceVolumeMB": "0",
    "PremiumIO": "True",
    "HyperVGenerations": "V1,V2",
    "DiskControllerTypes": "SCSI",
    "EncryptionAtHostSupported": "True",
    "AcceleratedNetworkingEnabled": "True",
    "RetirementDateUtc": "01/01/9999",
}


def sku(name: str = "Standard_D4s_v5", offered: bool = True, **changes: Any) -> ComputeSku:
    """Make a VM size that Azure offers in zones 1 and 2, with what it lists changed; "" for what it doesn't list."""
    listed = {name: value for name, value in {**D4S, **changes}.items() if value}
    return ComputeSku("virtualMachines", name, "", listed, frozenset(("1", "2")), offered, frozenset(("1",)))


def made(name: str = "Standard_D4s_v5", sure: bool = True, **changes: Any) -> VmType:
    """Make the type of a size that lists its vCPUs and memory."""
    found = vm_type(sku(name, **changes), sure)
    assert found is not None
    return found


class NamesTest(unittest.TestCase):
    """What a size's name says."""

    def test_names(self) -> None:
        """Its series, what it has by letter, and its version; constrained vCPUs and accelerators say nothing."""
        for name, expected in (
            ("Standard_D4s_v5", SizeName("d", "s", 5)),
            ("Standard_E8-4ads_v5", SizeName("e", "ads", 5)),
            ("Standard_B2ms", SizeName("b", "ms", 0)),
            ("Standard_DS3_v2", SizeName("ds", "", 2)),
            ("Standard_DC4as_v5", SizeName("dc", "as", 5)),
            ("Standard_E48bds_v5", SizeName("e", "bds", 5)),
            ("Standard_NC6s_v3", SizeName("nc", "s", 3)),
            ("Standard_NV36ads_A10_v5", SizeName("nv", "ads", 5)),
            ("Standard_NC24lds_xl_RTXPRO6000BSE_v6", SizeName("nc", "lds", 6)),
            ("Standard_DC16as_cc_v5", SizeName("dc", "as", 5)),
            ("Standard_M96s_1_v3", SizeName("m", "s", 3)),
            ("Basic_A1", SizeName("", "", 0)),
            ("", SizeName("", "", 0)),
        ):
            with self.subTest(name):
                self.assertEqual(size_name(name), expected)


class AzureTypeTest(unittest.TestCase):
    """vm_type."""

    def test_a_size_with_everything_it_lists(self) -> None:
        """4 vCPUs x 500 Mbit/s = 2,000; its core is 200, as Microsoft's figures compare it with those that list one."""
        gives = Amounts(
            vcpus=4,
            vcpus_burst=4,
            memory=16,
            network=2000,
            network_burst=2000,
            iops=6400,
            iops_burst=6400,
            mbps=145,
            mbps_burst=145,
            cached_iops=19000,
            cached_mbps=250,
            temp_disk=0,
            slots=8,
            nics=2,
            addresses=math.inf,
            core=200,
            generation=5,
        )
        has = {Feature.SCSI, Feature.GENERATION_1, Feature.GENERATION_2, Feature.PREMIUM, Feature.HOST_ENCRYPTION}
        has |= {Feature.TRUSTED_LAUNCH, Feature.ACCELERATED_NETWORK, Feature.NO_TEMP_DISK}
        zones = frozenset(("", "1", "2"))
        expected = VmType("Standard_D4s_v5", "x86", 4, 2, gives, "", frozenset(has), zones)
        self.assertEqual(made(), expected)

    def test_what_a_size_does_not_list_is_nothing_to_move_to_and_everything_to_move_from(self) -> None:
        """Its limits; a size without a listed cache has none that is sure."""
        shown = {"vCPUsAvailable": "4", "MemoryGB": "16", "CpuArchitectureType": "x64"}
        unlisted = {**dict.fromkeys(D4S, ""), **shown}
        names = ("iops", "mbps", "cached_iops", "cached_mbps", "slots", "nics", "core")
        for sure, figure in ((True, 0.0), (False, math.inf)):
            gives = made("Standard_X4_v9", sure, **unlisted).gives
            with self.subTest(sure):
                self.assertEqual([getattr(gives, name) for name in names], [figure] * len(names))

    def test_a_size_that_lists_no_threads_to_a_core(self) -> None:
        """How fast its vCPU is isn't known."""
        for sure, core in ((True, 0.0), (False, math.inf)):
            with self.subTest(sure):
                self.assertEqual(made("Standard_D4s_v6", sure, vCPUsPerCore="0").gives.core, core)

    def test_a_size_that_lists_no_vcpus_or_no_memory_is_none(self) -> None:
        """Nothing can be held against it."""
        self.assertIsNone(vm_type(sku(vCPUsAvailable=""), sure=True))
        self.assertIsNone(vm_type(sku(MemoryGB=""), sure=False))

    def test_a_size_of_neither_architecture_is_none(self) -> None:
        """It isn't an ARM one."""
        for listed in ("", "x86", "Riscv64"):
            for sure in (True, False):
                with self.subTest(listed, sure=sure):
                    self.assertIsNone(vm_type(sku(CpuArchitectureType=listed), sure))

    def test_a_constrained_size_has_the_vcpus_that_it_runs(self) -> None:
        """Standard_E8-4as_v5 has the memory of 8 vCPUs and runs 4."""
        found = made("Standard_E8-4as_v5", vCPUs="8", MemoryGB="64")
        self.assertEqual((found.vcpus, found.gives.vcpus, found.gives.memory), (4, 4, 64))

    def test_how_much_a_size_is_sure_to_send(self) -> None:
        """500 Mbit/s a vCPU, at most 24,000 and less in some series; nothing is sure of the others."""
        for name, vcpus, mbits in (
            ("Standard_D2s_v3", "2", 1000),
            ("Standard_D8s_v3", "8", 2000),
            ("Standard_D16s_v3", "16", 2000),
            ("Standard_E16s_v3", "16", 8000),
            ("Standard_D8as_v5", "8", 4000),
            ("Standard_E64s_v5", "64", 24000),
            ("Standard_E20bs_v5", "20", 10000),
            ("Standard_E64bs_v5", "64", 16000),
            ("Standard_E96bds_v5", "96", 16000),
            ("Standard_E64bs_v6", "64", 24000),
            ("Standard_D8ps_v6", "8", 4000),
            ("Standard_F8as_v6", "8", 4000),
            ("Standard_B2als_v2", "2", 6250),
            ("Standard_B2ms", "2", 0),
            ("Standard_DS3_v2", "4", 0),
            ("Standard_D4_v2", "8", 0),
            ("Standard_FX4mds", "4", 0),
            ("Standard_L8s_v3", "8", 0),
            ("Standard_M8ms", "8", 0),
            ("Standard_D8ns_v6", "8", 0),
            ("Standard_D8nds_v6", "8", 0),
        ):
            with self.subTest(name):
                found = made(name, vCPUsAvailable=vcpus).gives
                self.assertEqual((found.network, found.network_burst), (mbits, mbits))

    def test_how_much_todays_size_sends_at_most_is_not_known(self) -> None:
        """What the VM sent is what it needs."""
        found = made(sure=False).gives
        self.assertEqual((found.network, found.network_burst), (math.inf, math.inf))

    def test_how_much_a_burstable_size_runs_all_day(self) -> None:
        """Of version 2 by its letter, of the first by its name. B2s: 2 vCPUs x 20% = 0.4."""
        for name, vcpus, all_day in (
            ("Standard_B2ts_v2", "2", 0.4),
            ("Standard_B2ats_v2", "2", 0.4),
            ("Standard_B2pts_v2", "2", 0.4),
            ("Standard_B2ls_v2", "2", 0.6),
            ("Standard_B2als_v2", "2", 0.6),
            ("Standard_B4s_v2", "4", 1.6),
            ("Standard_B4as_v2", "4", 1.6),
            ("Standard_B1ls", "1", 0.05),
            ("Standard_B1s", "1", 0.1),
            ("Standard_B1ms", "1", 0.2),
            ("Standard_B2s", "2", 0.4),
            ("Standard_B2ms", "2", 0.6),
            ("Standard_B4ms", "4", 0.9),
            ("Standard_B8ms", "8", 1.36),
            ("Standard_B12ms", "12", 2.04),
            ("Standard_B16ms", "16", 2.72),
            ("Standard_B20ms", "20", 3.4),
        ):
            for sure in (True, False):
                found = made(name, sure, vCPUsAvailable=vcpus).gives
                with self.subTest(name, sure=sure):
                    self.assertAlmostEqual(found.vcpus, all_day)
                    self.assertEqual(found.vcpus_burst, int(vcpus))

    def test_a_burstable_size_that_is_not_known(self) -> None:
        """It runs nothing all day that is sure, and may run all of its vCPUs."""
        for sure, vcpus in ((True, 0), (False, 4)):
            with self.subTest(sure):
                self.assertEqual(made("Standard_B4x_v3", sure).gives.vcpus, vcpus)

    def test_how_fast_a_core_is(self) -> None:
        """As the size lists it, else as Microsoft's figures compare its series, else by its threads a core."""
        cases: List[Tuple[str, Dict[str, Any], float]] = [
            ("Standard_D4s_v3", {"ACUs": "160"}, 160),
            ("Standard_D4s_v5", {"ACUs": "0"}, 200),
            ("Standard_B2ms", {}, 210),
            ("Standard_B2s_v2", {}, 200),
            ("Standard_B2as_v2", {}, 230),
            ("Standard_D4as_v4", {}, 230),
            ("Standard_E80ids_v4", {}, 195),
            ("Standard_E4ads_v4", {}, 230),
            ("Standard_D4ds_v5", {}, 200),
            ("Standard_E4s_v5", {}, 200),
            ("Standard_D4as_v5", {}, 500),
            ("Standard_E4as_v5", {}, 500),
            ("Standard_D4s_v6", {}, 500),
            ("Standard_F4as_v6", {"vCPUsPerCore": "1"}, 1000),
            ("Standard_B2pls_v2", {"vCPUsPerCore": "1"}, 1000),
        ]
        for name, listed, core in cases:
            with self.subTest(name):
                self.assertEqual(made(name, **listed).gives.core, core)

    def test_the_generation_of_a_core(self) -> None:
        """Its version; version 2 of the B series is of the others' fifth, and no other series is compared."""
        for name, generation in (
            ("Standard_D4s_v5", 5),
            ("Standard_E4as_v6", 6),
            ("Standard_F4s_v2", 2),
            ("Standard_B2s_v2", 5),
            ("Standard_B2ms", 0),
            ("Standard_DS3_v2", 0),
            ("Standard_L8s_v3", 0),
        ):
            with self.subTest(name):
                self.assertEqual(made(name).gives.generation, generation)

    def test_what_sets_a_size_apart(self) -> None:
        """A size with GPUs or FPGAs, or for high performance or confidential computing, is like none but itself."""
        for name, kin in (
            ("Standard_NC6s_v3", "standard_nc6s_v3"),
            ("Standard_NV36ads_A10_v5", "standard_nv36ads_a10_v5"),
            ("Standard_NC80adis_H100_v5", "standard_nc80adis_h100_v5"),
            ("Standard_EC16as_cc_v5", "standard_ec16as_cc_v5"),
            ("Standard_PB6s", "standard_pb6s"),
            ("Standard_HB120rs_v3", "standard_hb120rs_v3"),
            ("Standard_DC4as_v5", "standard_dc4as_v5"),
            ("Standard_EC4as_v5", "standard_ec4as_v5"),
            ("Standard_E4s_v5", ""),
            ("Standard_M8ms", ""),
        ):
            with self.subTest(name):
                self.assertEqual(made(name).kin, kin)

    def test_each_feature(self) -> None:
        """As the size lists it, and not otherwise."""
        cases: List[Tuple[Feature, Dict[str, Any], Dict[str, Any]]] = [
            (Feature.SCSI, {"DiskControllerTypes": "SCSI,NVMe"}, {"DiskControllerTypes": "NVMe"}),
            (Feature.NVME, {"DiskControllerTypes": "SCSI,NVMe"}, {"DiskControllerTypes": "SCSI"}),
            (Feature.GENERATION_1, {"HyperVGenerations": "V1"}, {"HyperVGenerations": "V2"}),
            (Feature.GENERATION_2, {"HyperVGenerations": "V1,V2"}, {"HyperVGenerations": "V1"}),
            (Feature.PREMIUM, {"PremiumIO": "True"}, {"PremiumIO": "False"}),
            (Feature.HOST_ENCRYPTION, {}, {"EncryptionAtHostSupported": "False"}),
            (Feature.TRUSTED_LAUNCH, {}, {"TrustedLaunchDisabled": "True"}),
            (Feature.ACCELERATED_NETWORK, {}, {"AcceleratedNetworkingEnabled": "False"}),
            (Feature.TEMP_DISK, {"MaxResourceVolumeMB": "76800"}, {}),
            (Feature.NO_TEMP_DISK, {}, {"MaxResourceVolumeMB": "76800"}),
            (Feature.NO_TEMP_DISK, {}, {"NvmeDiskSizeInMiB": "450560"}),
        ]
        for feature, listed, unlisted in cases:
            with self.subTest(feature):
                self.assertIn(feature, made(**listed).has)
                self.assertNotIn(feature, made(**unlisted).has)

    def test_write_accelerator_is_of_no_size_that_is_offered(self) -> None:
        """Only the M series takes it, and nothing it sends is sure."""
        self.assertNotIn(Feature.WRITE_ACCELERATOR, made("Standard_M8ms").has)

    def test_ultra_disk_is_sure_where_every_zone_has_it(self) -> None:
        """Zones 1 and 2 offer the size, and zone 1 alone Ultra Disk with it."""
        for zones, ultra in ((frozenset(("1", "2")), True), (frozenset(("1",)), False)):
            record = ComputeSku("virtualMachines", "Standard_X", "", D4S, frozenset(("1", "2")), True, zones)
            found = vm_type(record, sure=True)
            assert found is not None
            with self.subTest(zones):
                self.assertIs(Feature.ULTRA in found.has, ultra)

    def test_where_there_are_no_zones_ultra_disk_is_what_the_size_says(self) -> None:
        """Of itself."""
        nowhere: FrozenSet[str] = frozenset()
        for listed, ultra in (("True", True), ("False", False)):
            capabilities = {**D4S, "UltraSSDAvailable": listed}
            found = vm_type(ComputeSku("virtualMachines", "Standard_X", "", capabilities, nowhere, True, nowhere), True)
            assert found is not None
            with self.subTest(listed):
                self.assertIs(Feature.ULTRA in found.has, ultra)

    def test_where_a_size_is_offered(self) -> None:
        """In its zones, and to a VM in none; one that Azure retires, or that isn't offered, is offered nowhere."""
        self.assertEqual(made().zones, {"", "1", "2"})
        self.assertEqual(made(RetirementDateUtc="11/15/2028").zones, frozenset())
        found = vm_type(sku(offered=False), sure=True)
        assert found is not None
        self.assertEqual(found.zones, frozenset())

    def test_an_arm_size(self) -> None:
        """By its architecture."""
        self.assertEqual(made("Standard_D4ps_v6", CpuArchitectureType="Arm64").architecture, "arm64")


class AzureTypesTest(unittest.TestCase):
    """AzureVmTypes."""

    def types(self, *sizes: ComputeSku) -> AzureVmTypes:
        """Make the types of a region whose SKUs are these."""
        self.cli = mock.create_autospec(AzureCli, instance=True)
        self.cli.compute_skus.return_value = RegionSkus({size.name.lower(): size for size in sizes}, {})
        return AzureVmTypes(self.cli)

    def test_the_sizes_a_vm_may_take(self) -> None:
        """Those of its subscription and region that list their vCPUs and memory, each with what it is sure to give."""
        types = self.types(
            sku(), sku("Standard_D8s_v5", vCPUsAvailable="8", UncachedDiskIOPS=""), sku("Standard_X", vCPUsAvailable="")
        )
        found: List[Any] = [(kind.name, kind.gives.iops) for kind in types.offered(EASTUS)]
        self.assertEqual(found, [("Standard_D4s_v5", 6400), ("Standard_D8s_v5", 0)])
        self.cli.compute_skus.assert_called_with("sub-one", "eastus")

    def test_a_vms_own_size(self) -> None:
        """Whatever case its name is written in, with the most that it may give."""
        found = self.types(sku(UncachedDiskIOPS="")).today(machine(kind="standard_d4S_V5"))
        self.assertEqual((found.name, found.gives.iops, found.gives.network), ("Standard_D4s_v5", math.inf, math.inf))

    def test_a_size_that_is_not_listed(self) -> None:
        """Not at all, or without its vCPUs."""
        for types in (self.types(), self.types(sku(vCPUsAvailable=""))):
            with self.assertRaisesRegex(TypeNotListed, "^Standard_D4s_v5 is not listed in eastus$"):
                types.today(machine(kind="Standard_D4s_v5"))
