"""What a VM needs of its type, and which other types hold that."""

import math
import unittest
from dataclasses import replace
from typing import Any, Optional

from tests.unit.vms import amounts, machine, use, vm_type
from zoorik.account.machines import (
    ARM,
    UNKNOWN,
    Amounts,
    DiskLoad,
    VmNeed,
    VmType,
    need_of,
    not_listed,
    rebuilt_on_arm,
    together,
)
from zoorik.account.model import Feature, MachineDisk
from zoorik.errors import TypeNotListed
from zoorik.metrics.model import OS_DISK, QUIET, Load, MachineUse

# 8 vCPUs, 32 GiB, 10,000 Mbit/s, 10,000 IOPS, 1,000 MB/s, and a host cache of 20,000 IOPS and 2,000 MB/s.
TODAY = vm_type("D8", 8, 32)
IDLE = DiskLoad(QUIET, QUIET, QUIET)
CACHED = (MachineDisk("/disks/one", OS_DISK, cached=True),)


def load(iops: float, mbps: float) -> Load:
    """Make a load of so many IOPS and MB/s."""
    return Load(iops, mbps, 0.0, 0.0)


def need(
    today: VmType = TODAY,
    did: Optional[MachineUse] = None,
    loads: Optional[DiskLoad] = IDLE,
    pooled: bool = False,
    **changes: Any,
) -> VmNeed:
    """Work out what a VM of a type needs; it did nothing unless a test says otherwise."""
    return need_of(machine(**changes), today, use(0.0, 32.0, sent=0.0) if did is None else did, loads, pooled)


class MeasuredTest(unittest.TestCase):
    """A VM whose 14 days are known needs its busiest minute and 30% more, and no more than it has today."""

    def test_its_vcpus(self) -> None:
        """28% of 8 vCPUs is 2.24, x 1.3 = 2.912. 90% is 7.2 x 1.3 = 9.36, and 8 is all there is."""
        for cpu, vcpus in ((28.0, 2.912), (90.0, 8.0)):
            with self.subTest(cpu):
                found = need(did=use(cpu, 32.0)).least
                self.assertAlmostEqual(found.vcpus, vcpus)
                self.assertAlmostEqual(found.vcpus_burst, vcpus)

    def test_its_memory(self) -> None:
        """32 - 22.5 = 9.5 GiB, x 1.3 = 12.35; 32 - 4 = 28 x 1.3 = 36.4, and 32 is all there is."""
        for left, memory in ((22.5, 12.35), (4.0, 32.0)):
            with self.subTest(left):
                self.assertAlmostEqual(need(did=use(0.0, left)).least.memory, memory)

    def test_its_network(self) -> None:
        """50 MB/s are 400 Mbit/s, x 1.3 = 520; 1,250 MB/s are 10,000, all there is."""
        for sent, mbits in ((50e6, 520.0), (1250e6, 10_000.0)):
            with self.subTest(sent):
                found = need(did=use(0.0, 32.0, sent=sent)).least
                self.assertAlmostEqual(found.network, mbits)
                self.assertAlmostEqual(found.network_burst, mbits)

    def test_its_disks(self) -> None:
        """1,900 x 1.3 = 2,470 IOPS and 60 x 1.3 = 78 MB/s; 9,000 and 900 pass all there is."""
        for busy, iops, mbps in ((load(1900, 60), 2470.0, 78.0), (load(9000, 900), 10_000.0, 1000.0)):
            with self.subTest(busy):
                found = need(loads=DiskLoad(busy, busy, QUIET)).least
                self.assertAlmostEqual(found.iops, iops)
                self.assertAlmostEqual(found.iops_burst, iops)
                self.assertAlmostEqual(found.mbps, mbps)
                self.assertAlmostEqual(found.mbps_burst, mbps)

    def test_what_a_burstable_type_gives_all_day_and_for_a_time(self) -> None:
        """A type of 2 vCPUs runs 0.6 all day. 50% is 1 vCPU, x 1.3 = 1.3: all day 0.6, and 1.3 for a time.

        100% is 2 vCPUs, which is all it has. 20% is 0.4 x 1.3 = 0.52 of both.
        """
        today = vm_type("B2", 2, 8, gives={"vcpus": 0.6, "vcpus_burst": 2.0})
        for cpu, all_day, burst in ((50.0, 0.6, 1.3), (100.0, 0.6, 2.0), (20.0, 0.52, 0.52)):
            with self.subTest(cpu):
                found = need(today, use(cpu, 8.0)).least
                self.assertAlmostEqual(found.vcpus, all_day)
                self.assertAlmostEqual(found.vcpus_burst, burst)

    def test_a_peak_beyond_what_the_type_is_known_to_burst_to_is_kept(self) -> None:
        """Its type gives 100 Mbit/s all day and 800 for a time, and it sent 1,000."""
        today = vm_type("x", 8, 32, gives={"network": 100, "network_burst": 800})
        found = need(today, use(0.0, 32.0, sent=125e6)).least
        self.assertEqual((found.network, found.network_burst), (100.0, 1000.0))

    def test_only_the_disks_that_the_host_does_not_cache_pass_the_limits_in_a_burst(self) -> None:
        """9,000 IOPS in all, of which 1,000 aren't cached: 10,000 all day, and 1,000 x 1.3 = 1,300 for a time."""
        found = need(loads=DiskLoad(load(9000, 900), load(1000, 100), load(8000, 800))).least
        self.assertEqual((found.iops, found.mbps), (10_000.0, 1000.0))
        self.assertEqual((found.iops_burst, found.mbps_burst), (1300.0, 130.0))


