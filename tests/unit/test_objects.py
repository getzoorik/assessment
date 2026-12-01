"""The allowlist: what is kept of each kind, the jq filter generated from it, and the typed objects read from it."""

import json
import unittest
from dataclasses import replace
from datetime import datetime
from fractions import Fraction
from typing import Dict, List, Optional, Sequence, Tuple

from tests.replay.clusters import (
    ANTI_AFFINITY,
    CONTROLLER,
    DEFAULT_TOLERATIONS,
    LINUX_ONLY,
    READ_AT,
    SMALL,
    SPREAD,
    SPREAD_PREFERRED,
    STARTED,
    WEB_LABELS,
    autoscaler,
    container,
    cron_job,
    job,
    kept_autoscaler,
    namespace,
    node,
    owner,
    pod,
    status,
    volume,
    writer,
)
from zoorik.cloud.fields import Record
from zoorik.errors import UnexpectedResponse
from zoorik.kubectl.api import Namespaces, Scaling, Snapshot, snapshot
from zoorik.kubectl.objects import (
    ADDON_MODE,
    AUTOSCALER,
    CRON_JOB,
    JOB,
    JQ_HELPERS,
    KINDS,
    LIMIT_RANGE,
    NAMESPACE,
    NODE,
    OPTIONAL_KINDS,
    POD,
    PODS,
    PRESENT,
    PROVISIONED,
    REQUIRED,
    VOLUME,
    WHOLE,
    AffinityTerm,
    Autoscaler,
    Container,
    CronJob,
    CsiNode,
    Each,
    Fields,
    FoldedKeys,
    HostPort,
    InitContainer,
    Json,
    LabelSelector,
    LimitItem,
    LimitRange,
    Namespace,
    Node,
    NodeSelectorTerm,
    Owned,
    OwnerRef,
    Page,
    PersistentVolume,
    PersistentVolumeClaim,
    Pod,
    Requirement,
    Run,
    SpreadConstraint,
    Taint,
    Toleration,
    Waiting,
    Writer,
    jq,
    jq_filter,
    label_keys,
    read_cron_job,
    read_limit_range,
    read_namespace,
    read_node,
    read_pod,
    read_run,
    read_volume,
    slim,
    slim_page,
)
from zoorik.kubectl.usage import Usage

MEBIBYTE = 2**20
GIBIBYTE = 2**30
NO_USAGE = Usage({}, None)
ZONE, REGION = "topology.kubernetes.io/zone", "topology.kubernetes.io/region"
BETA_ZONE, BETA_REGION = "failure-domain.beta.kubernetes.io/zone", "failure-domain.beta.kubernetes.io/region"


def page(kind_name: str, items: List[Json], token: str = "") -> Json:
    """Make a page of a list as the API server gives it."""
    return {
        "kind": kind_name,
        "apiVersion": "v1",
        "metadata": {"resourceVersion": "4096", "continue": token},
        "items": items,
    }


def read_small() -> Snapshot:
    """Read the small cluster's objects as the direct read keeps them, each kind's list in one page."""
    kept = {
        kind.name: slim_page(page(kind.list_kind, list(SMALL.objects[kind.name])), kind).items
        for kind in (*KINDS, *OPTIONAL_KINDS)
    }
    return snapshot({kind.name: kept[kind.name] for kind in KINDS}, kept, NO_USAGE, READ_AT)


def pods_by_name(read: Snapshot) -> Dict[str, Pod]:
    """Give the snapshot's pods by name."""
    return {item.name: item for item in read.pods}


def kept_run(raw: Json) -> Optional[Run]:
    """Read a Job as the direct read keeps it, as a CronJob's run."""
    return read_run(Record(slim(raw, JOB, "job"), "job"))


