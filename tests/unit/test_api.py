"""The snapshot made from each kind's kept items: which kinds a cluster is read without, and what that leaves out."""

import unittest
from dataclasses import replace
from typing import Dict, List, Mapping, Sequence, Tuple, Union

from tests.replay.clusters import (
    READ_AT,
    SAMPLES,
    SMALL,
    claim,
    container,
    csi_node,
    kept,
    limit_range,
    node,
    owner,
    pod,
    top,
    volume,
    without,
)
from tests.replay.kubernetes import with_disks
from zoorik.cloud.keys import AZURE
from zoorik.kubectl.api import Snapshot, snapshot
from zoorik.kubectl.objects import (
    AUTOSCALERS,
    CLAIMS,
    CRON_JOBS,
    CSI_NODES,
    KINDS,
    LIMIT_RANGES,
    NAMESPACES,
    OPTIONAL_KINDS,
    VOLUMES,
    Json,
)
from zoorik.kubectl.usage import top_table, usage_of
from zoorik.kubernetes.collect import collect
from zoorik.kubernetes.model import ClusterId, ClusterRead, Rate, StepResult
from zoorik.kubernetes.steps import Pipeline
from zoorik.kubernetes.steps.packed import SpareMachines
from zoorik.kubernetes.steps.smaller_pods import SmallerPods

# What each kind's list gives: its items, or why it couldn't be listed.
Lists = Mapping[str, Union[Sequence[Json], str]]


def read(objects: Mapping[str, Sequence[Json]], samples: Sequence[str], changes: Lists) -> Snapshot:
    """Make the snapshot of objects and samples, with some of the optional kinds' lists changed."""
    items = {kind.name: kept(kind, objects[kind.name]) for kind in KINDS}
    optional: Dict[str, Union[Sequence[Json], str]] = {
        kind.name: kept(kind, objects[kind.name]) for kind in OPTIONAL_KINDS
    }
    optional.update(changes)
    return snapshot(items, optional, usage_of([top_table(sample) for sample in samples], None), READ_AT)


def steps(cluster: Snapshot) -> List[StepResult]:
    """Run steps 1 and 2 on an AKS cluster whose machines are $0.20 an hour, $146 a month."""
    state = collect(ClusterId(AZURE, "sub-one", "westeurope", "cluster-one"), ClusterRead(cluster, {})).state
    machines = tuple(replace(machine, rate=Rate(0.2)) for machine in state.machines)
    pipeline = Pipeline([SmallerPods(cluster.usage.peaks, cluster.limit_ranges), SpareMachines()])
    return list(pipeline.run(replace(state, machines=machines))[1])


class OptionalKindsTest(unittest.TestCase):
    """snapshot, on lists that failed and on items of another form."""

    def test_an_item_that_cant_be_read_gives_why_and_its_kind_is_left_out(self) -> None:
        """The reason names the kind and the item by its place, and what needs the kind is left out, as if not listed.

        One volume kind that can't be read leaves all three out, and without the LimitRanges no pod can be sized.
        """
        whole = read(SMALL.objects, SAMPLES, {})
        cases: Dict[str, Tuple[Json, str]] = {
            CLAIMS.name: (
                {"metadata": {"name": "data-db-0"}},
                "persistentvolumeclaims[0].metadata.namespace is missing",
            ),
            VOLUMES.name: ({"metadata": {}}, "persistentvolumes[0].spec is missing"),
            CSI_NODES.name: (
                {"metadata": {"name": "node-one"}, "spec": {"drivers": [{"allocatable": {"count": 8}}]}},
                "csinodes.storage.k8s.io[0].spec.drivers[0].name is missing",
            ),
            LIMIT_RANGES.name: (
                {"metadata": {"namespace": "shop"}, "spec": {"limits": [{"type": "Container", "max": {"cpu": "two"}}]}},
                "'two' is not a Kubernetes quantity",
            ),
            AUTOSCALERS.name: (
                {"metadata": {"namespace": "shop"}},
                "horizontalpodautoscalers.autoscaling[0].spec is missing",
            ),
            CRON_JOBS.name: (
                {"metadata": {"name": "nightly"}, "spec": {}},
                "cronjobs.batch[0].metadata.namespace is missing",
            ),
            NAMESPACES.name: ({"metadata": {"labels": {"env": "dev"}}}, "namespaces[0].metadata.name is missing"),
        }
        for kind in OPTIONAL_KINDS:
            with self.subTest(kind=kind.name):
                item, text = cases[kind.name]
                reason = f"cannot read {kind.resource}: unexpected answer: {text}"
                self.assertEqual(read(SMALL.objects, SAMPLES, {kind.name: [item]}), without(whole, kind, reason))

    def test_without_one_volume_kind_a_pod_with_a_claim_stays_and_the_others_move(self) -> None:
        """Two db pods with a disk each are on two of four machines, and two web pods on the others; one holds all four.

        With every kind read, they go to one machine: $584 to $146. Without one of the volume kinds, the db pods
        keep their machines and the web pods join them: $584 to $292.
        """
        disks = with_disks()
        samples = [sample for sample in disks.samples if isinstance(sample, str)]
        lists: List[Lists] = [{}, *({kind.name: "not read"} for kind in (CLAIMS, VOLUMES, CSI_NODES))]
        for changes, after in zip(lists, (146, 292, 292, 292)):
            with self.subTest(changes=changes):
                spare = steps(read(disks.objects, samples, changes))[1]
                self.assertEqual((spare.before, spare.after), (584, after))

    def test_without_limit_ranges_no_request_changes(self) -> None:
        """Two machines of 3860m each hold three pods of 1000m that peak at 100m: $292, before and after.

        The LimitRange's minimum is 1000m, so read, it keeps each request at 1000m, and left out, it would not: each pod
        would ask 130m and one machine would hold all six, $292 to $146.
        """
        pods = [
            pod(
                "shop",
                f"web-{index}",
                f"node-{index // 3}",
                [container("app", {"cpu": "1", "memory": "1Gi"})],
                owners=[owner("ReplicaSet", "web-5d8f")],
            )
            for index in range(6)
        ]
        objects: Dict[str, List[Json]] = {
            **{kind.name: [] for kind in (*KINDS, *OPTIONAL_KINDS)},
            "nodes": [node("node-0", "westeurope-1"), node("node-1", "westeurope-1")],
            "pods": pods,
            "limitranges": [limit_range("shop", [{"type": "Container", "min": {"cpu": "1", "memory": "1Gi"}}])],
        }
        sample = top(*(f"shop  web-{index}  app  100m  100Mi" for index in range(6)))
        lists: List[Lists] = [{}, {LIMIT_RANGES.name: "cannot list limitranges: access denied"}]
        for changes in lists:
            with self.subTest(changes=changes):
                figures = [(step.before, step.after) for step in steps(read(objects, [sample], changes))]
                self.assertEqual(figures, [(292, 292), (292, 292)])