class NotKnownTest(unittest.TestCase):
    """What isn't known of a VM is kept as its type gives it today."""

    def test_what_its_metrics_do_not_say(self) -> None:
        """Each figure apart; nothing holds a network that isn't known of a type with no listed limit."""
        none = use(None, None, sent=None)
        found = need(did=none, loads=None).least
        self.assertEqual((found.vcpus, found.vcpus_burst, found.memory), (8, 8, 32))
        self.assertEqual((found.network, found.network_burst, found.iops, found.mbps), (10_000, 10_000, 10_000, 1000))
        unlimited = vm_type("x", 8, 32, gives={"network": math.inf, "network_burst": math.inf})
        self.assertEqual(need(unlimited, none).least.network, math.inf)

    def test_a_vm_that_is_new_or_whose_metrics_cannot_be_read(self) -> None:
        """It keeps everything."""
        everything = amounts(8, 32, slots=0, nics=1, addresses=0, cached_iops=0, cached_mbps=0)
        self.assertEqual(need(new=True).least, everything)
        self.assertEqual(need_of(machine(), TODAY, None, None, pooled=False).least, everything)

    def test_a_vm_that_an_autoscaler_or_a_scheduler_goes_by(self) -> None:
        """It keeps its vCPUs, its memory and its disks' speed: a smaller one gets busier, and another starts.

        What it sent is known: 400 Mbit/s x 1.3 = 520.
        """
        found = need(did=use(28.0, 22.5, sent=50e6), fixed=False).least
        self.assertEqual((found.vcpus, found.memory, found.iops, found.mbps), (8, 32, 10_000, 1000))
        self.assertAlmostEqual(found.network, 520.0)

    def test_a_vm_whose_disks_are_saved_on_in_a_pool(self) -> None:
        """It keeps its places for disks and their speed, and needs of the rest what it did."""
        found = need(did=use(28.0, 22.5), pooled=True).least
        self.assertEqual((found.iops, found.mbps, found.slots), (10_000, 1000, 8))
        self.assertAlmostEqual(found.vcpus, 2.912)

    def test_a_vm_that_does_not_say_how_many_network_interfaces_it_has(self) -> None:
        """It keeps all that its type takes."""
        self.assertEqual((need(nics=None).least.nics, need(nics=2).least.nics), (4, 2))