class SlimTest(unittest.TestCase):
    """slim: only the allowed fields."""

    def test_a_node_keeps_only_its_allowed_fields(self) -> None:
        """A node keeps its name, labels, taints, provider id, capacity, allocatable, version and when it was made."""
        raw = node("node-one", "westeurope-1")
        self.assertEqual(
            slim(raw, NODE, "nodes[0]"),
            {
                "metadata": {
                    "name": "node-one",
                    "labels": raw["metadata"]["labels"],
                    "creationTimestamp": "2025-12-01T00:00:00Z",
                },
                "spec": {"providerID": raw["spec"]["providerID"]},
                "status": {
                    "capacity": raw["status"]["capacity"],
                    "allocatable": raw["status"]["allocatable"],
                    "nodeInfo": {"kubeletVersion": "v1.30.4"},
                },
            },
        )

    def test_a_pod_keeps_only_its_allowed_fields(self) -> None:
        """A pod keeps no image, command, env or preferred term, no annotation's text, and only the controller owner."""
        raw = SMALL.objects["pods"][0]
        self.assertEqual(
            slim(raw, POD, "pods[0]"),
            {
                "metadata": {
                    "name": "web-6d4b75cb6d-abcde",
                    "namespace": "shop",
                    "ownerReferences": [{"kind": "ReplicaSet", "name": "web-6d4b75cb6d", "controller": True}],
                    "labels": WEB_LABELS,
                    "annotations": {},
                },
                "spec": {
                    "nodeName": "node-one",
                    "containers": [
                        {
                            "name": "app",
                            "resources": {
                                "requests": {"cpu": "250m", "memory": "256Mi"},
                                "limits": {"cpu": "500m", "memory": "512Mi"},
                            },
                        },
                        {"name": "proxy", "resources": {"limits": {"cpu": "100m", "memory": "64Mi"}}},
                    ],
                    "affinity": {
                        "nodeAffinity": {REQUIRED: {"nodeSelectorTerms": [LINUX_ONLY]}},
                        "podAffinity": {},
                        "podAntiAffinity": {REQUIRED: [ANTI_AFFINITY]},
                    },
                    "tolerations": DEFAULT_TOLERATIONS,
                    "topologySpreadConstraints": [SPREAD, SPREAD_PREFERRED],
                    "volumes": [],
                },
                "status": {
                    "phase": "Running",
                    "startTime": STARTED,
                    "containerStatuses": [{"restartCount": 0, "state": {}}, {"restartCount": 0, "state": {}}],
                },
            },
        )

    def test_an_autoscaler_keeps_only_its_allowed_fields(self) -> None:
        """An autoscaler keeps its target, its minimum, its metrics' types, its policy to scale down and who wrote it.

        Of a tool's label or annotation only that it is there, of an owner nothing, and of a program's fields only
        whether the minimum is one.
        """
        raw = autoscaler(
            "shop",
            "web",
            "Rollout",
            labels={"app.kubernetes.io/managed-by": "Helm", "app": "web", "helm.toolkit.fluxcd.io/name": "web"},
            annotations={"note": "private-note", "meta.helm.sh/release-name": "web"},
            ownerReferences=[owner("ScaledObject", "web")],
            managedFields=[writer("helm"), writer("kubectl", "Apply", {"f:metadata": {"f:labels": {}}}), CONTROLLER],
        )
        raw["spec"]["behavior"] = {
            "scaleUp": {"selectPolicy": "Max"},
            "scaleDown": {"selectPolicy": "Disabled", "stabilizationWindowSeconds": 300},
        }
        self.assertEqual(
            slim(raw, AUTOSCALER, "horizontalpodautoscalers[0]"),
            {
                "metadata": {
                    "namespace": "shop",
                    "labels": {"app.kubernetes.io/managed-by": "Helm", "helm.toolkit.fluxcd.io/name": True},
                    "annotations": {"meta.helm.sh/release-name": True},
                    "ownerReferences": [{}],
                    "managedFields": [
                        {"manager": "helm", "operation": "Update", "fieldsV1": {"f:spec": {"f:minReplicas": True}}},
                        {"manager": "kubectl", "operation": "Apply", "fieldsV1": {}},
                        {"manager": "kube-controller-manager", "operation": "Update", "fieldsV1": {}},
                    ],
                },
                "spec": {
                    "scaleTargetRef": {"kind": "Rollout", "name": "web"},
                    "minReplicas": 2,
                    "metrics": [{"type": "Resource"}],
                    "behavior": {"scaleDown": {"selectPolicy": "Disabled"}},
                },
            },
        )

    def test_a_job_and_a_cron_job_keep_only_their_allowed_fields(self) -> None:
        """Of a Job its controller, its start and how its conditions stand; of a CronJob when it runs."""
        self.assertEqual(
            slim(job("shop", "report-1", "report", STARTED, "2026-01-01T01:00:00Z"), JOB, "jobs[0]"),
            {
                "metadata": {
                    "name": "report-1",
                    "namespace": "shop",
                    "ownerReferences": [{"kind": "CronJob", "name": "report", "controller": True}],
                },
                "status": {
                    "startTime": "2026-01-01T00:00:00Z",
                    "conditions": [
                        {"type": "Suspended", "status": "False", "lastTransitionTime": "2026-01-01T00:00:00Z"},
                        {"type": "Complete", "status": "True", "lastTransitionTime": "2026-01-01T01:00:00Z"},
                    ],
                },
            },
        )
        self.assertEqual(
            slim(cron_job("shop", "report", "0 9 * * *"), CRON_JOB, "cronjobs[0]"),
            {"metadata": {"name": "report", "namespace": "shop"}, "spec": {"schedule": "0 9 * * *", "suspend": False}},
        )

    def test_a_namespace_keeps_its_name_and_labels(self) -> None:
        """Not what its annotations say."""
        self.assertEqual(
            slim(namespace("shop", {"env": "dev"}), NAMESPACE, "namespaces[0]"),
            {"metadata": {"name": "shop", "labels": {"kubernetes.io/metadata.name": "shop", "env": "dev"}}},
        )

    def test_a_list_keeps_only_the_items_with_a_where_field_set(self) -> None:
        """With where, an item is kept when one of its fields is there and not false, as jq's select keeps it."""
        items = [{"name": "one", "controller": True}, {"name": "two", "controller": False}, {"name": "three", "x": 0}]
        for where, names in ((("controller",), ["one"]), (("controller", "x"), ["one", "three"])):
            with self.subTest(where=where):
                kept = slim(items, Each(Fields({"name": WHOLE}), where), "owners")
                self.assertEqual(kept, [{"name": name} for name in names])

    def test_folded_keys_are_kept_in_any_case(self) -> None:
        """The tier keys are kept whatever their case, and every other attribute goes."""
        attributes = {"skuName": "Premium_LRS", "StorageAccountType": "Premium_LRS", "cachingMode": "ReadOnly"}
        self.assertEqual(
            slim(attributes, FoldedKeys(("skuname", "storageaccounttype")), "attributes"),
            {"skuName": "Premium_LRS", "StorageAccountType": "Premium_LRS"},
        )

    def test_a_value_of_another_shape_is_unexpected(self) -> None:
        """An object where a list belongs, or the other way round, is refused and named by its path."""
        with self.assertRaisesRegex(UnexpectedResponse, r"^unexpected answer: pods\[0\]\.metadata is not an object$"):
            slim({"metadata": "web"}, POD, "pods[0]")
        with self.assertRaisesRegex(
            UnexpectedResponse, r"^unexpected answer: pods\[0\]\.spec\.containers is not a list$"
        ):
            slim({"spec": {"containers": {}}}, POD, "pods[0]")


