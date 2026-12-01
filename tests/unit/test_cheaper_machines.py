"""The VMs that a cheaper type does the work of, and those that an ARM type does."""

import unittest
from dataclasses import replace
from typing import AbstractSet, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from tests.replay.fake_cloud import CapturingConsole
from tests.unit.account import EASTUS, azure_prices
from tests.unit.vms import D8S, WINDOW, Prices, Types, VmUses, cloud, machine, use, vm_type
from zoorik.account.azure_disk_types import AzureDiskTypes
from zoorik.account.cheaper_disks import CloudDisks
from zoorik.account.cheaper_machines import CheaperMachines
from zoorik.account.disk_loads import DiskLoads
from zoorik.account.machines import ARM
from zoorik.account.model import Machine, Power, Stays
from zoorik.account.running import Running, read_fleet
from zoorik.errors import AssessmentError, CommandFailed
from zoorik.metrics.model import Hourly, Load, MachineUse
from zoorik.pricing.machines import Capacity
from zoorik.savings import Saving

D4AS, D2S, B4S, D4PS = "Standard_D4as_v5", "Standard_D2s_v5", "Standard_B4s_v2", "Standard_D4ps_v5"
E4AS, D8AS, D8PS = "Standard_E4as_v5", "Standard_D8as_v5", "Standard_D8ps_v5"
# Types like East US's on 1 Dec 2026, as far as these tests need them, and their list prices.
EIGHT = {"iops": 12_800, "iops_burst": 12_800, "mbps": 290, "mbps_burst": 290}
FOUR = {"iops": 6_400, "iops_burst": 6_400, "mbps": 144, "mbps_burst": 144}
TYPES = (
    vm_type(D8S, 8, 32, gives=EIGHT),
    vm_type(D4AS, 4, 16, gives={**FOUR, "core": 500}),
    vm_type(D2S, 2, 8),
    vm_type(B4S, 4, 16, gives={"vcpus": 1.6, "core": 500}),
    vm_type(E4AS, 4, 32, gives={"core": 500}),
    vm_type(D8AS, 8, 32, gives={**EIGHT, "core": 500}),
    vm_type(D4PS, 4, 16, gives=FOUR, architecture=ARM, threads=1),
    vm_type(D8PS, 8, 32, gives=EIGHT, architecture=ARM, threads=1),
)
HOURLY = {
    D8S: 0.384,
    D4AS: 0.172,
    D2S: 0.096,
    B4S: 0.166,
    E4AS: 0.226,
    D8AS: 0.344,
    D4PS: 0.154,
    D8PS: 0.308,
    f"Windows {D8S}": 0.752,
    f"Windows {D4AS}": 0.356,
    f"Windows {D8AS}": 0.712,
}
# 28% of 8 vCPUs, 22.5 of 32 GiB left, and 400 Mbit/s sent.
BUSY = use(28.0, 22.5, sent=50e6)
DISK: Hourly = {"10:00": Load(1900, 60e6, 0, 0)}

Uses = Mapping[str, Union[MachineUse, AssessmentError]]


