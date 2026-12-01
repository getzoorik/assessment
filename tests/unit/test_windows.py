"""The customer's own step on Windows machines: which it packs, and what that saves."""

import unittest
from dataclasses import replace
from typing import Any, List, Mapping, Optional

from tests.unit.fleet import GIB, api_pod, machine, placed, pool, state
from tests.unit.test_cheaper_types import kind
from tests.unit.test_packed import names, where
from tests.unit.test_quiet_times import WEB
from zoorik.cloud.keys import AZURE
from zoorik.kubernetes.catalogue import MachineType
from zoorik.kubernetes.manual import fleet_rows
from zoorik.kubernetes.model import JOBS_POOL, ClusterId, ClusterState, Hold, Machine, Pod, Rate, Workload
from zoorik.kubernetes.placement import BUILD_LABEL, OS_LABEL
from zoorik.kubernetes.shares import Freed
from zoorik.kubernetes.steps import Pipeline, month
from zoorik.kubernetes.steps.spot import Spot
from zoorik.kubernetes.steps.windows import WindowsMachines, unread_windows, windows_machines
from zoorik.savings import Item, Kind, Place, Saving

CLUSTER = ClusterId(AZURE, "sub-one", "westeurope", "cluster-one")
HERE = Place(AZURE, "sub-one", "westeurope", "cluster-one")
LINUX, WIN, BATCH = pool(), pool("win"), pool("batch")
APP = Workload("Deployment", "shop", "app")
OLD, NEW = "10.0.17763", "10.0.20348"


def win(name: str, in_pool: str = WIN.id, build: str = NEW, **changes: Any) -> Machine:
    """Make a Windows machine of 4 cores and 16 GiB at $0.40 an hour, $292 a month."""
    labels = {OS_LABEL: "windows", BUILD_LABEL: build}
    return replace(machine(name, pool=in_pool, labels=labels, hourly=0.4, open=False), **changes)


def app(name: str, cpu: int, on: Machine, **changes: Any) -> Pod:
    """Place a Windows pod, which asks for cpu and 1 GiB, on a machine."""
    build = on.labels.get(BUILD_LABEL)
    made = placed(api_pod(name, cpu, GIB), on.name, on.pool, APP, os="windows", build=build)
    return replace(made, **changes)


def step(today: ClusterState, types: Optional[Mapping[str, MachineType]] = None) -> WindowsMachines:
    """Make the step for a cluster's Windows machines."""
    return WindowsMachines(windows_machines(today, types or {}), unread_windows(today))


def packed(today: ClusterState) -> ClusterState:
    """Give what the step leaves."""
    return step(today).apply(today)


def item(name: str, change: str, dollars: int) -> Item:
    """Make what is saved on a pool."""
    return Item(Kind.POOL, name, HERE, change, dollars)