class SlimPageTest(unittest.TestCase):
    """slim_page: one page of a list."""

    def test_a_page_keeps_its_items_and_its_next_token(self) -> None:
        """The items are kept by the kind's rule, with the next page's token; the last page has none."""
        nodes = [node("node-one", "westeurope-1")]
        self.assertEqual(slim_page(page("NodeList", nodes, "page1="), KINDS[0]).token, "page1=")
        self.assertEqual(slim_page(page("NodeList", nodes), KINDS[0]), Page([slim(nodes[0], NODE, "nodes[0]")], None))
        self.assertIsNone(slim_page({"kind": "NodeList", "items": []}, KINDS[0]).token)

    def test_a_page_of_another_kind_is_unexpected(self) -> None:
        """An answer of another kind than the list asked for is refused."""
        with self.assertRaisesRegex(UnexpectedResponse, r"^unexpected answer: kubectl gave a Status for pods$"):
            slim_page({"kind": "Status", "items": []}, PODS)

    def test_ended_pods_and_objects_with_no_controller_are_not_kept(self) -> None:
        """Pods that ended, and ReplicaSets and Jobs with no controller owner, are left out."""
        kept = {
            kind.name: len(slim_page(page(kind.list_kind, list(SMALL.objects[kind.name])), kind).items)
            for kind in (*KINDS, *OPTIONAL_KINDS)
        }
        self.assertEqual(
            kept,
            {
                "nodes": 2,
                "pods": 8,
                "replicasets": 1,
                "jobs": 2,
                "persistentvolumeclaims": 2,
                "persistentvolumes": 4,
                "csinodes": 2,
                "limitranges": 1,
                "horizontalpodautoscalers": 1,
                "cronjobs": 1,
                "namespaces": 2,
            },
        )


class JqTest(unittest.TestCase):
    """jq and jq_filter: the same rules, written for jq."""

    def test_each_rule_is_written_as_jq(self) -> None:
        """Fields, Each with and without where, FoldedKeys, Present and Whole each have their jq form."""
        rule = Fields(
            {
                "a": WHOLE,
                "b": Each(Fields({"c": WHOLE}), where=("c", "f")),
                "d": Each(Fields({})),
                "e": FoldedKeys(("x",)),
                "f": PRESENT,
            }
        )
        self.assertEqual(
            jq(rule),
            '(k("a"; .) + k("b"; e("c", "f"; (k("c"; .)))) + k("d"; map({})) '
            '+ k("e"; with_entries(select(.key | ascii_downcase | . == "x"))) + k("f"; true))',
        )

    def test_each_kinds_filter_keeps_its_items_and_applies_its_test(self) -> None:
        """A kind's filter starts with the helpers, maps every item by its rule, then selects by its test."""
        nodes = jq_filter(KINDS[0])
        self.assertEqual(nodes, f"{JQ_HELPERS} [.items[] | {jq(NODE)}]")
        self.assertIn('| select(.status.phase != "Succeeded" and .status.phase != "Failed")]', jq_filter(PODS))
        self.assertIn("| select((.metadata.ownerReferences // []) | length > 0)]", jq_filter(KINDS[2]))

    def test_the_pods_filter_narrows_their_labels(self) -> None:
        """The pods' filter names the keys placement uses, then keeps only those labels."""
        pods = jq_filter(PODS)
        self.assertIn(f'+ ["{ADDON_MODE}"] | map({{(.): true}}) | add) as $keep', pods)
        self.assertTrue(pods.endswith("with_entries(select($keep[.key])) else . end]"))

    def test_no_filter_holds_a_single_quote(self) -> None:
        """Each filter goes inside single quotes in the shell script, so none holds one."""
        self.assertEqual([kind.name for kind in (*KINDS, *OPTIONAL_KINDS) if "'" in jq_filter(kind)], [])