class AllowlistTest(unittest.TestCase):
    """What the allowlist keeps of a pod, as it counts on the pod's machine."""

    def test_an_ephemeral_volume_takes_a_slot_of_its_machine(self) -> None:
        """Two machines take three disks each, and each runs a pod with a claim and an ephemeral volume: $292, kept.

        The four disks fit no one machine. By the two claims alone, one machine would hold both pods: $292 to $146.
        """
        pods, names = [], []
        for index in range(2):
            name = f"db-{index}"
            volumes = [
                {"name": "data", "persistentVolumeClaim": {"claimName": f"data-{name}"}},
                {"name": "scratch", "ephemeral": {"volumeClaimTemplate": {"spec": {}}}},
            ]
            owners = [owner("StatefulSet", "db")]
            containers = [container("db", {"cpu": "1"})]
            pods.append(pod("shop", name, f"node-{index}", containers, owners=owners, spec={"volumes": volumes}))
            names += [f"data-{name}", f"{name}-scratch"]
        source = {"csi": {"driver": "disk.csi.azure.com", "volumeHandle": "disk"}}
        drivers = [{"name": "disk.csi.azure.com", "nodeID": "node", "allocatable": {"count": 3}}]
        objects: Dict[str, List[Json]] = {
            **{kind.name: [] for kind in (*KINDS, *OPTIONAL_KINDS)},
            "nodes": [node("node-0", "westeurope-1"), node("node-1", "westeurope-1")],
            "pods": pods,
            "persistentvolumeclaims": [claim("shop", name, f"pv-{name}") for name in names],
            "persistentvolumes": [volume(f"pv-{name}", source) for name in names],
            "csinodes": [csi_node("node-0", drivers), csi_node("node-1", drivers)],
        }
        spare = steps(read(objects, [], {}))[1]
        self.assertEqual((spare.before, spare.after), (292, 292))

    def test_a_sidecars_host_port_keeps_two_of_its_pods_apart(self) -> None:
        """Two machines run one pod each, and both pods' sidecars take port 8080 of their machine: $292, kept.

        Each pod asks 1 core of 4 and no port of its own, so without the sidecars one machine would hold both: $292 to
        $146.
        """
        ports = [{"containerPort": 8080, "hostPort": 8080, "protocol": "TCP"}]
        spec = {"initContainers": [container("proxy", ports=ports, restartPolicy="Always")]}
        owners = [owner("StatefulSet", "web")]
        objects: Dict[str, List[Json]] = {
            **{kind.name: [] for kind in (*KINDS, *OPTIONAL_KINDS)},
            "nodes": [node("node-0", "westeurope-1"), node("node-1", "westeurope-1")],
            "pods": [
                pod("shop", f"web-{n}", f"node-{n}", [container("web", {"cpu": "1"})], owners=owners, spec=spec)
                for n in range(2)
            ],
        }
        spare = steps(read(objects, [], {}))[1]
        self.assertEqual((spare.before, spare.after), (292, 292))