class CacheTest(unittest.TestCase):
    """What a VM needs of its host's cache and of its temporary disk."""

    def test_nothing_without_a_cached_disk_and_a_temporary_disk(self) -> None:
        """Nothing uses either."""
        found = need().least
        self.assertEqual((found.cached_iops, found.cached_mbps, found.temp_disk), (0, 0, 0))

    def test_what_its_cached_disks_did(self) -> None:
        """1,000 x 1.3 = 1,300 IOPS and 50 x 1.3 = 65 MB/s; unknown, all of the type's."""
        known = need(loads=DiskLoad(load(1000, 50), QUIET, load(1000, 50)), disks=CACHED).least
        self.assertEqual((known.cached_iops, known.cached_mbps), (1300, 65))
        for found in (
            need(loads=DiskLoad(load(1000, 50), QUIET, UNKNOWN), disks=CACHED),
            need(loads=None, disks=CACHED),
            need(pooled=True, disks=CACHED),
            need(fixed=False, disks=CACHED),
        ):
            self.assertEqual((found.least.cached_iops, found.least.cached_mbps), (20_000, 2000))

    def test_one_cached_disk_is_enough(self) -> None:
        """The VM's other disk isn't cached."""
        disks = (*CACHED, MachineDisk("/disks/two", 0, cached=False))
        found = need(loads=DiskLoad(load(1500, 80), load(500, 30), load(1000, 50)), disks=disks).least
        self.assertEqual((found.cached_iops, found.cached_mbps), (1300, 65))

    def test_a_temporary_disk_that_did_nothing_is_not_needed(self) -> None:
        """A Linux VM's, when its metrics say so."""
        today = vm_type("D8ds", 8, 32, gives={"temp_disk": 307_200}, has=frozenset((Feature.TEMP_DISK,)))
        found = need(today, use(0.0, 32.0, local_operations=0.0))
        self.assertEqual((found.least.temp_disk, found.least.cached_iops, found.has), (0, 0, frozenset()))

    def test_a_temporary_disk_that_did_something_is_needed_whole(self) -> None:
        """100 operations a second x 1.3 = 130 IOPS; how many bytes isn't known. Unknown, all of the type's."""
        today = vm_type("D8ds", 8, 32, gives={"temp_disk": 307_200})
        busy = need(today, use(0.0, 32.0, local_operations=100.0)).least
        self.assertEqual((busy.temp_disk, busy.cached_iops, busy.cached_mbps), (307_200, 130, 2000))
        unknown = need(today, use(0.0, 32.0, local_operations=None)).least
        self.assertEqual((unknown.temp_disk, unknown.cached_iops, unknown.cached_mbps), (307_200, 20_000, 2000))

    def test_a_vm_that_is_not_linux_keeps_its_temporary_disk_or_its_lack_of_one(self) -> None:
        """Azure refuses the change from one to the other."""
        for has in (Feature.TEMP_DISK, Feature.NO_TEMP_DISK):
            today = vm_type("x", 8, 32, has=frozenset((has,)))
            with self.subTest(has):
                self.assertEqual(need(today, linux=False).has, {has})
                self.assertEqual(need(today).has, frozenset())


class FixedFactsTest(unittest.TestCase):
    """What a VM needs whatever it did."""

    def test_what_it_is_attached_to_and_where_it_is(self) -> None:
        """Its disks, its interfaces and their addresses, its zone, and all that it says it must have."""
        found = need(slots=3, nics=2, addresses=6, zone="1", has=frozenset((Feature.TPM,)))
        self.assertEqual((found.least.slots, found.least.nics, found.least.addresses), (3, 2, 6))
        self.assertEqual((found.zones, found.has), ({"1"}, {Feature.TPM}))

    def test_what_its_type_has_that_it_may_go_by(self) -> None:
        """Premium disks, accelerated networking and its hypervisor; nothing else that its type has is asked."""
        kept = (Feature.PREMIUM, Feature.ACCELERATED_NETWORK, Feature.XEN, Feature.NITRO)
        today = vm_type("x", 8, 32, has=frozenset((*kept, Feature.ULTRA, Feature.TPM, Feature.TEMP_DISK)))
        self.assertEqual(need(today).has, frozenset(kept))

    def test_its_architecture_its_vcpus_its_core_and_its_kin(self) -> None:
        """Another type has at most its vCPUs, and no slower or older ones."""
        today = vm_type("x", 8, 32, gives={"core": 210, "generation": 4}, architecture=ARM, kin="g 1 x T4")
        found = need(today)
        self.assertEqual((found.architecture, found.vcpus, found.kin), (ARM, 8, "g 1 x T4"))
        self.assertEqual((found.least.core, found.least.generation), (210, 4))


