"""The machine types a region offers, as step 4 compares them: Azure's VM sizes and AWS's instance types.

Each keeps its size, architecture, zones and disks; an AWS type also keeps the VPC CNI's max pods, and the EBS CSI
driver's slots follow the driver's rule.
"""

import unittest
from dataclasses import replace
from typing import Any, Mapping, Optional, Set, Tuple
from unittest import mock

from tests.unit.ec2 import NO_TYPE_FACTS
from tests.unit.fleet import disk
from zoorik.cloud.aws import AwsCli, InstanceType
from zoorik.cloud.azure import AzureCli, ComputeSku, RegionSkus
from zoorik.cloud.gpus import Gpus
from zoorik.kubectl.objects import PersistentVolume
from zoorik.kubernetes.catalogue import (
    AUTO_MODE_NODE,
    AZURE_DISK,
    DATA_DISKS,
    EBS,
    NODE,
    OWN,
    PREMIUM,
    PROVISIONED_NODE,
    SHARED,
    SPOT_NODE,
    ULTRA,
    AwsCatalogue,
    AzureCatalogue,
    EniPods,
    MachineType,
    Slots,
    aws_architecture,
    aws_type,
    azure_type,
    disk_needs,
    ebs_slots,
)

REGION = "westeurope"
T4 = Gpus("NVIDIA", "T4", 16384, 1)
SIZE_CAPABILITIES = {
    "vCPUs": "4",
    "vCPUsAvailable": "4",
    "MemoryGB": "16",
    "CpuArchitectureType": "x64",
    "PremiumIO": "True",
    "EncryptionAtHostSupported": "True",
    "MaxDataDiskCount": "8",
    "UltraSSDAvailable": "True",
}


def size(capabilities: Mapping[str, str], **changes: Any) -> ComputeSku:
    """Make the VM size Standard_D4s_v5 with capabilities, offered in zones 1, 2 and 3 and with Ultra Disk in zone 1."""
    made = ComputeSku(
        resource_type="virtualMachines",
        name="Standard_D4s_v5",
        family="standardDSv5Family",
        capabilities=capabilities,
        zones=frozenset({"1", "2", "3"}),
        offered=True,
        ultra_ssd_zones=frozenset({"1"}),
    )
    return replace(made, **changes)


def instance_type(name: str = "m6i.large", **changes: Any) -> InstanceType:
    """Make a Nitro instance type of 2 vCPUs and 8 GiB, 3 interfaces of 10 addresses each, and no listed EBS limit."""
    made = InstanceType(
        name=name,
        vcpus=2,
        memory_mib=8192,
        architectures=("x86_64",),
        burstable=False,
        gpu=False,
        hvm=True,
        max_attachments=None,
        attachment_limit=None,
        ebs_nvme="required",
        baseline_iops=None,
        baseline_mbps=None,
        store_disks=0,
        store_nvme=None,
        max_interfaces=3,
        ipv4_per_interface=10,
        facts=NO_TYPE_FACTS,
    )
    return replace(made, **changes)