class Case:
    """A made-up account's VMs, and what is counted of them."""

    def __init__(
        self,
        *machines: Machine,
        uses: Optional[Uses] = None,
        disks: Optional[Mapping[str, Union[Hourly, AssessmentError]]] = None,
        types: Optional[Types] = None,
        prices: Optional[Mapping[str, float]] = None,
        pooled: AbstractSet[str] = frozenset(),
    ) -> None:
        """Count VMs that are busy and whose OS disk is too, unless a test says otherwise."""
        found: Dict[str, Union[MachineUse, AssessmentError]] = {each.name: BUSY for each in machines}
        hours: Dict[str, Union[Hourly, AssessmentError]] = {f"{each.name}-os": DISK for each in machines}
        metrics = VmUses({**found, **(uses or {})}, {**hours, **(disks or {})})
        clouds = cloud(types or Types(*TYPES), Prices(HOURLY if prices is None else prices), metrics)
        console = CapturingConsole().part("Account")
        fleet = read_fleet(machines, clouds, WINDOW, console)
        disk_prices = azure_prices()
        account = {EASTUS.cloud: CloudDisks(disk_prices, AzureDiskTypes(disk_prices, metrics), metrics)}
        loads = DiskLoads(account, (), WINDOW)
        counted = CheaperMachines(clouds, loads, pooled, console).savings(machines, fleet)
        self.metrics = metrics
        self.same: Saving = counted[0]
        self.arm: Saving = counted[1]
        self.after: Sequence[Running] = counted[2]

    @property
    def rows(self) -> Tuple[List[Tuple[str, str, float]], List[Tuple[str, str, float]]]:
        """Give the items of both rows: each VM, what changes and what that saves."""
        same, arm = ([(item.name, item.change, item.dollars) for item in row.items] for row in (self.same, self.arm))
        return same, arm