class StepTest(unittest.TestCase):
    """The step on a cluster of one Linux machine, $146, and Windows ones, $292 each."""

    MACHINES = (machine("m1"), win("w1"), win("w2"), win("w3"))

    def three(self, *machines: Machine) -> ClusterState:
        """Give a cluster whose three Windows machines hold pods of 1, 1 and 2 cores, and the Linux one 1 core."""
        found = machines or self.MACHINES
        pods = [placed(api_pod("linux", 1000, GIB), found[0].name, workload=WEB)]
        pods += [app(f"app-{n}", cpu, on) for n, (cpu, on) in enumerate(zip((1000, 1000, 2000), found[1:]), 1)]
        return state([LINUX, WIN, BATCH], list(found), pods)

    def row(self, today: ClusterState) -> Saving:
        """Give the step's row."""
        (row,), _ = fleet_rows(CLUSTER, today, Pipeline([]), [step(today)], [Spot()])
        return row

    def test_three_machines_go_to_one(self) -> None:
        """Their 4 cores are one machine's: 876 to 292, so the row has 584, and each machine is as it was."""
        today = self.three()
        left = packed(today)
        self.assertEqual((month(today), month(left)), (1022, 438))
        self.assertEqual([(each.name, each.open) for each in left.machines], [("m1", True), ("w1", False)])
        self.assertEqual(where(left), {"linux": "m1", "app-1": "w1", "app-2": "w1", "app-3": "w1"})
        self.assertEqual(
            self.row(today),
            Saving(
                "Spare Windows machines",
                "",
                "Scale the Windows pools down.",
                (item("win", "3 machines to 1", 584),),
            ),
        )

    def test_a_saving_is_split_by_the_room_of_the_machines_that_go(self) -> None:
        """W1 and w2 of win hold 1 core each, b1 of batch, 8 cores and 32 GiB at $0.90, $657, holds 2.

        The 4 cores end on w1: 292 + 657 = $949 less, and the machines that go have 4 and 8 cores, 16 and 32 GiB: a
        third, 316.33, and two thirds, 632.67.
        """
        big = win("b1", BATCH.id, allocatable={"cpu": 8000, "memory": 32 * GIB, "pods": 110}, rate=Rate(0.9))
        today = self.three(machine("m1"), win("w1"), win("w2"), big)
        self.assertEqual(
            self.row(today).items, (item("batch", "1 machine to 0", 633), item("win", "2 machines to 1", 316))
        )
        left = packed(today)
        self.assertEqual(
            {each.name: changed.freed for each, changed in step(today).changed(today, left).items()},
            {"win": Freed(4000, 16 * GIB), "batch": Freed(8000, 32 * GIB)},
        )

    def sized(self, name: str, in_pool: str, cores: int, hourly: float) -> Machine:
        """Make a Windows machine of some cores, with 4 GiB for each, at a price."""
        room = {"cpu": cores * 1000, "memory": cores * 4 * GIB, "pods": 110}
        return win(name, in_pool, rate=Rate(hourly), allocatable=room)

    def test_each_pool_is_packed_before_all_of_them_are(self) -> None:
        """Two machines of 4 cores at $0.32, 233.60, hold 0.5 and 3 cores, two of 8 at $0.64, 467.20, 3 and 3 cores.

        B1's pod stays. Each pool goes to one machine, with 3.5 and 6 cores: 467 + 934 to 234 + 467. Packed all at once,
        b1 takes w2's 3 cores beside its own, so b2's 3 stay there: 934.
        """
        small = [self.sized(f"w{n}", WIN.id, 4, 0.32) for n in (1, 2)]
        large = [self.sized(f"b{n}", BATCH.id, 8, 0.64) for n in (1, 2)]
        pods = [app("a", 500, small[0]), app("b", 3000, small[1]), app("d", 3000, large[1])]
        pods.append(app("c", 3000, large[0], stays="it has no controller"))
        today = state([WIN, BATCH], [*small, *large], pods)
        self.assertEqual((month(today), month(packed(today))), (1401, 701))

    def test_a_machine_that_its_pools_packing_removed_may_come_back(self) -> None:
        """B1 and b2 of 4 cores at $0.32, 233.60, hold 0.5 and 3 cores, and w1, of 16 cores at $1.60, 1168, holds 3.

        Batch's pods go to b1, so b2 goes: 1635.20 to 1401.60. Then b2 comes back for w1's pod, and w1 goes: 467.20.
        """
        small = [self.sized(f"b{n}", BATCH.id, 4, 0.32) for n in (1, 2)]
        large = self.sized("w1", WIN.id, 16, 1.6)
        pods = [app("a", 500, small[0]), app("b", 3000, small[1]), app("c", 3000, large)]
        today = state([WIN, BATCH], [*small, large], pods)
        left = packed(today)
        self.assertEqual((month(today), month(left)), (1635, 467))
        self.assertEqual([(each.name, each.open) for each in left.machines], [("b1", False), ("b2", False)])

    def test_a_pod_runs_on_its_own_build_of_windows_alone(self) -> None:
        """One machine of an older build and two of a newer, with 1 core each: the newer two are one, $292 less."""
        machines = [win("w1", build=OLD), win("w2"), win("w3")]
        today = state([WIN], machines, [app(f"on-{each.name}", 1000, each) for each in machines])
        left = packed(today)
        self.assertEqual((month(today), month(left), names(left)), (876, 584, ["w1", "w2"]))

    def test_linux_stays_out_of_it(self) -> None:
        """Two Linux machines with 1 core each stay two, and take no Windows pod; two Windows ones become one."""
        machines = [machine("m1"), machine("m2"), win("w1"), win("w2")]
        pods = [placed(api_pod(f"linux-{each.name}", 1000, GIB), each.name, workload=WEB) for each in machines[:2]]
        pods += [app(f"app-{each.name}", 1000, each) for each in machines[2:]]
        today = state([LINUX, WIN], machines, pods)
        left = packed(today)
        self.assertEqual(names(left), ["m1", "m2", "w1"])
        self.assertEqual([each.open for each in left.machines], [True, True, False])

    def test_a_pod_that_may_not_move_keeps_its_machine(self) -> None:
        """Nothing recreates w2's, so w2 stays, and takes those of w1 and w3: 1 + 1 + 2 cores."""
        today = self.three()
        pods = tuple(replace(pod, stays="it has no controller") if pod.node == "w2" else pod for pod in today.pods)
        self.assertEqual(names(packed(replace(today, pods=pods))), ["m1", "w2"])

    def test_a_machine_that_is_charged_for_all_the_same_stays(self) -> None:
        """W2 is on reserved capacity, so it takes the pods of the other two."""
        today = self.three(machine("m1"), win("w1"), win("w2", hold=Hold.RESERVATION), win("w3"))
        self.assertEqual(names(packed(today)), ["m1", "w2"])

    def test_a_pools_machines_that_are_not_packed_are_not_in_its_count(self) -> None:
        """Beside w1 to w3, which go to one, win has one machine with no price."""
        today = self.three()
        with_one = replace(today, machines=(*today.machines, win("w4", rate=None)))
        self.assertEqual(self.row(with_one).items, (item("win", "3 machines to 1", 584),))

    def test_machines_that_stay_as_they_are(self) -> None:
        """One with no price, with a GPU by its type or by what it has, or that a job has to itself, beside w1.

        Each has a pod of 1 core, as w1 has, and none moves: the state is the one given.
        """
        gpu = kind("Gpu", gpu=True)
        machines = {
            "no price": win("w2", rate=None),
            "a GPU's type": win("w2", machine_type="Gpu"),
            "GPUs": win("w2", allocatable={"cpu": 4000, "memory": 16 * GIB, "pods": 110, "nvidia.com/gpu": 1}),
        }
        for name, other in machines.items():
            with self.subTest(name):
                today = state([WIN], [win("w1"), other], [app("a", 1000, win("w1")), app("b", 1000, other)])
                found = step(today, {"gpu": gpu})
                self.assertIs(found.apply(today), today)
        copy = win("job/shop/night/w2", JOBS_POOL, rate=Rate(0.04))
        today = state([WIN], [win("w1")], [app("a", 1000, win("w1"))])
        found = step(today)
        job = app("night", 1000, copy, stays="its machine runs for its job alone")
        with_copy = replace(today, machines=(copy, *today.machines), pods=(*today.pods, job))
        self.assertIs(found.apply(with_copy), with_copy)

    def test_what_is_not_packed_for_its_licence_is_named(self) -> None:
        """Once, whatever other reasons there are."""
        unpriced = win("w3", rate=None, note="its licence isn't priced")
        both = replace(self.three(), machines=(win("w1"), win("w2", rate=None, note="other"), unpriced, unpriced))
        self.assertEqual(step(both).unread, ("Windows machines: their licence isn't priced",))
        self.assertEqual(step(self.three()).unread, ())
        other = win("w2", rate=None, note="its nodes don't name their machine type")
        self.assertEqual(step(self.three(machine("m1"), other)).unread, ())

    def test_linux_machines_are_not_among_them(self) -> None:
        """Nor those with no price or with a GPU."""
        machines = [machine("m1"), win("w1"), win("w2", rate=None), win("w3", machine_type="Gpu")]
        self.assertEqual(windows_machines(state([WIN], machines, []), {"gpu": kind("Gpu", gpu=True)}), {"w1"})