class AzureTypeTest(unittest.TestCase):
    """A VM size as step 4 compares it."""

    def test_a_size_keeps_its_zones_disks_and_ultra_disk_as_aks_names_them(self) -> None:
        """Zones become AKS zone labels; Premium SSD, Ultra Disk and the data-disk slots come from its capabilities."""
        self.assertEqual(
            azure_type(REGION, size(SIZE_CAPABILITIES)),
            MachineType(
                name="Standard_D4s_v5",
                vcpus=4,
                memory_mib=16384,
                architecture="amd64",
                burstable=False,
                gpu=False,
                zones=frozenset({"westeurope-1", "westeurope-2", "westeurope-3"}),
                regional=True,
                premium_io=True,
                ultra_zones=frozenset({"westeurope-1"}),
                ultra_regional=True,
                attach={AZURE_DISK: Slots(DATA_DISKS, 8)},
                os_disk_gb=0,
                store=False,
                pods=None,
                lacks=frozenset(),
            ),
        )

    def test_a_size_has_room_for_an_os_disk_on_its_local_storage(self) -> None:
        """In its cache, where it has one for that, else on its temporary disk: figures as Azure lists them.

        D8ds v5 300 GB, D4ads v5 150, D4as v4 100 of cache beside 32, and D4s v5 none. A size that takes it on NVMe
        alone, as the D4ads v6, has none here. The largest is 2,040 GB; one that lists no figure has none.
        """
        on, cache, temporary = "EphemeralOSDiskSupported", "CachedDiskBytes", "MaxResourceVolumeMB"
        places = "SupportedEphemeralOSDiskPlacements"
        cases: Mapping[str, Tuple[Mapping[str, str], int]] = {
            "D8ds v5": ({on: "True", places: "ResourceDisk", temporary: "307200"}, 300),
            "D4ads v5": ({on: "True", places: "ResourceDisk", temporary: "153600"}, 150),
            "D4as v4": ({on: "True", places: "ResourceDisk,CacheDisk", cache: "107374182400", temporary: "32768"}, 100),
            "D4s v5": ({on: "False", temporary: "0"}, 0),
            "not supported": ({on: "False", places: "ResourceDisk", temporary: "153600"}, 0),
            "D4ads v6": ({on: "True", places: "NvmeDisk", temporary: "0"}, 0),
            "NVMe beside a temporary disk": ({on: "True", places: "NvmeDisk", temporary: "153600"}, 0),
            "cached and large": ({on: "True", places: "CacheDisk", cache: str(4096 * 2**30)}, 2040),
            "large": ({on: "True", places: "ResourceDisk", temporary: str(4096 * 1024)}, 2040),
            "no figure": ({on: "True", places: "ResourceDisk"}, 0),
            "no figure of cache": ({on: "True", places: "CacheDisk,ResourceDisk", temporary: "153600"}, 0),
        }
        for name, (capabilities, expected) in cases.items():
            with self.subTest(name):
                kind = azure_type(REGION, size({**SIZE_CAPABILITIES, **capabilities}))
                assert kind is not None
                self.assertEqual(kind.os_disk_gb, expected)

    def test_a_restricted_size_is_offered_nowhere(self) -> None:
        """A size the subscription may not use lists no zones and isn't offered in the region."""
        kind = azure_type(REGION, size(SIZE_CAPABILITIES, zones=frozenset(), offered=False))
        assert kind is not None
        self.assertEqual((kind.zones, kind.regional), (frozenset(), False))

    def test_a_size_without_its_figures_or_of_another_architecture_is_left_out(self) -> None:
        """A size that lacks its vCPUs, its memory or a known CPU architecture gives no type."""
        for left_out in ("vCPUsAvailable", "MemoryGB", "CpuArchitectureType"):
            with self.subTest(left_out):
                capabilities = {key: value for key, value in SIZE_CAPABILITIES.items() if key != left_out}
                self.assertIsNone(azure_type(REGION, size(capabilities)))
        self.assertIsNone(azure_type(REGION, size({**SIZE_CAPABILITIES, "CpuArchitectureType": "Other"})))

    def test_a_constrained_size_has_the_vcpus_it_runs(self) -> None:
        """Standard_E16-4as_v5 lists the 16 vCPUs of the size it is made from, and runs 4."""
        kind = azure_type(REGION, size({**SIZE_CAPABILITIES, "vCPUs": "16"}, name="Standard_E16-4as_v5"))
        assert kind is not None
        self.assertEqual(kind.vcpus, 4)

    def test_a_size_that_aks_takes_for_no_node_lacks_it(self) -> None:
        """One below 2 vCPUs or 4 GiB, one without encryption at host, and a confidential one can be no node.

        Node auto-provisioning makes no constrained size and no isolated one, and an agent pool takes both. A size that
        says it has no Spot machines can be no node on spot.
        """
        cases: Mapping[str, Tuple[Mapping[str, str], Set[str]]] = {
            "Standard_D4s_v5": ({}, set()),
            "Standard_A2_v2": ({"vCPUs": "2", "vCPUsAvailable": "2", "MemoryGB": "4"}, set()),
            "Standard_A1_v2": ({"vCPUs": "1", "vCPUsAvailable": "1", "MemoryGB": "4"}, {NODE}),
            "Standard_F2s_v2": ({"vCPUs": "2", "vCPUsAvailable": "2", "MemoryGB": "3.5"}, {NODE}),
            "Standard_D4_v2": ({"EncryptionAtHostSupported": "False"}, {NODE}),
            "Standard_DC4as_v5": ({}, {NODE}),
            "Standard_EC4as_v5": ({}, {NODE}),
            "Standard_E16-4as_v5": ({"vCPUs": "16"}, {PROVISIONED_NODE}),
            "Standard_E64i_v3": ({}, {PROVISIONED_NODE}),
            "Standard_E64is_v3": ({}, {PROVISIONED_NODE}),
            "Standard_M16ls_v4": ({"LowPriorityCapable": "False"}, {SPOT_NODE}),
            "Standard_E16as_v5": ({"LowPriorityCapable": "True"}, set()),
        }
        for name, (capabilities, lacks) in cases.items():
            with self.subTest(name):
                kind = azure_type(REGION, size({**SIZE_CAPABILITIES, **capabilities}, name=name))
                assert kind is not None
                self.assertEqual(kind.lacks, lacks)
        unsaid = {key: value for key, value in SIZE_CAPABILITIES.items() if key != "EncryptionAtHostSupported"}
        kind = azure_type(REGION, size(unsaid))
        assert kind is not None
        self.assertEqual(kind.lacks, {NODE})

    def test_an_n_series_size_has_gpus_whatever_it_lists(self) -> None:
        """A GPU size that lists no GPUs, in any letter case, is one; a size of another series isn't."""
        names = {"Standard_NV4ads_V710_v5": True, "standard_nc6s_v3": True, "Standard_D4s_v5": False}
        for name, gpu in names.items():
            with self.subTest(name):
                kind = azure_type(REGION, size(SIZE_CAPABILITIES, name=name))
                assert kind is not None
                self.assertIs(kind.gpu, gpu)

    def test_a_size_keeps_the_gpus_it_has_whole(self) -> None:
        """An NC4as T4 v3 has a T4, and a size with a part of a GPU none that is known."""
        for name, gpus in {"Standard_NC4as_T4_v3": T4, "Standard_NV6ads_A10_v5": None}.items():
            kind = azure_type(REGION, size({**SIZE_CAPABILITIES, "GPUs": "1"}, name=name))
            assert kind is not None
            self.assertEqual((kind.gpu, kind.gpus), (True, gpus))

    def test_the_catalogue_keeps_the_sizes_that_give_their_figures(self) -> None:
        """The subscription's sizes in the region, by name in lowercase, without one that lacks its vCPUs."""
        cli = mock.create_autospec(AzureCli, instance=True)
        partial = size({"MemoryGB": "16"}, name="Standard_X1")
        cli.compute_skus.return_value = RegionSkus(
            {"standard_d4s_v5": size(SIZE_CAPABILITIES), "standard_x1": partial}, {}
        )
        found = AzureCatalogue(cli).types("sub-one", REGION)
        self.assertEqual(sorted(found), ["standard_d4s_v5"])
        cli.compute_skus.assert_called_once_with("sub-one", REGION)


