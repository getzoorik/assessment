"""Step 5, pods that nothing recreates: the figures worked out by hand, the pods that stay, and where they end."""

import unittest
from typing import List

from tests.unit.fleet import GIB, TYPE, api_pod, local_volume, machine, placed, pool, state
from tests.unit.test_packed import names, where
from tests.unit.test_part_search import cheaper, offer
from zoorik.kubernetes.collect import DEVICE_CLAIM, LOCAL_VOLUME, NO_CONTROLLER
from zoorik.kubernetes.model import ClusterState, Pod
from zoorik.kubernetes.steps import Pipeline, Step, month
from zoorik.kubernetes.steps.bare_pods import ASSUMPTION, ROW, TODO, BarePods
from zoorik.kubernetes.steps.packed import OneBigPool


def bare(name: str, node: str, cpu: int = 1000, stays: str = NO_CONTROLLER) -> Pod:
    """Place a pod with no controller on a machine, kept there for a reason."""
    return placed(api_pod(name, cpu, GIB, controller=None), node, stays=stays)


def one_each(*pods: Pod) -> ClusterState:
    """Make a machine of 4 cores at $0.20 an hour, $146 a month, for each machine that pods name."""
    return state([pool()], [machine(name) for name in sorted({each.node for each in pods})], pods)


def on_today(today: ClusterState) -> BarePods:
    """Give the step with the cluster's own machines alone to pack onto."""
    return BarePods([OneBigPool(today.machines)])


class BarePodsTest(unittest.TestCase):
    """What moving the pods nothing recreates saves, and what they do afterwards."""

    def test_two_bare_pods_on_two_machines_end_on_one(self) -> None:
        """Two machines at $146, a bare pod of 1 core on each, go to one: $292 to $146."""
        today = one_each(bare("a", "m1"), bare("b", "m2"))
        self.assertEqual(month(OneBigPool(today.machines).apply(today)), 292)
        _, (result,) = Pipeline([on_today(today)]).run(today)
        self.assertEqual((result.before, result.after), (292, 146))
        self.assertEqual((result.name, result.row, result.assumption), ("Pods that nothing recreates", ROW, ASSUMPTION))
        self.assertEqual(ROW, "pods that nothing recreates")
        self.assertEqual(ASSUMPTION, "the pods that nothing recreates are created again on other machines")
        self.assertEqual(result.todo, TODO)
        self.assertEqual(TODO, "Indirect: create these pods again once; their machines then go.")

    def test_they_stay_where_they_are_created(self) -> None:
        """Both are created on m1, and keep it from then on: each has its reason to stay again, in its new place."""
        today = one_each(bare("a", "m1"), bare("b", "m2"))
        after = on_today(today).apply(today)
        self.assertEqual(where(after), {"a": "m1", "b": "m1"})
        self.assertEqual([each.stays for each in after.pods], [NO_CONTROLLER] * 2)

    def test_a_pod_that_something_else_keeps_stays(self) -> None:
        """A bare pod with a local volume keeps m2, one with a device claim m3; m1's bare pod joins one: 438 to 292."""
        volume = local_volume("pv-local", "m2")
        local = placed(api_pod("local", 1000, controller=None), "m2", volumes=(volume,), stays=LOCAL_VOLUME)
        device = bare("device", "m3", stays=DEVICE_CLAIM)
        today = one_each(bare("a", "m1"), local, device)
        after = on_today(today).apply(today)
        self.assertEqual((names(after), month(today), month(after)), (["m2", "m3"], 438, 292))
        self.assertEqual(
            {each.source.name: each.stays for each in after.pods},
            {"a": NO_CONTROLLER, "local": LOCAL_VOLUME, "device": DEVICE_CLAIM},
        )

    def test_a_cluster_without_bare_pods_stays_as_it_is(self) -> None:
        """No pod is bare, so the step doesn't pack again what the steps before it left, though one machine would do."""
        pods = [placed(api_pod("web-1", 1000), "m1"), placed(api_pod("web-2", 1000), "m2")]
        today = one_each(*pods)
        self.assertIs(on_today(today).apply(today), today)

    def test_the_machines_they_kept_are_packed_searched_and_packed_again(self) -> None:
        """Bare pods of 3 cores keep m1 and m2 of $146 each; db, 1 core with a local volume, keeps m3: $438.

        No machine of today's holds two of them, so packing alone saves nothing. The search moves both bare pods to one
        machine of T8, 7.8 cores at $0.25 an hour, 182.5 a month: 182.5 + 146 = 328.5, $329. Packing again saves
        nothing more.
        """
        local = placed(
            api_pod("db", 1100, controller=None),
            "m3",
            volumes=(local_volume("pv-local", "m3"),),
            stays=LOCAL_VOLUME,
        )
        today = one_each(bare("a", "m1", 3000), bare("b", "m2", 3000), local)
        big_pool, types = OneBigPool(today.machines), cheaper(today, [offer("T8", 0.25, 7.8, 32)])
        self.assertEqual(month(Pipeline([big_pool, types, big_pool]).run(today)[0]), 438)
        steps: List[Step] = [BarePods([big_pool, types, big_pool])]
        after, (result,) = Pipeline(steps).run(today)
        self.assertEqual((result.before, result.after), (438, 329))
        self.assertEqual(sorted(str(each.machine_type) for each in after.machines), [TYPE, "T8"])