class MetByTest(unittest.TestCase):
    """VmNeed.met_by."""

    def test_a_type_that_holds_exactly_what_is_needed(self) -> None:
        """A figure that lands a hair below what was measured holds it."""
        found = VmNeed("x86", 8, amounts(8, 32), "", frozenset(), frozenset(("1",)))
        self.assertTrue(found.met_by(TODAY))
        self.assertTrue(found.met_by(vm_type("x", 8 - 1e-12, 32)))
        self.assertTrue(found.met_by(replace(TODAY, zones=frozenset(("1",)))))

    def test_each_figure_must_be_held(self) -> None:
        """One less of any of them doesn't do."""
        asked = amounts(8, 32, temp_disk=10)
        found = VmNeed("x86", 8, asked, "", frozenset(), frozenset(("1",)))
        for name in Amounts._fields:
            short = replace(TODAY, gives=asked._replace(**{name: getattr(asked, name) - 0.5}))
            with self.subTest(name):
                self.assertFalse(found.met_by(short))
                self.assertTrue(found.met_by(replace(TODAY, gives=asked)))

    def test_the_rest_must_match(self) -> None:
        """Another architecture, more vCPUs, other accelerators, a lacking feature and a zone that doesn't offer it."""
        found = VmNeed("x86", 8, amounts(1, 1), "", frozenset((Feature.NVME,)), frozenset(("1",)))
        good = replace(TODAY, has=frozenset((Feature.NVME, Feature.SCSI)))
        self.assertTrue(found.met_by(good))
        for changes in (
            {"architecture": ARM},
            {"vcpus": 16.0},
            {"kin": "g 1 x T4"},
            {"has": frozenset((Feature.SCSI,))},
            {"zones": frozenset(("2", ""))},
        ):
            with self.subTest(changes):
                self.assertFalse(found.met_by(replace(good, **changes)))


class TogetherTest(unittest.TestCase):
    """What one type must hold for every VM of a group."""

    def test_the_largest_need_in_each_figure_and_every_feature_and_zone(self) -> None:
        """One VM has the CPU, the other the memory."""
        one = need(did=use(50.0, 30.0), zone="1", has=frozenset((Feature.ULTRA,)))
        two = need(did=use(10.0, 16.0), zone="2", has=frozenset((Feature.HOST_ENCRYPTION,)))
        found = together([one, two])
        self.assertEqual((found.least.vcpus, found.least.memory), (one.least.vcpus, two.least.memory))
        self.assertEqual(found.zones, {"1", "2"})
        self.assertEqual(found.has, {Feature.ULTRA, Feature.HOST_ENCRYPTION})


class ArmTest(unittest.TestCase):
    """What a VM needs of an ARM type."""

    def test_what_a_rebuilt_vm_has_anew_is_not_asked(self) -> None:
        """Its controller, its generation, its boot mode and its hypervisor, and how fast a thread of its core is."""
        anew = [Feature.SCSI, Feature.NVME, Feature.GENERATION_1, Feature.GENERATION_2]
        anew += [Feature.LEGACY_BIOS, Feature.UEFI, Feature.XEN, Feature.NITRO]
        kept = (Feature.PREMIUM, Feature.ULTRA, Feature.TRUSTED_LAUNCH, Feature.HOST_ENCRYPTION, Feature.TPM)
        found = rebuilt_on_arm(need(has=frozenset((*anew, *kept))), TODAY)
        assert found is not None
        self.assertEqual((found.architecture, found.has), (ARM, frozenset(kept)))
        self.assertEqual((found.least.core, found.least.generation), (0, 5))

    def test_a_vm_whose_vcpus_are_whole_cores_stays(self) -> None:
        """Whether an ARM core is as fast isn't known; nor where its threads aren't, nor of a VM on ARM already."""
        for changes in ({"threads": 1}, {"threads": None}, {"architecture": ARM}):
            today = vm_type("x", 8, 32, **changes)
            with self.subTest(changes):
                self.assertIsNone(rebuilt_on_arm(need(today), today))


class TextsTest(unittest.TestCase):
    """What the report says."""

    def test_a_type_that_is_not_listed(self) -> None:
        """By its name and its region."""
        found = not_listed(machine())
        self.assertIsInstance(found, TypeNotListed)
        self.assertEqual(str(found), "Standard_D8s_v5 is not listed in eastus")