class DiskNeedsTest(unittest.TestCase):
    """The kinds of Azure disk that not every size takes."""

    def test_premium_tiers_in_any_case_and_in_tree_disks_need_a_size_that_takes_them(self) -> None:
        """Ultra Disk needs both kinds; a standard disk, a disk with no tier and another driver's volume need none."""
        tiers = {
            "Premium_LRS": {PREMIUM},
            "premium_zrs": {PREMIUM},
            "PremiumV2_LRS": {PREMIUM},
            "UltraSSD_LRS": {PREMIUM, ULTRA},
            "StandardSSD_LRS": set(),
            None: set(),
        }
        self.assertEqual({tier: disk_needs([disk("pv", tier)]) for tier in tiers}, tiers)
        self.assertEqual(disk_needs([disk("pv", in_tree=True)]), {PREMIUM})
        self.assertEqual(disk_needs([PersistentVolume("pv", EBS, "Premium_LRS", None, False, "")]), set())
        self.assertEqual(disk_needs([disk("pv-1"), disk("pv-2", "Premium_LRS")]), {PREMIUM})

    def test_a_size_with_premium_io_gives_premium_disks(self) -> None:
        """Ultra Disk is a pool's setting, so no size gives it as it comes."""
        kinds = [azure_type(REGION, size({**SIZE_CAPABILITIES, "PremiumIO": value})) for value in ("True", "False")]
        self.assertEqual([each.gives for each in kinds if each is not None], [{PREMIUM}, set()])