class OneVmTest(unittest.TestCase):
    """VMs in no group."""

    def test_the_cheapest_type_that_holds_what_it_needs(self) -> None:
        """It needs 2.912 vCPUs, 12.35 GiB, 520 Mbit/s, 2,470 IOPS and 78 MB/s.

        D2s has 2 vCPUs, and B4s runs 1.6 of its 4 all day. D4as is $0.172: (0.384 - 0.172) x 730 = $154.76. D4ps is
        $0.154: (0.384 - 0.154) x 730 = 167.90, $13.14 more.
        """
        same, arm = Case(machine()).rows
        self.assertEqual(same, [("vm-one", f"{D8S} to {D4AS}", 154.76)])
        self.assertEqual(arm, [("vm-one", f"{D8S} to {D4PS}", 13.14)])

    def test_a_vm_that_ran_half_of_the_hours(self) -> None:
        """Half of 154.76, and half of 167.90 - 154.76: 83.95 - 77.38 = $6.57."""
        same, arm = Case(machine(), uses={"vm-one": replace(BUSY, hours=168.0)}).rows
        self.assertEqual([dollars for _, _, dollars in (*same, *arm)], [77.38, 6.57])

    def test_a_vm_whose_memory_is_not_known_keeps_it(self) -> None:
        """32 GiB at least: E4as, (0.384 - 0.226) x 730 = $115.34, and D8ps with ARM costs more than that."""
        case = Case(machine(), uses={"vm-one": replace(BUSY, memory_left=None)})
        self.assertEqual(case.rows, ([("vm-one", f"{D8S} to {E4AS}", 115.34)], []))
        self.assertEqual(case.same.unread, ("1 VM kept at today's memory: no memory metrics",))

    def test_why_the_memory_is_not_known_is_said(self) -> None:
        """Where the metrics say why."""
        noted = replace(BUSY, memory_left=None, memory_note="memory use not readable: access denied")
        case = Case(machine(), uses={"vm-one": noted})
        text = "1 VM kept at today's memory: memory use not readable: access denied"
        self.assertEqual(case.same.unread, (text,))

    def test_a_vm_made_or_resized_in_the_window_keeps_everything(self) -> None:
        """It may go to a type as large: D8as, (0.384 - 0.344) x 730 = $29.20; D8ps, 0.308: 55.48 - 29.20 = $26.28."""
        case = Case(machine(new=True))
        self.assertEqual(case.rows, ([("vm-one", f"{D8S} to {D8AS}", 29.2)], [("vm-one", f"{D8S} to {D8PS}", 26.28)]))
        text = "1 VM kept at all of today's figures: made or resized in the last 14 days"
        self.assertEqual(case.same.unread, (text,))
        self.assertEqual(case.metrics.disks_asked, [])

    def test_a_vm_that_a_scheduler_fills_keeps_its_size(self) -> None:
        """Nothing is said of it: its size is what is asked for. Its disks aren't read, and D8as is as large."""
        case = Case(machine(fixed=False), uses={"vm-one": replace(BUSY, memory_left=None)})
        self.assertEqual(case.rows[0], [("vm-one", f"{D8S} to {D8AS}", 29.2)])
        self.assertEqual((case.same.unread, case.metrics.disks_asked), ((), []))

    def test_a_vm_whose_disks_are_in_a_pool_keeps_their_speed(self) -> None:
        """12,800 IOPS, which D8as does and E4as doesn't: $29.20, however its id is written."""
        case = Case(machine(id="/VMS/vm-one"), pooled={"/vms/VM-one"})
        self.assertEqual(case.rows[0], [("vm-one", f"{D8S} to {D8AS}", 29.2)])
        self.assertEqual((case.same.unread, case.metrics.disks_asked), ((), []))

    def test_a_vm_whose_disks_cannot_be_read_keeps_their_speed(self) -> None:
        """And the row says why. D8as, $29.20."""
        case = Case(machine(), disks={"vm-one-os": CommandFailed("Azure Monitor gave no metrics")})
        self.assertEqual(case.rows[0], [("vm-one", f"{D8S} to {D8AS}", 29.2)])
        self.assertEqual(case.same.unread, ("1 VM kept at today's disk speed: Azure Monitor gave no metrics",))

    def test_what_keeps_a_vm_at_its_size(self) -> None:
        """Any of it."""
        for stay in Stays:
            capacity = Capacity.SPOT if stay is Stays.SPOT else Capacity.REGULAR
            case = Case(machine(stays=frozenset((stay,)), capacity=capacity), prices={**HOURLY, f"spot {D8S}": 0.1})
            with self.subTest(stay):
                self.assertEqual(case.rows, ([], []))

    def test_a_windows_vm(self) -> None:
        """Its prices hold Windows, and it stays on x86: (0.752 - 0.356) x 730 = $289.08."""
        case = Case(machine(windows=True, linux=False))
        self.assertEqual(case.rows, ([("vm-one", f"{D8S} to {D4AS}", 289.08)], []))

    def test_a_windows_vm_on_the_customers_licence(self) -> None:
        """It is priced as Linux is, and stays on x86 all the same."""
        case = Case(machine(windows=False, linux=False))
        self.assertEqual(case.rows, ([("vm-one", f"{D8S} to {D4AS}", 154.76)], []))

    def test_a_vm_with_no_cheaper_type(self) -> None:
        """Nothing of either row; a type of the same price is none."""
        types = Types(vm_type(D8S, 8, 32), vm_type("same", 8, 32))
        self.assertEqual(Case(machine(), types=types, prices={D8S: 0.384, "same": 0.384}).rows, ([], []))

    def test_of_two_types_of_one_price_the_first_by_name(self) -> None:
        """Whichever order the cloud lists them in."""
        types = Types(vm_type("two", 8, 32), vm_type("one", 8, 32), vm_type(D8S, 8, 32))
        case = Case(machine(), types=types, prices={D8S: 0.384, "one": 0.1, "two": 0.1})
        self.assertEqual(case.rows[0], [("vm-one", f"{D8S} to one", 207.32)])

    def test_a_type_without_a_price_is_not_sold(self) -> None:
        """The next one is taken."""
        prices = {kind: price for kind, price in HOURLY.items() if kind != D4AS}
        self.assertEqual(Case(machine(), prices=prices).rows[0], [("vm-one", f"{D8S} to {E4AS}", 115.34)])

    def test_an_arm_type_that_costs_more_than_the_x86_one(self) -> None:
        """Nothing more is saved."""
        self.assertEqual(Case(machine(), prices={**HOURLY, D4PS: 0.173}).rows[1], [])

    def test_where_only_arm_is_cheaper_all_of_it_is_in_that_row(self) -> None:
        """(0.384 - 0.154) x 730 = $167.90."""
        types = Types(TYPES[0], vm_type(D4PS, 4, 16, architecture=ARM, threads=1))
        self.assertEqual(Case(machine(), types=types).rows, ([], [("vm-one", f"{D8S} to {D4PS}", 167.9)]))

    def test_an_arm_vm_goes_to_an_arm_type(self) -> None:
        """In the first row: it needs no rebuild. 2.912 vCPUs: (0.308 - 0.154) x 730 = $112.42."""
        case = Case(machine(kind=D8PS))
        self.assertEqual(case.rows, ([("vm-one", f"{D8PS} to {D4PS}", 112.42)], []))


