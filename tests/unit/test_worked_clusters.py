"""Two clusters with several of the customer's own steps: each row worked out by hand on what the one before left."""

import unittest
from dataclasses import replace
from datetime import timedelta
from typing import Any, List, Mapping, Sequence, Tuple

from tests.unit import test_gpu_machines as gpus
from tests.unit import test_windows as windows
from tests.unit.fleet import GIB, api_pod, machine, placed, pool, state
from tests.unit.test_cheaper_types import CLUSTER, REGULAR
from tests.unit.test_part_search import offer
from zoorik.kubernetes.autoscalers import Autoscaled
from zoorik.kubernetes.manual import ManualStep, fleet_rows
from zoorik.kubernetes.model import ClusterState, Machine, Pod, Rate, Workload
from zoorik.kubernetes.placement import ARCH_LABEL
from zoorik.kubernetes.steps import Pipeline, Step, month
from zoorik.kubernetes.steps.arm_machines import ARM, ArmMachines
from zoorik.kubernetes.steps.broken_apps import BrokenApps
from zoorik.kubernetes.steps.cheaper_types import CheaperTypes
from zoorik.kubernetes.steps.managed_autoscalers import ManagedAutoscalers
from zoorik.kubernetes.steps.packed import OneBigPool
from zoorik.kubernetes.steps.quiet_times import Autoscalers, FewerCopies
from zoorik.kubernetes.steps.scheduled_jobs import ScheduledJobs
from zoorik.kubernetes.steps.spot import Spot

# An amd64 machine of 4 cores costs $146 a month and $36.50 on spot, an arm64 one $109.50 and $21.90.
AMD64_RATE = Rate(0.2, spot=0.05)
ARM64_OFFER = replace(offer("Standard_D4ps_v5", 0.15, 4), rate=Rate(0.15, spot=0.03))


def machines(number: int) -> List[Machine]:
    """Make amd64 machines m1, m2 and so on."""
    return [machine(f"m{index}", rate=AMD64_RATE) for index in range(1, number + 1)]


def copies(app: str, cores: int, *on: int, kind: str = "StatefulSet", **changes: Any) -> List[Pod]:
    """Place an app's copies, of some cores and 1 GiB each, on machines by their numbers."""
    owner = Workload(kind, "shop", app)
    sources = (api_pod(f"{app}-{index}", cores * 1000, GIB, **changes) for index, _ in enumerate(on))
    return [placed(source, f"m{number}", workload=owner) for source, number in zip(sources, on)]


class Cluster:
    """A cluster with the steps that run on it, whose apps hold the minimums of autoscalers."""

    def __init__(self, today: ClusterState, held: Mapping[Workload, Autoscaled]) -> None:
        """Make the packing, the search among arm64 types and the tail of a cluster."""
        self.today = today
        self.held = held
        self.tail: Sequence[Step] = [FewerCopies(held), Autoscalers(held), Spot()]
        packing = OneBigPool(today.machines)
        self.search = Pipeline([packing], self.tail)
        searched = CheaperTypes(today, {REGULAR: [ARM64_OFFER]}, ARM)
        self.arm = ArmMachines(Pipeline([searched, packing], self.tail), ())

    def figures(self, *steps: ManualStep) -> Tuple[int, List[int]]:
        """Give what the cluster costs once settled, and what each of the customer's steps and the ARM one saves."""
        rows, _ = fleet_rows(CLUSTER, self.today, self.search, [*steps, self.arm], self.tail)
        return month(self.search.settled(self.today)), [row.month for row in rows]


class WorkedClustersTest(unittest.TestCase):
    """An AKS cluster with a System machine, Windows and GPU machines, and an EKS cluster with a scheduled job."""

    def test_an_aks_cluster(self) -> None:
        """Its 20 cores on five machines, three Windows machines of 4 cores, and two GPU ones: ten, two on spot.

        Today 3 x 146 + 73, 876 and 2,197: $3,584. Without crash, 16 cores: nine machines, two on spot still: 146 less.
        Git's six copies are two for 84 hours: 12 cores, so a machine at 146 runs half the week: 73 less. The Windows
        pods' 4 cores: one machine in place of three, 584 less. The GPU machines' pods fit an NC4as, 480.34 each: 961,
        so 1,236 less. m1 is a System one and stays; of three arm64 machines two are on spot, 43.80, and one runs half
        the week, 54.75, so 146 + 44 + 55 = 245 in place of 146 + 73 + 73 = 292: 47 less.
        """
        crash, git = Workload("Deployment", "shop", "crash"), Workload("Deployment", "shop", "git")
        open_machines = [replace(each, system=each.name == "m1") for each in machines(5)]
        win = [windows.win(name) for name in ("w1", "w2", "w3")]
        gpu = [gpus.gpu("g1"), gpus.gpu("g2")]
        pods = [
            *copies("core", 1, 1, 1, 1, 1, 2, 2),
            *copies("dev", 2, 2, 3),
            *copies("crash", 2, 3, 4, kind="Deployment"),
            *copies("git", 1, 4, 4, 5, 5, 5, 5, kind="Deployment"),
            *(windows.app(f"win-{on.name}", cpu, on) for cpu, on in zip((1000, 1000, 2000), win)),
            *(gpus.app(f"gpu-{on.name}", on.name) for on in gpu),
        ]
        today = state([pool(), pool("win"), gpus.GPU], [*open_machines, *win, *gpu], pods)
        cluster = Cluster(today, {git: Autoscaled(6, True)})
        steps: List[ManualStep] = [
            BrokenApps({crash: "2 pods in CrashLoopBackOff"}, cluster.search),
            ManagedAutoscalers(cluster.held),
            windows.step(today),
            gpus.step(today),
        ]
        self.assertEqual(cluster.figures(*steps), (3584, [146, 73, 584, 1236, 47]))

    def test_an_eks_cluster(self) -> None:
        """Its 20 cores on five machines, one on spot: 584 + 37 = $621; web's two fewer copies at night free none.

        The job's 4 cores run 14 hours a week, on a copy of its machine at 146 / 12 = 12.17, and the others' on four,
        one on spot: 438 + 37 + 12 = 487, 134 less. x86 stays on an amd64 machine, the one that spot saves more on, 37;
        the rest goes to three arm64 ones, 328.50: 37 + 329 + 12 = 378, 109 less.
        """
        night = Workload("CronJob", "shop", "night")
        pods = [
            *copies("web", 1, 1, 1, 2, 2, kind="Deployment"),
            *copies("api", 2, 1, 2),
            *copies("x86", 2, 3, 3, node_selector={ARCH_LABEL: "amd64"}),
            *copies("misc", 2, 4, 4),
            *copies("night", 4, 5, kind="CronJob"),
        ]
        cluster = Cluster(state([pool()], machines(5), pods), {})
        jobs = ScheduledJobs({night: timedelta(hours=14)}, (), cluster.search)
        self.assertEqual(cluster.figures(jobs), (621, [134, 109]))