class ReadTest(unittest.TestCase):
    """The typed objects read from what was kept."""

    def setUp(self) -> None:
        """Read the small cluster."""
        self.read = read_small()
        self.pods = pods_by_name(self.read)

    def test_a_node_is_read_in_scheduler_units(self) -> None:
        """Capacity and allocatable are read in millicores and bytes, with the node's taints and provider id."""
        self.assertEqual(
            self.read.nodes[1],
            Node(
                name="node-two",
                labels=SMALL.objects["nodes"][1]["metadata"]["labels"],
                taints=(Taint("dedicated", "db", "NoSchedule"),),
                provider_id="azure:///node-two",
                capacity={"cpu": 4000, "memory": 16393364 * 1024, "pods": 110, "ephemeral-storage": 129886128 * 1024},
                allocatable={"cpu": 3860, "memory": 12880532 * 1024, "pods": 110, "ephemeral-storage": 119703055367},
                kubelet_version="v1.30.4",
                created=datetime(2025, 12, 1),
            ),
        )

    def test_a_node_that_gives_no_status_is_read_with_none(self) -> None:
        """A node with no status, an empty one or an empty nodeInfo gives no room and no version."""

        def without(status: Dict[str, Json]) -> Node:
            """Read a node that gives this much of its status."""
            return read_node(Record(slim({"metadata": {"name": "node-one"}, **status}, NODE, "node"), "node"))

        cases: List[Dict[str, Json]] = [
            {},
            {"status": {}},
            {"status": {"nodeInfo": {}}},
            {"status": {"capacity": None}},
        ]
        for given in cases:
            with self.subTest(status=given):
                self.assertEqual(without(given), Node("node-one", {}, (), None, {}, {}, None))
        version = without({"status": {"nodeInfo": {"kubeletVersion": "v1.30.4"}}})
        self.assertEqual(version, Node("node-one", {}, (), None, {}, {}, "v1.30.4"))

    def test_a_limit_range_with_no_limits_is_read_with_none(self) -> None:
        """A LimitRange with no spec, an empty one or null limits, as the API stores an empty list, limits nothing."""
        cases: List[Dict[str, Json]] = [{}, {"spec": {}}, {"spec": {"limits": None}}]
        for spec in cases:
            with self.subTest(spec=spec):
                kept = slim({"metadata": {"namespace": "shop"}, **spec}, LIMIT_RANGE, "limits")
                self.assertEqual(read_limit_range(Record(kept, "limits")), LimitRange("shop", ()))

    def test_requests_are_read_as_stored_with_no_limit_fallback(self) -> None:
        """A container that sets only limits has no requests; the limits are never read as requests."""
        self.assertEqual(
            self.pods["web-6d4b75cb6d-abcde"].containers,
            (
                Container("app", {"cpu": 250, "memory": 256 * MEBIBYTE}, {"cpu": 500, "memory": 512 * MEBIBYTE}, ()),
                Container("proxy", {}, {"cpu": 100, "memory": 64 * MEBIBYTE}, ()),
            ),
        )

    def test_only_the_controller_owner_is_read(self) -> None:
        """A pod's controller is its controller owner reference, never another owner; with none, it has none."""
        two_owners = pod(
            "shop",
            "batch-one",
            "node-one",
            [container("app")],
            owners=[owner("Workflow", "flow-one", controller=False), owner("ReplicaSet", "batch-7c9d8b")],
        )
        kept = slim_page(page("PodList", [two_owners]), PODS).items
        read = snapshot(
            {**{kind.name: [] for kind in KINDS}, "pods": kept},
            {kind.name: [] for kind in OPTIONAL_KINDS},
            NO_USAGE,
            READ_AT,
        )
        self.assertEqual(read.pods[0].controller, OwnerRef("ReplicaSet", "batch-7c9d8b"))
        self.assertEqual(self.pods["web-6d4b75cb6d-abcde"].controller, OwnerRef("ReplicaSet", "web-6d4b75cb6d"))
        self.assertIsNone(self.pods["step-one"].controller)
        self.assertIsNone(self.pods["debug"].controller)

    def test_how_a_pod_does_is_read(self) -> None:
        """When its node took it on, and which of its containers wait to run, why, and after how many restarts."""
        statuses = [status("app", "CrashLoopBackOff", 16), status("proxy", "ImagePullBackOff"), status("agent")]
        inits = [status("setup", "PodInitializing")]
        raw = pod("shop", "web-0", "node-one", [container("app")], statuses=statuses)
        raw["status"]["initContainerStatuses"] = inits
        kept = slim(raw, POD, "pod")
        self.assertNotIn("private", json.dumps(kept["status"]))
        read = read_pod(Record(kept, "pod"))
        self.assertEqual(read.started, datetime(2026, 1, 1))
        self.assertEqual(
            read.waiting,
            (Waiting("PodInitializing", 0), Waiting("CrashLoopBackOff", 16), Waiting("ImagePullBackOff", 0)),
        )

    def test_a_pod_no_node_has_says_nothing_of_how_it_does(self) -> None:
        """No time and no container's status; nor does one whose time, state or reason the API server left out."""
        waiting = self.pods["web-6d4b75cb6d-fghij"]
        self.assertEqual((waiting.started, waiting.waiting), (None, ()))
        raw = pod("shop", "web-0", "node-one", [container("app")], started="5 Jan 2026")
        raw["status"]["containerStatuses"] = [{"restartCount": 1}, {"restartCount": 2, "state": {"waiting": {}}}]
        read = read_pod(Record(slim(raw, POD, "pod"), "pod"))
        self.assertEqual((read.started, read.waiting), (None, (Waiting("", 2),)))

    def test_a_pod_owned_by_a_node_is_static(self) -> None:
        """Only the pod whose controller is a Node is static."""
        self.assertEqual([item.name for item in self.read.pods if item.static], ["kube-proxy-node-two"])

    def test_scheduling_terms_are_read(self) -> None:
        """Required node affinity, required anti-affinity, spread constraints and tolerations are read as typed."""
        web = self.pods["web-6d4b75cb6d-abcde"]
        linux = Requirement("kubernetes.io/os", "In", ("linux",))
        self.assertEqual(web.node_affinity, (NodeSelectorTerm((linux,), ()),))
        self.assertEqual(
            web.anti_affinity,
            (
                AffinityTerm(
                    LabelSelector({}, (Requirement("app", "In", ("web",)),)),
                    (),
                    None,
                    "kubernetes.io/hostname",
                    ("version",),
                    (),
                ),
            ),
        )
        self.assertEqual(web.affinity, ())
        self.assertEqual(
            web.spread,
            (
                SpreadConstraint(
                    1,
                    "topology.kubernetes.io/zone",
                    "DoNotSchedule",
                    LabelSelector({"app": "web"}, ()),
                    None,
                    None,
                    None,
                    ("pod-template-hash",),
                ),
                SpreadConstraint(
                    1,
                    "kubernetes.io/hostname",
                    "ScheduleAnyway",
                    LabelSelector({"tier": "front"}, ()),
                    None,
                    None,
                    None,
                    (),
                ),
            ),
        )
        self.assertEqual(
            web.tolerations,
            (
                Toleration("node.kubernetes.io/not-ready", "Exists", None, "NoExecute"),
                Toleration("node.kubernetes.io/unreachable", "Exists", None, "NoExecute"),
            ),
        )
        db = self.pods["db-0"]
        self.assertEqual(db.affinity[0].mismatch_label_keys, ("track",))
        self.assertEqual(db.node_selector, {"kubernetes.io/os": "linux"})
        self.assertEqual(db.tolerations, (Toleration("dedicated", "Equal", "db", "NoSchedule"),))
        self.assertIsNone(web.requests)

    def test_pod_resources_ports_inits_and_claims_are_read(self) -> None:
        """Pod-level resources, overhead, host ports, init containers with sidecars, and claim names are read."""
        db = self.pods["db-0"]
        self.assertEqual((db.requests, db.limits), ({"cpu": 1000, "memory": 3 * GIBIBYTE}, {"memory": 4 * GIBIBYTE}))
        self.assertEqual(db.claims, ("data-db-0",))
        report = self.pods["report-28100000-x7k2p"]
        self.assertEqual(report.overhead, {"cpu": 250, "memory": 120 * MEBIBYTE})
        self.assertEqual(
            report.init_containers,
            (
                InitContainer("setup", {"cpu": 200}, {}, (), sidecar=False),
                InitContainer("log-shipper", {"cpu": 50, "memory": 32 * MEBIBYTE}, {}, (), sidecar=True),
            ),
        )
        self.assertEqual(self.pods["agent-x2k4p"].containers[0].host_ports, (HostPort(9100, "TCP"),))
        pending = self.pods["web-6d4b75cb6d-fghij"]
        self.assertIsNone(pending.node)

    def test_owners_claims_volumes_csi_nodes_and_limit_ranges_are_read(self) -> None:
        """The other kinds are read as typed, each with what a later step needs."""
        self.assertEqual(
            self.read.owners,
            (
                Owned("ReplicaSet", "shop", "web-6d4b75cb6d", OwnerRef("Deployment", "web")),
                Owned("Job", "batch", "report-28100000", OwnerRef("CronJob", "report")),
                Owned("Job", "batch", "report-28099000", OwnerRef("CronJob", "report")),
            ),
        )
        self.assertEqual(
            self.read.storage.claims,
            (
                PersistentVolumeClaim("shop", "data-db-0", "pv-data-db-0"),
                PersistentVolumeClaim("shop", "waiting", None),
            ),
        )
        zone = Requirement("topology.disk.csi.azure.com/zone", "In", ("westeurope-2",))
        self.assertEqual(
            self.read.storage.volumes,
            (
                PersistentVolume(
                    "pv-data-db-0", "disk.csi.azure.com", "Premium_LRS", (NodeSelectorTerm((zone,), ()),), False, "data"
                ),
                PersistentVolume("pv-cache", "disk.csi.azure.com", "StandardSSD_LRS", None, False, ""),
                PersistentVolume("pv-legacy", "disk.csi.azure.com", None, None, True, ""),
                PersistentVolume("pv-share", None, None, None, False, ""),
            ),
        )
        self.assertEqual(
            self.read.storage.csi_nodes,
            (
                CsiNode("node-one", {"disk.csi.azure.com": 8, "file.csi.azure.com": None}),
                CsiNode("node-two", {"disk.csi.azure.com": 8}),
            ),
        )
        self.assertEqual(
            self.read.limit_ranges,
            (
                LimitRange(
                    "shop",
                    (
                        LimitItem(
                            "Container",
                            {"cpu": 50, "memory": 64 * MEBIBYTE},
                            {"cpu": 2000, "memory": 4 * GIBIBYTE},
                            {"cpu": Fraction(4)},
                        ),
                        LimitItem("PersistentVolumeClaim", {"storage": GIBIBYTE}, {}, {}),
                    ),
                ),
            ),
        )

    def test_a_claim_is_named_by_its_volume_or_after_its_pod_and_ephemeral_volume(self) -> None:
        """A generic ephemeral volume's claim is the pod's name and the volume's; a volume of another type has none."""
        volumes = [
            {"name": "data", "persistentVolumeClaim": {"claimName": "data-db-0"}},
            {"name": "scratch", "ephemeral": {"volumeClaimTemplate": {"spec": {"storageClassName": "managed-csi"}}}},
            {"name": "config", "configMap": {"name": "db-config"}},
        ]
        kept = slim(pod("shop", "db-0", "node-two", [container("db")], spec={"volumes": volumes}), POD, "pod")
        self.assertEqual(
            kept["spec"]["volumes"],
            [
                {"name": "data", "persistentVolumeClaim": {"claimName": "data-db-0"}},
                {"name": "scratch", "ephemeral": {}},
            ],
        )
        self.assertEqual(read_pod(Record(kept, "pod")).claims, ("data-db-0", "db-0-scratch"))

    def test_of_a_device_claim_only_whether_the_pod_has_one_is_read(self) -> None:
        """A pod with a resource claim has a device claim; one with no such field has none."""
        claimed = [{"name": "gpu", "resourceClaimTemplateName": "one-gpu"}]
        raw = pod("shop", "train-0", "node-one", [container("train")], spec={"resourceClaims": claimed})
        kept = slim(raw, POD, "pod")
        self.assertEqual(kept["spec"]["resourceClaims"], [{}])
        self.assertIs(read_pod(Record(kept, "pod")).device_claims, True)
        self.assertEqual({item.device_claims for item in self.read.pods}, {False})

    def test_of_the_annotations_only_the_size_fargate_gave_is_read(self) -> None:
        """A pod on Fargate says its size; one with other annotations, or none, says nothing."""
        raw = pod("shop", "web-0", "fargate-one", [container("web")])
        raw["metadata"]["annotations"][PROVISIONED] = "0.25vCPU 0.5GB"
        kept = slim(raw, POD, "pod")
        self.assertEqual(kept["metadata"]["annotations"], {PROVISIONED: "0.25vCPU 0.5GB"})
        self.assertEqual(read_pod(Record(kept, "pod")).provisioned, "0.25vCPU 0.5GB")
        del raw["metadata"]["annotations"]
        self.assertEqual(read_pod(Record(slim(raw, POD, "pod"), "pod")).provisioned, "")
        self.assertEqual({item.provisioned for item in self.read.pods}, {""})

    def test_an_init_containers_host_ports_are_read(self) -> None:
        """Of an init container's ports, sidecar or not, those on the node are kept, as a container's are."""
        ports = [
            {"containerPort": 8080, "hostPort": 8080, "protocol": "TCP"},
            {"containerPort": 9100, "protocol": "TCP"},
        ]
        inits = [container("setup", ports=ports), container("proxy", ports=ports, restartPolicy="Always")]
        kept = slim(pod("shop", "web-0", "node-one", [container("web")], spec={"initContainers": inits}), POD, "pod")
        host = {"hostPort": 8080, "protocol": "TCP"}
        self.assertEqual([item["ports"] for item in kept["spec"]["initContainers"]], [[host], [host]])
        self.assertEqual(
            read_pod(Record(kept, "pod")).init_containers,
            (
                InitContainer("setup", {}, {}, (HostPort(8080, "TCP"),), sidecar=False),
                InitContainer("proxy", {}, {}, (HostPort(8080, "TCP"),), sidecar=True),
            ),
        )

    def test_a_node_whose_time_cant_be_read_is_read_with_none(self) -> None:
        """Nothing is known of when it was made."""
        raw = {"metadata": {"name": "node-one", "creationTimestamp": "5 Jan 2026"}}
        self.assertIsNone(read_node(Record(slim(raw, NODE, "node"), "node")).created)

    def test_a_run_is_read_from_a_job_that_a_cron_job_made(self) -> None:
        """It runs from when it started to when it completed or failed, or goes on."""
        started, at = datetime(2026, 1, 1), "2026-01-01T01:30:00Z"
        self.assertEqual(
            self.read.schedules.runs,
            (
                Run("batch", "report", started, None, completed=False),
                Run("batch", "report", datetime(2025, 12, 31), datetime(2025, 12, 31, 1), completed=True),
            ),
        )
        half_past = datetime(2026, 1, 1, 1, 30)
        conditions: Dict[str, Tuple[Json, Optional[datetime], bool]] = {
            "completed": ({"type": "Complete", "status": "True", "lastTransitionTime": at}, half_past, True),
            "failed": ({"type": "Failed", "status": "True", "lastTransitionTime": at}, half_past, False),
            "about to": ({"type": "SuccessCriteriaMet", "status": "True", "lastTransitionTime": at}, None, False),
            "not": ({"type": "Complete", "status": "False", "lastTransitionTime": at}, None, False),
            "no time": ({"type": "Complete", "status": "True"}, None, False),
        }
        for case, (condition, ended, completed) in conditions.items():
            with self.subTest(case):
                raw = job("shop", "report-1", "report", STARTED)
                raw["status"]["conditions"] = [condition]
                self.assertEqual(kept_run(raw), Run("shop", "report", started, ended, completed))

    def test_a_job_that_no_cron_job_made_or_that_hasnt_started_is_no_run(self) -> None:
        """Another controller's Job, one with no start yet, and one with no status."""
        other = job("shop", "report-1", "report", STARTED)
        other["metadata"]["ownerReferences"] = [owner("Workflow", "report")]
        waiting = job("shop", "report-1", "report", STARTED)
        del waiting["status"]["startTime"]
        bare = job("shop", "report-1", "report", STARTED)
        del bare["status"]
        for raw in (other, waiting, bare):
            with self.subTest(raw):
                self.assertIsNone(kept_run(raw))

    def test_a_cron_job_is_read(self) -> None:
        """When it runs, and whether it is suspended: not where its object doesn't say so."""
        self.assertEqual(self.read.schedules.cron_jobs, (CronJob("batch", "report", "0 0 * * *", suspended=False),))
        for suspend, suspended in ((True, True), (False, False), (None, False)):
            with self.subTest(suspend):
                raw = cron_job("shop", "report", "@hourly")
                raw["spec"]["suspend"] = suspend
                read = read_cron_job(Record(slim(raw, CRON_JOB, "cronjob"), "cronjob"))
                self.assertEqual(read, CronJob("shop", "report", "@hourly", suspended))

    def test_a_namespace_is_read(self) -> None:
        """Its name and its labels; one may have none."""
        batch, shop = {"kubernetes.io/metadata.name": "batch"}, {"kubernetes.io/metadata.name": "shop"}
        found = (Namespace("batch", batch), Namespace("shop", {**shop, "env": "staging"}))
        self.assertEqual(self.read.namespaces, Namespaces(found, None))
        bare = read_namespace(Record(slim({"metadata": {"name": "old"}}, NAMESPACE, "namespace"), "namespace"))
        self.assertEqual(bare, Namespace("old", {}))

    def test_an_autoscaler_is_read(self) -> None:
        """An autoscaler names its target, its minimum, who wrote it and its metrics' types."""
        writers = (Writer("kubectl-autoscale", "Update", True), Writer("kube-controller-manager", "Update", False))
        read = Autoscaler(
            "shop",
            "Deployment",
            "web",
            2,
            managed_by="",
            marked=False,
            owned=False,
            writers=writers,
            metrics=("Resource",),
            scales_down=True,
        )
        self.assertEqual(self.read.scaling, Scaling((read,), None))

    def test_an_autoscaler_that_gives_less_is_read_with_none(self) -> None:
        """With no minReplicas it keeps 1 copy, as the API has it; a writer or a metric may leave its name out."""
        target = {"kind": "Deployment", "name": "web"}
        raw: Json = {"metadata": {"namespace": "shop", "managedFields": [{}]}, "spec": {"scaleTargetRef": target}}
        bare = Autoscaler("shop", "Deployment", "web", 1, "", False, False, (Writer("", "", False),), (), True)
        self.assertEqual(kept_autoscaler(raw), bare)
        raw["spec"]["metrics"] = [{}]
        self.assertEqual(kept_autoscaler(raw), replace(bare, metrics=("",)))

    def test_one_label_or_annotation_of_a_tool_marks_an_autoscaler(self) -> None:
        """Each mark counts alone, whatever its value, an empty one too; another label or annotation doesn't."""
        for key in ("argocd.argoproj.io/instance", "kustomize.toolkit.fluxcd.io/name", "helm.toolkit.fluxcd.io/name"):
            for value in ("shop", ""):
                with self.subTest(key=key, value=value):
                    self.assertTrue(kept_autoscaler(autoscaler("shop", "web", labels={key: value})).marked)
        for key in (
            "argocd.argoproj.io/tracking-id",
            "meta.helm.sh/release-name",
            "kubectl.kubernetes.io/last-applied-configuration",
        ):
            for value in ("shop", ""):
                with self.subTest(key=key, value=value):
                    self.assertTrue(kept_autoscaler(autoscaler("shop", "web", annotations={key: value})).marked)
        for changes in ({"labels": {"app": "web"}}, {"annotations": {"note": "web"}}, {"labels": None}):
            with self.subTest(changes=changes):
                self.assertFalse(kept_autoscaler(autoscaler("shop", "web", **changes)).marked)

    def test_a_volumes_zone_and_region_labels_are_kept_alone(self) -> None:
        """Of a volume's labels, the run keeps those the scheduler matches with a node's."""
        raw = volume("pv-one", {"csi": {"driver": "disk.csi.azure.com"}})
        raw["metadata"]["labels"] = {BETA_ZONE: "westeurope-1", "topology.kubernetes.io/region": "westeurope", "a": "b"}
        kept = slim(raw, VOLUME, "pv-one")
        self.assertEqual(
            kept["metadata"],
            {"name": "pv-one", "labels": {BETA_ZONE: "westeurope-1", "topology.kubernetes.io/region": "westeurope"}},
        )

    def test_a_volumes_zone_and_region_labels_say_which_nodes_it_reaches(self) -> None:
        """Each label is one of the node's values, the beta label by today's name; a node with none of them passes.

        Two zones are parted by two underscores, and a label with an empty part is no rule, as the scheduler reads it.
        A node affinity holds with them; its empty term matches no node.
        """
        gone = tuple(Requirement(key, "DoesNotExist", ()) for key in (ZONE, REGION, BETA_ZONE, BETA_REGION))
        in_1 = Requirement(ZONE, "In", ("westeurope-1",))
        own = {"key": "topology.disk.csi.azure.com/zone", "operator": "In", "values": ["westeurope-1"]}
        of_driver = Requirement("topology.disk.csi.azure.com/zone", "In", ("westeurope-1",))
        host = {"key": "metadata.name", "operator": "In", "values": ["node-one"]}
        on_host = Requirement("metadata.name", "In", ("node-one",))
        cases: Dict[str, Tuple[Json, Optional[List[Json]], Optional[List[NodeSelectorTerm]]]] = {
            "no label": ({}, None, None),
            "an empty part": ({BETA_ZONE: "westeurope-1__"}, None, None),
            "a zone": ({ZONE: "westeurope-1"}, None, [NodeSelectorTerm((in_1,), ()), NodeSelectorTerm(gone, ())]),
            "two zones and a region, as the beta labels name them": (
                {BETA_ZONE: "westeurope-1__westeurope-2", BETA_REGION: "westeurope"},
                None,
                [
                    NodeSelectorTerm(
                        (
                            Requirement(ZONE, "In", ("westeurope-1", "westeurope-2")),
                            Requirement(REGION, "In", ("westeurope",)),
                        ),
                        (),
                    ),
                    NodeSelectorTerm(gone, ()),
                ],
            ),
            "a zone, and a node affinity": (
                {ZONE: "westeurope-1"},
                [{"matchExpressions": [own]}, {}, {"matchFields": [host]}],
                [
                    NodeSelectorTerm((of_driver, in_1), ()),
                    NodeSelectorTerm((of_driver, *gone), ()),
                    NodeSelectorTerm((in_1,), (on_host,)),
                    NodeSelectorTerm(gone, (on_host,)),
                ],
            ),
        }
        for name, (labels, terms, expected) in cases.items():
            with self.subTest(name):
                raw = volume("pv-one", {"csi": {"driver": "disk.csi.azure.com"}})
                raw["metadata"]["labels"] = labels
                if terms is not None:
                    raw["spec"]["nodeAffinity"] = {"required": {"nodeSelectorTerms": terms}}
                found = read_volume(Record(slim(raw, VOLUME, "pv-one"), "pv-one")).node_affinity
                self.assertEqual(found, None if expected is None else tuple(expected))

    def test_a_volumes_id_is_the_last_part_of_what_names_it(self) -> None:
        """A CSI volume's handle, or an in-tree EBS volume's id; another has none, and nothing else of it is kept."""
        ebs = "awsElasticBlockStore"
        cases: Sequence[Tuple[Json, Json, str]] = (
            ({"csi": {"driver": "ebs.csi.aws.com", "volumeHandle": "vol-01"}}, {}, "vol-01"),
            ({"csi": {"driver": "disk.csi.azure.com", "volumeHandle": "/resourceGroups/one/disks/data"}}, {}, "data"),
            ({"csi": {"driver": "ebs.csi.aws.com"}}, {}, ""),
            ({ebs: {"volumeID": "aws://eu-west-1a/vol-02"}}, {"fsType": "ext4"}, "vol-02"),
            ({ebs: {"volumeID": "vol-03"}}, {"partition": 1}, "vol-03"),
            ({"azureDisk": {}}, {"diskName": "data"}, ""),
            ({}, {}, ""),
        )
        for source, dropped, expected in cases:
            with self.subTest(source):
                raw = volume("pv-one", {key: {**fields, **dropped} for key, fields in source.items()})
                kept = slim(raw, VOLUME, "pv-one")
                self.assertEqual({key: kept["spec"].get(key) for key in source}, source)
                self.assertEqual(read_volume(Record(kept, "pv-one")).handle, expected)

    def test_two_tier_keys_name_one_tier_only_when_they_agree(self) -> None:
        """The two tier keys with one value give it; with two values, the volume names no tier."""

        def tier(attributes: Dict[str, str]) -> object:
            """Read the tier of a CSI volume with these attributes."""
            raw = volume("pv-one", {"csi": {"driver": "disk.csi.azure.com", "volumeAttributes": attributes}})
            return read_volume(Record(slim(raw, VOLUME, "pv-one"), "pv-one")).tier

        self.assertEqual(tier({"skuname": "Premium_LRS", "storageAccountType": "Premium_LRS"}), "Premium_LRS")
        self.assertIsNone(tier({"skuname": "Premium_LRS", "storageAccountType": "Standard_LRS"}))
        self.assertIsNone(tier({"cachingMode": "ReadOnly"}))


class LabelsTest(unittest.TestCase):
    """The pod labels the run reads."""

    def test_the_keys_come_from_required_placement_terms(self) -> None:
        """DoNotSchedule spread and required affinity terms name the keys; preferences name none."""
        self.assertEqual(
            label_keys(read_small().pods),
            frozenset({"app", "pod-template-hash", "version", "role", "track", ADDON_MODE}),
        )

    def test_a_label_no_required_placement_term_uses_is_dropped(self) -> None:
        """Each pod keeps only the labels whose keys a required term uses, and the add-on manager's mode."""
        labels = {item.name: item.labels for item in read_small().pods}
        web = {"app": "web", "pod-template-hash": "6d4b75cb6d", "version": "v2"}
        self.assertEqual(
            labels,
            {
                "web-6d4b75cb6d-abcde": web,
                "web-6d4b75cb6d-fghij": web,
                "agent-x2k4p": {"app": "agent"},
                "kube-proxy-node-two": {ADDON_MODE: "Reconcile"},
                "report-28100000-x7k2p": {"app": "report-28100000-x7k2p"},
                "db-0": {"app": "db-0"},
                "debug": {"app": "debug", "role": "cache", "track": "stable"},
                "step-one": {"app": "step-one"},
            },
        )