class UnreadTest(unittest.TestCase):
    """What can't be read."""

    def test_a_type_that_is_not_listed(self) -> None:
        """Each VM of it, by the reason."""
        types = Types(*TYPES[1:])
        case = Case(machine("one"), machine("two"), types=types)
        self.assertEqual(case.rows, ([], []))
        self.assertEqual(case.same.unread, ("2 VMs not counted: Standard_D8s_v5 is not listed in eastus",))

    def test_types_that_cannot_be_read(self) -> None:
        """What is offered, when what a VM has is known."""
        case = Case(machine("one"), types=Types(*TYPES, failing=CommandFailed("access denied")))
        self.assertEqual(case.same.unread, ("1 VM not counted: access denied",))

    def test_what_could_not_be_read_of_the_vms_comes_first(self) -> None:
        """Then what isn't known of those that are counted."""
        uses: Uses = {"two": CommandFailed("no metrics"), "one": replace(BUSY, memory_left=None)}
        case = Case(machine("one"), machine("two"), uses=uses)
        texts = ("1 VM not counted: no metrics", "1 VM kept at today's memory: no memory metrics")
        self.assertEqual((case.same.unread, case.arm.unread), (texts, ()))


class GroupsTest(unittest.TestCase):
    """VMs of one scale set or Auto Scaling group, which take a type together."""

    def test_the_type_holds_what_each_of_them_needs(self) -> None:
        """One needs 2.912 vCPUs and the other 16 x 1.3 = 20.8 GiB: E4as, $115.34 each."""
        uses = {"two": use(1.0, 16.0)}
        case = Case(machine("one", group="web"), machine("two", group="web"), uses=uses)
        change = f"{D8S} to {E4AS}"
        self.assertEqual(case.rows[0], [("one", change, 115.34), ("two", change, 115.34)])

    def test_each_saves_for_the_hours_it_ran(self) -> None:
        """One ran all of them, $154.76, and the other half, $77.38."""
        uses = {"two": replace(BUSY, hours=168.0)}
        case = Case(machine("one", group="web"), machine("two", group="web"), uses=uses)
        self.assertEqual([dollars for _, _, dollars in case.rows[0]], [154.76, 77.38])

    def test_groups_are_apart(self) -> None:
        """What one needs the other doesn't: $154.76, and D8as for the other, $29.20."""
        uses = {"two": use(100.0, 0.0)}
        case = Case(machine("one", group="web"), machine("two", group="api"), uses=uses)
        self.assertEqual(case.rows[0], [("one", f"{D8S} to {D4AS}", 154.76), ("two", f"{D8S} to {D8AS}", 29.2)])

    def test_what_a_vm_that_is_off_did_counts(self) -> None:
        """It needed 20.8 GiB while it ran, and saves nothing now."""
        off = machine("two", group="web", power=Power.OFF)
        case = Case(machine("one", group="web"), off, uses={"two": use(1.0, 16.0)})
        self.assertEqual(case.rows[0], [("one", f"{D8S} to {E4AS}", 115.34)])

    def test_a_vm_that_did_not_run_says_nothing(self) -> None:
        """It has no metrics."""
        off = machine("two", group="web", power=Power.OFF)
        case = Case(machine("one", group="web"), off, uses={"two": use(None, None)})
        self.assertEqual(case.rows[0], [("one", f"{D8S} to {D4AS}", 154.76)])

    def test_a_vm_whose_metrics_cannot_be_read_keeps_the_groups_type(self) -> None:
        """It may need all of it, so only a type as large does: D8as, (0.384 - 0.344) x 730 = $29.20."""
        off = machine("two", group="web", power=Power.OFF, disks=())
        case = Case(machine("one", group="web"), off, uses={"two": CommandFailed("no metrics")})
        self.assertEqual(case.rows[0], [("one", f"{D8S} to {D8AS}", 29.2)])

    def test_a_group_with_a_vm_that_stays_stays(self) -> None:
        """So does one whose VMs are of two types, run two systems, or pay for two."""
        for changes in ({"stays": frozenset((Stays.MIXED,))}, {"kind": D8AS}, {"linux": False}, {"windows": True}):
            case = Case(machine("one", group="web"), machine("two", group="web", **changes))
            with self.subTest(changes):
                self.assertEqual(case.rows, ([], []))

    def test_so_does_one_with_a_vm_off_that_stays(self) -> None:
        """It is of the same group."""
        off = machine("two", group="web", power=Power.OFF, stays=frozenset((Stays.MIXED,)))
        self.assertEqual(Case(machine("one", group="web"), off).rows, ([], []))

    def test_one_type_is_one_however_its_name_is_written(self) -> None:
        """Azure gives a size's name in the case it was asked for in."""
        two = machine("two", group="web", kind=D8S.lower())
        types, prices = Types(*TYPES, vm_type(D8S.lower(), 8, 32)), {**HOURLY, D8S.lower(): 0.384}
        self.assertEqual(len(Case(machine("one", group="web"), two, types=types, prices=prices).rows[0]), 2)

    def test_where_the_types_are_not_known_every_vm_of_the_group_is_named(self) -> None:
        """Two run."""
        case = Case(machine("one", group="web"), machine("two", group="web"), types=Types(*TYPES[1:]))
        self.assertEqual(case.same.unread, ("2 VMs not counted: Standard_D8s_v5 is not listed in eastus",))


