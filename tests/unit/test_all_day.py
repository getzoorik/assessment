"""The machines that run all day: how many of each type and system, and which have no regular price to lower."""

import unittest
from typing import Any, List, Sequence, Tuple

from tests.unit.fleet import TYPE, api_pod, machine, placed, pool, state
from zoorik.cloud.keys import AZURE
from zoorik.kubernetes.all_day import all_day, may_be_on_host
from zoorik.kubernetes.facts import Off
from zoorik.kubernetes.model import JOBS_POOL, ClusterId, ClusterState, Hold, Machine, Phase, Rate
from zoorik.kubernetes.placement import OS_LABEL
from zoorik.kubernetes.steps.nights import Nights, Plan
from zoorik.kubernetes.steps.quiet_times import FewerCopies
from zoorik.kubernetes.steps.spot import Spot
from zoorik.pricing.machines import AllDay, Capacity, System

CLUSTER = ClusterId(AZURE, "sub-one", "westeurope", "cluster-one")
ARM = "Standard_D4ps_v5"
GPU = "Standard_NC4as_T4_v3"


def found(machines: Sequence[Machine], *phases: Tuple[int, Sequence[Machine]]) -> List[Tuple[str, System, int]]:
    """Give the machines that run all day of a cluster with machines, and with others in some hours of the week."""
    other = tuple(Phase(hours, tuple(there), ()) for hours, there in phases)
    return counts(ClusterState((pool(),), tuple(machines), (), other))


def counts(today: ClusterState) -> List[Tuple[str, System, int]]:
    """Give the machines that run all day by type and system, with how many of each."""
    return [(each.kind, each.system, each.count) for each in all_day(CLUSTER, today)]


def windows(name: str, **changes: Any) -> Machine:
    """Make a machine on Windows."""
    return machine(name, labels={OS_LABEL: "windows"}, **changes)


class AllDayTest(unittest.TestCase):
    """The machines that run every hour of the week at their regular price."""

    def test_the_machines_that_are_there_in_every_hour_count(self) -> None:
        """A System machine, one on Windows and two with a GPU are. Of three on ARM one is on spot all week.

        The other two run in 60 of the hours and one of them in 24 more, so at 84 hours there is none.
        """
        regular = [machine(name, machine_type=ARM, hourly=0.15) for name in ("a1", "a2")]
        spot = machine("a3", machine_type=ARM, capacity=Capacity.SPOT, hourly=0.03)
        gpus = [machine(name, pool="node pool gpu", machine_type=GPU, open=False) for name in ("g1", "g2")]
        always = [machine("m1", system=True), windows("w1", open=False), *gpus, spot]
        self.assertEqual(
            found([*always, *regular], (24, [*always, regular[0]]), (84, always)),
            [(TYPE, System.LINUX, 1), (TYPE, System.WINDOWS, 1), (GPU, System.LINUX, 2)],
        )

    def test_as_many_count_as_run_in_the_hours_with_the_fewest(self) -> None:
        """Whichever they are: 4 at first, 2 at night and 3 at another time are 2."""
        nodes = [machine(f"m{number}") for number in range(4)]
        self.assertEqual(found(nodes, (24, nodes[2:]), (84, nodes[:3])), [(TYPE, System.LINUX, 2)])

    def test_they_are_the_clusters_own(self) -> None:
        """In its cloud and its region, which a commitment is bought for."""
        today = state([pool()], [machine("m1")], [])
        self.assertEqual(all_day(CLUSTER, today), (AllDay(AZURE, "westeurope", TYPE, 1, System.LINUX),))

    def test_a_machine_with_no_regular_price_of_its_own_doesnt_count(self) -> None:
        """On spot, with no price, stopped, for a job's hours, or on a host, which is what is paid for."""
        for changes in (
            {"capacity": Capacity.SPOT},
            {"capacity": None},
            {"rate": None},
            {"hourly": 0.0},
            {"pool": JOBS_POOL},
            {"hold": Hold.HOST},
            {"hold": Hold.TENANCY},
            {"hold": Hold.UNKNOWN},
        ):
            with self.subTest(changes):
                given: Any = changes
                self.assertEqual(found([machine("m1", **given)]), [])

    def test_a_machine_on_reserved_capacity_counts(self) -> None:
        """The reservation is charged for at the machine's price, which a commitment lowers."""
        self.assertEqual(found([machine("m1", hold=Hold.RESERVATION)]), [(TYPE, System.LINUX, 1)])

    def test_a_cluster_that_is_off_at_nights_has_none(self) -> None:
        """But for what is charged for all the same."""
        nodes = [machine("m1"), machine("m2", hold=Hold.RESERVATION)]
        for off in (Off.STOPPED, Off.EMPTIED):
            for machines, expected in ((nodes[:1], []), (nodes, [(TYPE, System.LINUX, 1)])):
                with self.subTest(off, machines=machines):
                    nights = Nights("cluster-one", off, Plan(True, frozenset(), ()))
                    self.assertEqual(counts(nights.apply(state([pool()], machines, []))), expected)

    def test_quiet_times_and_spot_leave_fewer(self) -> None:
        """Four machines, of which two run at quiet times and 20%, one, is on spot: one is left all day."""
        nodes = [machine(f"m{number}", rate=Rate(0.2, spot=0.05)) for number in range(4)]
        pods = [placed(api_pod(f"web-{each.name}", 3000, controller=("Rollout", "web")), each.name) for each in nodes]
        quiet = FewerCopies({}).apply(state([pool()], nodes, pods))
        self.assertEqual(counts(quiet), [(TYPE, System.LINUX, 2)])
        self.assertEqual(counts(Spot().apply(quiet)), [(TYPE, System.LINUX, 1)])


class MayBeOnHostTest(unittest.TestCase):
    """How many machines may be on a dedicated host."""

    def test_they_are_named(self) -> None:
        """Those at their regular price that the run can't tell that of, and no other."""
        unsure = [machine(f"m{number}", hold=Hold.UNKNOWN) for number in range(2)]
        others = [machine("m3"), machine("m4", hold=Hold.HOST), machine("m5", hold=Hold.UNKNOWN, hourly=None)]
        for machines, expected in (
            (unsure, ("2 machines not in the 1-year commitment: may be on a dedicated host",)),
            (unsure[1:], ("1 machine not in the 1-year commitment: may be on a dedicated host",)),
            (others, ()),
        ):
            with self.subTest(expected):
                self.assertEqual(may_be_on_host(state([pool()], machines, [])), expected)