class AwsTypeTest(unittest.TestCase):
    """An instance type as step 4 compares it, with the VPC CNI's max pods and the EBS CSI driver's slots."""

    def test_a_type_with_gpus_has_them(self) -> None:
        """An instance type with GPU details is a GPU type; one without isn't."""
        kinds = (aws_type(instance_type(gpu=gpu), "amd64", ("eu-west-1a",)) for gpu in (False, True))
        self.assertEqual([kind.gpu for kind in kinds], [False, True])
        kinds = (aws_type(instance_type(gpu=True, gpus=gpus), "amd64", ()) for gpus in (T4, None))
        self.assertEqual([kind.gpus for kind in kinds], [T4, None])

    def test_a_type_that_eks_takes_for_no_node_lacks_it(self) -> None:
        """A type without HVM and the first Graviton can be no node; Auto Mode's are of its families and of 2 vCPUs.

        Its families are with GPUs too, except g6f, whose machines have parts of one.
        """
        cases: Mapping[str, Tuple[InstanceType, Set[str]]] = {
            "m6i.large": (instance_type(), set()),
            "m5.metal": (instance_type("m5.metal", vcpus=96), set()),
            "no HVM": (instance_type("m4.large", hvm=False), {NODE}),
            "a1.large": (instance_type("a1.large"), {NODE, AUTO_MODE_NODE}),
            "m3.large": (instance_type("m3.large"), {AUTO_MODE_NODE}),
            "m7a.medium": (instance_type("m7a.medium", vcpus=1), {AUTO_MODE_NODE}),
            "t3.small": (instance_type("t3.small"), {AUTO_MODE_NODE}),
            "g4dn.xlarge": (instance_type("g4dn.xlarge"), set()),
            "p6-b300.48xlarge": (instance_type("p6-b300.48xlarge"), set()),
            "g6f.large": (instance_type("g6f.large"), {AUTO_MODE_NODE}),
        }
        found = {name: aws_type(kind, "amd64", ()).lacks for name, (kind, _) in cases.items()}
        self.assertEqual(found, {name: lacks for name, (_, lacks) in cases.items()})

    def test_the_smallest_sizes_of_a_family_are_no_auto_mode_nodes(self) -> None:
        """A nano, micro or small size lacks it whatever its family and its vCPUs; a medium one doesn't."""
        sizes = ("nano", "micro", "small", "medium")
        found = [AUTO_MODE_NODE in aws_type(instance_type(f"m6g.{each}"), "arm64", ()).lacks for each in sizes]
        self.assertEqual(found, [True, True, True, False])

    def test_a_type_with_instance_store_has_it(self) -> None:
        """An instance type with instance-store disks has instance store; one without hasn't."""
        kinds = (aws_type(instance_type(store_disks=disks), "amd64", ("eu-west-1a",)) for disks in (0, 1))
        self.assertEqual([kind.store for kind in kinds], [False, True])

    def test_a_type_keeps_its_zones_and_the_vpc_cnis_max_pods(self) -> None:
        """3 interfaces of 10 addresses give 3 x 9 + 2 = 29 pods, and 3 x 9 x 16 + 2 = 434 with prefix delegation.

        With one interface unused they give 2 x 9 + 2 = 20, and with 2 pods set apart 27.
        """
        kind = aws_type(instance_type(), "amd64", ("eu-west-1a", "eu-west-1b"))
        pods = EniPods(3, 9)
        self.assertEqual(kind.pods, pods)
        self.assertEqual([pods.figure(0, 0), pods.figure(1, 0), pods.figure(0, 2), pods.prefix], [29, 20, 27, 434])
        self.assertEqual((kind.zones, kind.regional), (frozenset({"eu-west-1a", "eu-west-1b"}), False))
        self.assertEqual(kind.attach, {EBS: Slots(SHARED, 27)})

    def test_ebs_slots_follow_the_drivers_rule(self) -> None:
        """A Nitro type has its listed limit, shared or its own, and a Xen type 39 whatever it lists.

        A Nitro type that lists none has 28 less one interface, 27, and with two NVMe instance-store disks 25. A listed
        limit already leaves those disks out: m6id.large has one and lists 26, m6idn.32xlarge has four and lists 23.
        """
        cases = {
            "dedicated": (instance_type(max_attachments=128, attachment_limit="dedicated"), Slots(OWN, 128)),
            "m6i.large": (instance_type(max_attachments=27, attachment_limit="shared"), Slots(SHARED, 27)),
            "m6id.large": (
                instance_type(max_attachments=26, attachment_limit="shared", store_disks=1, store_nvme="required"),
                Slots(SHARED, 26),
            ),
            "m6idn.32xlarge": (
                instance_type(max_attachments=23, attachment_limit="shared", store_disks=4, store_nvme="required"),
                Slots(SHARED, 23),
            ),
            "Nitro": (instance_type(), Slots(SHARED, 27)),
            "Nitro with instance store": (instance_type(store_disks=2, store_nvme="required"), Slots(SHARED, 25)),
            "Nitro whose instance store isn't NVMe": (
                instance_type(store_disks=2, store_nvme="unsupported"),
                Slots(SHARED, 27),
            ),
            "Xen": (instance_type(ebs_nvme="unsupported"), Slots(OWN, 39)),
            "Xen with a listed limit": (instance_type(ebs_nvme="unsupported", max_attachments=20), Slots(OWN, 39)),
        }
        for name, (kind, slots) in cases.items():
            with self.subTest(name):
                self.assertEqual(ebs_slots(kind), slots)

    def test_architectures_are_named_as_the_kubernetes_label_names_them(self) -> None:
        """x86_64 is amd64 and arm64 stays; a Mac type has no architecture a node runs."""
        cases: Mapping[str, Optional[str]] = {"x86_64": "amd64", "arm64": "arm64", "x86_64_mac": None}
        for name, expected in cases.items():
            with self.subTest(name):
                self.assertEqual(aws_architecture((name,)), expected)

    def test_the_catalogue_joins_each_type_to_its_zones(self) -> None:
        """Types are kept by name in lowercase with the zones that offer them; a Mac type is left out."""
        cli = mock.create_autospec(AwsCli, instance=True)
        mac = instance_type("mac2.metal", architectures=("arm64_mac",))
        cli.instance_types.return_value = {"m6i.large": instance_type(), "mac2.metal": mac}
        cli.type_zones.return_value = {"m6i.large": ("eu-west-1a",)}
        found = AwsCatalogue(cli).types("111122223333", "eu-west-1")
        self.assertEqual(sorted(found), ["m6i.large"])
        self.assertEqual(found["m6i.large"].zones, frozenset({"eu-west-1a"}))