class WorkedClusterTest(unittest.TestCase):
    """The row on a whole cluster, after the rows before it."""

    def test_a_cluster_with_linux_windows_and_gpu_machines(self) -> None:
        """Four Linux machines at $0.20, $0.05 on spot, three Windows ones at $0.40 and two GPU ones at $1.505.

        Two of the nine run on spot: 2 x 146 + 73 + 876 + 2,197 = $3,438. With one Windows machine two of seven do, so
        2 x 146 + 73 + 292 + 2,197 = $2,854, and the row saves 584.
        """
        machines: List[Machine] = [
            *(machine(f"m{n}", rate=Rate(0.2, spot=0.05), system=n == 1) for n in range(1, 5)),
            *(win(f"w{n}") for n in range(1, 4)),
            *(machine(f"g{n}", pool="node pool gpu", hourly=1.505, open=False) for n in range(1, 3)),
        ]
        pods = [placed(api_pod(f"web-{n}", 3000, GIB), f"m{n}", workload=WEB) for n in range(1, 5)]
        pods += [app(f"app-{n}", cpu, machines[3 + n]) for n, cpu in enumerate((1000, 1000, 2000), 1)]
        today = state([LINUX, WIN, pool("gpu")], machines, pods)
        self.assertEqual(month(Spot().apply(today)), 3438)
        (row,), _ = fleet_rows(CLUSTER, today, Pipeline([]), [step(today)], [Spot()])
        self.assertEqual(row.items, (item("win", "3 machines to 1", 584),))
        self.assertEqual(month(Spot().apply(packed(today))), 2854)


if __name__ == "__main__":
    unittest.main()