class AfterTest(unittest.TestCase):
    """The VMs as the rows leave them."""

    def test_at_the_cheaper_of_both_types(self) -> None:
        """An ARM type where there is one, else the other, else today's; in the order they came in."""
        stays = machine("two", stays=frozenset((Stays.PLACEMENT,)))
        windows = machine("three", windows=True, linux=False)
        case = Case(machine("one"), stays, windows)
        found = [(running.machine.name, running.kind, running.hourly) for running in case.after]
        self.assertEqual(found, [("one", D4PS, 0.154), ("two", D8S, 0.384), ("three", D4AS, 0.356)])

    def test_a_dearer_type_is_never_taken(self) -> None:
        """Neither where the type a VM has isn't offered to it, nor on ARM after a cheaper x86 one."""
        today = replace(TYPES[0], zones=frozenset())
        case = Case(machine(), types=Types(today, vm_type("dearer", 8, 32)), prices={D8S: 0.384, "dearer": 0.4})
        self.assertEqual([(running.kind, running.hourly) for running in case.after], [(D8S, 0.384)])
        case = Case(machine(), prices={**HOURLY, D4PS: 0.173})
        self.assertEqual([(running.kind, running.hourly) for running in case.after], [(D4AS, 0.172)])


class TextsTest(unittest.TestCase):
    """The rows' own texts."""

    def test_the_two_rows(self) -> None:
        """As the report prints them."""
        case = Case(machine())
        self.assertEqual((case.same.row, case.arm.row), ("Cheaper VM types", "ARM VM types"))
        self.assertEqual(
            case.same.assumption,
            "the next 14 days are like the last 14; 30% is kept on top of the busiest minute (AWS without detailed "
            "monitoring: the busiest 5 minutes)",
        )
        self.assertEqual(case.arm.assumption, "everything on the VM has an arm64 build")
        self.assertEqual(
            case.same.todo,
            "Resize each VM (one restart; a scale set or group: change its size, then replace its machines).",
        )
        text = "Rebuild each VM from an arm64 image on this type, also where the row above has another one for it."
        self.assertEqual(case.arm.todo, text)
