"""The allowlist: the only fields the run reads of each kind, the typed objects read from them, and the jq filter.

One allowlist serves both read methods. The direct read keeps each page's allowed fields with slim_page; the
command-invoke read runs jq_filter, which is generated from the same rules, inside the cluster. Both then read what was
kept into the typed objects below. Env values, images, commands, what an annotation says (but the size that Fargate gave
a pod) and every other field are never read.
"""

import string
from dataclasses import dataclass, replace
from datetime import datetime
from fractions import Fraction
from typing import Any, Dict, FrozenSet, Iterator, List, Mapping, Optional, Sequence, Set, Tuple, Union

from zoorik.cloud.cli import utc_time
from zoorik.cloud.fields import Record
from zoorik.errors import UnexpectedResponse
from zoorik.kubectl.quantity import quantity, resources

# A JSON value as the API sends it.
Json = Any

# The table of jq's ascii_downcase, so that both readers fold a key the same way.
ASCII_DOWNCASE = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
REQUIRED = "requiredDuringSchedulingIgnoredDuringExecution"
DO_NOT_SCHEDULE = "DoNotSchedule"
# The platform marks its own add-ons with this label, which a later step reads.
ADDON_MODE = "addonmanager.kubernetes.io/mode"
# A pod in either phase has ended and holds no resources.
FINISHED = ("Succeeded", "Failed")
# An init container that restarts Always is a sidecar: it runs beside the containers for the pod's whole life.
SIDECAR_POLICY = "Always"
# The disk tier sits under skuname or its documented alias storageaccounttype, in any case.
TIER_KEYS = ("skuname", "storageaccounttype")
# An in-tree volume type, and the CSI driver that serves it since the CSI migration.
IN_TREE_DRIVERS = (("azureDisk", "disk.csi.azure.com"), ("awsElasticBlockStore", "ebs.csi.aws.com"))
# The labels that tie a volume to a zone or a region, and the node label that each one is matched with.
TOPOLOGY_LABELS = {
    "topology.kubernetes.io/zone": "topology.kubernetes.io/zone",
    "topology.kubernetes.io/region": "topology.kubernetes.io/region",
    "failure-domain.beta.kubernetes.io/zone": "topology.kubernetes.io/zone",
    "failure-domain.beta.kubernetes.io/region": "topology.kubernetes.io/region",
}
# Between the zones of a volume label that names several.
ZONES_SEPARATOR = "__"
# The label that names the tool that manages an object.
MANAGED_BY = "app.kubernetes.io/managed-by"
# Argo CD, Flux, Helm and kubectl apply each leave one of these on what they write from a file.
TOOL_LABELS = ("argocd.argoproj.io/instance", "kustomize.toolkit.fluxcd.io/name", "helm.toolkit.fluxcd.io/name")
TOOL_ANNOTATIONS = (
    "argocd.argoproj.io/tracking-id",
    "meta.helm.sh/release-name",
    "kubectl.kubernetes.io/last-applied-configuration",
)
# The fields a writer set last are named with f: before each key.
WRITTEN_SPEC = "f:spec"
WRITTEN_MINIMUM = "f:minReplicas"
# An autoscaler that gives no minimum keeps at least one copy.
DEFAULT_MINIMUM = 1
# The policy of an autoscaler told never to scale down.
DISABLED = "Disabled"
# The conditions of a Job that has ended, and what says that one holds.
COMPLETE = "Complete"
ENDED = (COMPLETE, "Failed")
HOLDS = "True"
# Fargate writes the size it gave a pod in this annotation.
PROVISIONED = "CapacityProvisioned"


@dataclass(frozen=True)
class Whole:
    """Keep the value as it is."""


@dataclass(frozen=True)
class Present:
    """Keep only that the value is there, as true."""


@dataclass(frozen=True)
class Fields:
    """Keep only these keys of an object, each by its own rule; a key left out or null stays out."""

    rules: Mapping[str, "Rule"]


@dataclass(frozen=True)
class Each:
    """Keep each item of a list by one rule; with where, only the items with one of its fields set and not false."""

    item: "Rule"
    where: Tuple[str, ...] = ()


@dataclass(frozen=True)
class FoldedKeys:
    """Keep only the keys of an object that, with ASCII case ignored, are one of names; their values stay whole."""

    names: Tuple[str, ...]


@dataclass(frozen=True)
class PodLabels:
    """A pod's labels: kept whole in a page, then narrowed to the keys a placement term uses."""


Rule = Union[Whole, Present, Fields, Each, FoldedKeys, PodLabels]
WHOLE = Whole()
PRESENT = Present()


def dig(value: Json, path: Sequence[str]) -> Json:
    """Give the value at path inside nested objects, or None where a step is missing."""
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def jq_path(path: Sequence[str]) -> str:
    """Write path as a jq path, such as .status.phase."""
    return "." + ".".join(path)


@dataclass(frozen=True)
class Without:
    """An item passes unless the value at path is one of values."""

    path: Tuple[str, ...]
    values: Tuple[str, ...]

    def passes(self, item: Json) -> bool:
        """Tell whether item passes."""
        return dig(item, self.path) not in self.values

    def jq(self) -> str:
        """Write the same test in jq."""
        return " and ".join(f'{jq_path(self.path)} != "{value}"' for value in self.values)


@dataclass(frozen=True)
class NonEmpty:
    """An item passes when the list at path holds something."""

    path: Tuple[str, ...]

    def passes(self, item: Json) -> bool:
        """Tell whether item passes."""
        return bool(dig(item, self.path))

    def jq(self) -> str:
        """Write the same test in jq."""
        return f"({jq_path(self.path)} // []) | length > 0"


ItemTest = Union[Without, NonEmpty]


@dataclass(frozen=True)
class Kind:
    """One kind the run lists: its name, kubectl resource and API path, its items' kind, rule, test and option."""

    name: str
    resource: str
    path: str
    item_kind: str
    item: Rule
    # The test an item must pass, after its rule, to be kept; None keeps every item.
    test: Optional[ItemTest] = None
    # What kubectl get needs to give every field the rule keeps: on its own it leaves the managed fields out.
    option: str = ""

    @property
    def versioned(self) -> str:
        """Name the resource in its path's version for kubectl get, which else takes the one the cluster prefers."""
        *_, group, version, resource = self.path.split("/")
        return self.resource if group == "api" else f"{resource}.{version}.{group}"

    @property
    def list_kind(self) -> str:
        """Name the kind of a list of these items, such as PodList."""
        return f"{self.item_kind}List"


# Only the controller owner reference is read: the one object that recreates the pod or owns the object.
OWNERS = Each(Fields({"kind": WHOLE, "name": WHOLE, "controller": WHOLE}), where=("controller",))
RESOURCE_LISTS = Fields({"requests": WHOLE, "limits": WHOLE})
HOST_PORTS = Each(Fields({"hostPort": WHOLE, "protocol": WHOLE}), where=("hostPort",))
AFFINITY_TERM = Fields(
    {
        key: WHOLE
        for key in (
            "labelSelector",
            "namespaces",
            "namespaceSelector",
            "topologyKey",
            "matchLabelKeys",
            "mismatchLabelKeys",
        )
    }
)
# Of a container's status, how often it has restarted, and why it waits to run; what it said when it ended is not kept.
STATUSES = Each(Fields({"restartCount": WHOLE, "state": Fields({"waiting": Fields({"reason": WHOLE})})}))
NODE = Fields(
    {
        "metadata": Fields({"name": WHOLE, "labels": WHOLE, "creationTimestamp": WHOLE}),
        "spec": Fields({"providerID": WHOLE, "taints": Each(Fields({"key": WHOLE, "value": WHOLE, "effect": WHOLE}))}),
        "status": Fields({"capacity": WHOLE, "allocatable": WHOLE, "nodeInfo": Fields({"kubeletVersion": WHOLE})}),
    }
)
POD = Fields(
    {
        "metadata": Fields(
            {
                "name": WHOLE,
                "namespace": WHOLE,
                "ownerReferences": OWNERS,
                "labels": PodLabels(),
                "annotations": Fields({PROVISIONED: WHOLE}),
            }
        ),
        "spec": Fields(
            {
                "nodeName": WHOLE,
                "overhead": WHOLE,
                "resources": RESOURCE_LISTS,
                "containers": Each(Fields({"name": WHOLE, "resources": RESOURCE_LISTS, "ports": HOST_PORTS})),
                "initContainers": Each(
                    Fields({"name": WHOLE, "resources": RESOURCE_LISTS, "ports": HOST_PORTS, "restartPolicy": WHOLE})
                ),
                "nodeSelector": WHOLE,
                "affinity": Fields(
                    {
                        "nodeAffinity": Fields({REQUIRED: WHOLE}),
                        "podAffinity": Fields({REQUIRED: Each(AFFINITY_TERM)}),
                        "podAntiAffinity": Fields({REQUIRED: Each(AFFINITY_TERM)}),
                    }
                ),
                "tolerations": WHOLE,
                "topologySpreadConstraints": WHOLE,
                # Of an ephemeral volume, only whether it is there: its claim is named after its pod and itself.
                "volumes": Each(
                    Fields(
                        {"name": WHOLE, "persistentVolumeClaim": Fields({"claimName": WHOLE}), "ephemeral": Fields({})}
                    ),
                    where=("persistentVolumeClaim", "ephemeral"),
                ),
                # Of a device claim, only whether it is there.
                "resourceClaims": Each(Fields({})),
            }
        ),
        "status": Fields(
            {"phase": WHOLE, "startTime": WHOLE, "containerStatuses": STATUSES, "initContainerStatuses": STATUSES}
        ),
    }
)
OWNED_METADATA = Fields({"name": WHOLE, "namespace": WHOLE, "ownerReferences": OWNERS})
OWNED = Fields({"metadata": OWNED_METADATA})
JOB = Fields(
    {
        "metadata": OWNED_METADATA,
        "status": Fields(
            {
                "startTime": WHOLE,
                "conditions": Each(Fields({"type": WHOLE, "status": WHOLE, "lastTransitionTime": WHOLE})),
            }
        ),
    }
)
CRON_JOB = Fields(
    {
        "metadata": Fields({"name": WHOLE, "namespace": WHOLE}),
        "spec": Fields({"schedule": WHOLE, "suspend": WHOLE}),
    }
)
NAMESPACE = Fields({"metadata": Fields({"name": WHOLE, "labels": WHOLE})})
CLAIM = Fields({"metadata": Fields({"name": WHOLE, "namespace": WHOLE}), "spec": Fields({"volumeName": WHOLE})})
VOLUME = Fields(
    {
        "metadata": Fields({"name": WHOLE, "labels": Fields({key: WHOLE for key in TOPOLOGY_LABELS})}),
        "spec": Fields(
            {
                "nodeAffinity": Fields({"required": WHOLE}),
                "csi": Fields({"driver": WHOLE, "volumeHandle": WHOLE, "volumeAttributes": FoldedKeys(TIER_KEYS)}),
                # An in-tree disk's type names its driver.
                "azureDisk": Fields({}),
                "awsElasticBlockStore": Fields({"volumeID": WHOLE}),
            }
        ),
    }
)
CSI_NODE = Fields(
    {
        "metadata": Fields({"name": WHOLE}),
        "spec": Fields({"drivers": Each(Fields({"name": WHOLE, "allocatable": Fields({"count": WHOLE})}))}),
    }
)
LIMIT_RANGE = Fields(
    {
        "metadata": Fields({"namespace": WHOLE}),
        "spec": Fields(
            {"limits": Each(Fields({"type": WHOLE, "min": WHOLE, "max": WHOLE, "maxLimitRequestRatio": WHOLE}))}
        ),
    }
)
AUTOSCALER = Fields(
    {
        "metadata": Fields(
            {
                "namespace": WHOLE,
                "labels": Fields({MANAGED_BY: WHOLE, **{key: PRESENT for key in TOOL_LABELS}}),
                "annotations": Fields({key: PRESENT for key in TOOL_ANNOTATIONS}),
                # Only how many it has.
                "ownerReferences": Each(Fields({})),
                "managedFields": Each(
                    Fields(
                        {
                            "manager": WHOLE,
                            "operation": WHOLE,
                            "fieldsV1": Fields({WRITTEN_SPEC: Fields({WRITTEN_MINIMUM: PRESENT})}),
                        }
                    )
                ),
            }
        ),
        "spec": Fields(
            {
                "scaleTargetRef": Fields({"kind": WHOLE, "name": WHOLE}),
                "minReplicas": WHOLE,
                "metrics": Each(Fields({"type": WHOLE})),
                "behavior": Fields({"scaleDown": Fields({"selectPolicy": WHOLE})}),
            }
        ),
    }
)


NODES = Kind("nodes", "nodes", "/api/v1/nodes", "Node", NODE)
PODS = Kind("pods", "pods", "/api/v1/pods", "Pod", POD, Without(("status", "phase"), FINISHED))
# A ReplicaSet or Job with no controller leads nowhere above itself, so only those with one are kept.
REPLICASETS = Kind(
    "replicasets",
    "replicasets.apps",
    "/apis/apps/v1/replicasets",
    "ReplicaSet",
    OWNED,
    NonEmpty(("metadata", "ownerReferences")),
)
JOBS = Kind("jobs", "jobs.batch", "/apis/batch/v1/jobs", "Job", JOB, NonEmpty(("metadata", "ownerReferences")))
CLAIMS = Kind(
    "persistentvolumeclaims",
    "persistentvolumeclaims",
    "/api/v1/persistentvolumeclaims",
    "PersistentVolumeClaim",
    CLAIM,
)
VOLUMES = Kind("persistentvolumes", "persistentvolumes", "/api/v1/persistentvolumes", "PersistentVolume", VOLUME)
CSI_NODES = Kind("csinodes", "csinodes.storage.k8s.io", "/apis/storage.k8s.io/v1/csinodes", "CSINode", CSI_NODE)
LIMIT_RANGES = Kind("limitranges", "limitranges", "/api/v1/limitranges", "LimitRange", LIMIT_RANGE)
# A cluster is read only with every one of these: pods are placed against all of its nodes and pods.
KINDS = (NODES, PODS, REPLICASETS, JOBS)
AUTOSCALERS = Kind(
    "horizontalpodautoscalers",
    "horizontalpodautoscalers.autoscaling",
    "/apis/autoscaling/v2/horizontalpodautoscalers",
    "HorizontalPodAutoscaler",
    AUTOSCALER,
    option="--show-managed-fields",
)
CRON_JOBS = Kind("cronjobs", "cronjobs.batch", "/apis/batch/v1/cronjobs", "CronJob", CRON_JOB)
NAMESPACES = Kind("namespaces", "namespaces", "/api/v1/namespaces", "Namespace", NAMESPACE)
# A cluster where one of these can't be read is read without it, and only what needs it is left out of the saving.
OPTIONAL_KINDS = (CLAIMS, VOLUMES, CSI_NODES, LIMIT_RANGES, AUTOSCALERS, CRON_JOBS, NAMESPACES)


# ---------------------------------------------------------------- keeping the allowed fields


def slim(value: Json, rule: Rule, path: str) -> Json:
    """Keep only the parts of value that rule allows; a value of another shape than rule expects is unexpected."""
    if isinstance(rule, (Whole, PodLabels)):
        return value
    if isinstance(rule, Present):
        return True
    if isinstance(rule, Each):
        items = enumerate(_items(value, path))
        return [slim(item, rule.item, f"{path}[{n}]") for n, item in items if _kept(item, rule.where, f"{path}[{n}]")]
    if isinstance(rule, FoldedKeys):
        return {key: item for key, item in _fields(value, path).items() if key.translate(ASCII_DOWNCASE) in rule.names}
    fields = _fields(value, path)
    return {
        key: slim(fields[key], child, f"{path}.{key}")
        for key, child in rule.rules.items()
        if fields.get(key) is not None
    }


def _fields(value: Json, path: str) -> Dict[str, Json]:
    """Give value as an object, or raise UnexpectedResponse naming path."""
    if not isinstance(value, dict):
        raise UnexpectedResponse(f"unexpected answer: {path} is not an object")
    return value


def _items(value: Json, path: str) -> List[Json]:
    """Give value as a list, or raise UnexpectedResponse naming path."""
    if not isinstance(value, list):
        raise UnexpectedResponse(f"unexpected answer: {path} is not a list")
    return value


def _kept(item: Json, where: Sequence[str], path: str) -> bool:
    """Tell whether a list item is kept: always without where, else when one of its fields is set and not false."""
    if not where:
        return True
    found = _fields(item, path)
    # jq's test: anything but null and false passes, 0 included.
    return any(found.get(key) is not None and found[key] is not False for key in where)


@dataclass(frozen=True)
class Page:
    """One page of a list, slimmed: the items kept, and the token for the next page (None on the last)."""

    items: List[Json]
    token: Optional[str]


def slim_page(document: Json, kind: Kind) -> Page:
    """Keep of one page of kind's list the allowed fields of the items that pass kind's test, and the next token."""
    page = Record(document, kind.resource)
    found = page.text("kind")
    if found != kind.list_kind:
        raise UnexpectedResponse(f"unexpected answer: kubectl gave a {found} for {kind.resource}")
    metadata = page.optional_record("metadata")
    token = None if metadata is None else metadata.optional_text("continue")
    raw = _items(_fields(document, kind.resource).get("items"), f"{kind.resource}.items")
    items = [slim(item, kind.item, f"{kind.resource}[{index}]") for index, item in enumerate(raw)]
    return Page([item for item in items if kind.test is None or kind.test.passes(item)], token or None)


# ---------------------------------------------------------------- the same rules in jq, for the command-invoke read

# k keeps one key by a filter when it is set; e keeps the list items with one of where's fields set; sk names a label
# selector's keys.
JQ_HELPERS = (
    "def k(n; f): n as $n | if .[$n] != null then {($n): (.[$n] | f)} else {} end; "
    "def e(w; f): map(select(any(.[w]; .)) | f); "
    "def sk: ((.matchLabels // {}) | keys) + [(.matchExpressions // [])[] | .key];"
)
# The label keys a required placement term of any pod in $p uses, and the add-on manager's mode, as a set.
LABEL_KEYS_JQ = (
    "[$p[] | .spec | ((.topologySpreadConstraints // [])[] "
    f'| select(.whenUnsatisfiable == "{DO_NOT_SCHEDULE}") '
    "| (((.labelSelector // {}) | sk) + (.matchLabelKeys // []))[]), "
    f"(((.affinity.podAffinity.{REQUIRED} // []) + (.affinity.podAntiAffinity.{REQUIRED} // []))[] "
    "| (((.labelSelector // {}) | sk) + (.matchLabelKeys // []) + (.mismatchLabelKeys // []))[])] "
    f'+ ["{ADDON_MODE}"] | map({{(.): true}}) | add'
)
NARROW_LABELS_JQ = "if .metadata.labels != null then .metadata.labels |= with_entries(select($keep[.key])) else . end"


def jq(rule: Rule) -> str:
    """Write rule as a jq filter that keeps what slim keeps."""
    if isinstance(rule, (Whole, PodLabels)):
        return "."
    if isinstance(rule, Present):
        return "true"
    if isinstance(rule, Each):
        where = ", ".join(f'"{key}"' for key in rule.where)
        return f"e({where}; {jq(rule.item)})" if where else f"map({jq(rule.item)})"
    if isinstance(rule, FoldedKeys):
        names = " or ".join(f'. == "{name}"' for name in rule.names)
        return f"with_entries(select(.key | ascii_downcase | {names}))"
    if not rule.rules:
        return "{}"
    return "(" + " + ".join(f'k("{key}"; {jq(child)})' for key, child in rule.rules.items()) + ")"


def jq_filter(kind: Kind) -> str:
    """Write the jq program that turns kubectl get's answer for kind into what slim_page keeps, pod labels narrowed.

    The pods' labels are narrowed inside the cluster, as with_kept_labels narrows them, so the answer stays small.
    """
    test = "" if kind.test is None else f" | select({kind.test.jq()})"
    items = f"[.items[] | {jq(kind.item)}{test}]"
    if kind is not PODS:
        return f"{JQ_HELPERS} {items}"
    return f"{JQ_HELPERS} {items} as $p | ({LABEL_KEYS_JQ}) as $keep | [$p[] | {NARROW_LABELS_JQ}]"


# ---------------------------------------------------------------- the typed objects, read from what was kept


@dataclass(frozen=True)
class Taint:
    """A node taint."""

    key: str
    value: Optional[str]
    effect: str


@dataclass(frozen=True)
class Node:
    """A node: its labels and taints, its capacity and allocatable in scheduler units, and when it was made."""

    name: str
    labels: Mapping[str, str]
    taints: Tuple[Taint, ...]
    # spec.providerID, which a machine of a cloud carries.
    provider_id: Optional[str]
    capacity: Mapping[str, int]
    allocatable: Mapping[str, int]
    kubelet_version: Optional[str]
    # In UTC.
    created: Optional[datetime] = None


@dataclass(frozen=True)
class OwnerRef:
    """An owner, by kind and name, in its object's namespace."""

    kind: str
    name: str


@dataclass(frozen=True)
class HostPort:
    """A port a container takes on its node."""

    port: int
    protocol: str


@dataclass(frozen=True)
class Container:
    """A container's requests and limits as the API server stores them, in scheduler units, and its host ports."""

    name: str
    requests: Mapping[str, int]
    limits: Mapping[str, int]
    host_ports: Tuple[HostPort, ...]


@dataclass(frozen=True)
class InitContainer:
    """An init container's requests, limits and host ports, as a container's, and whether it is a sidecar."""

    name: str
    requests: Mapping[str, int]
    limits: Mapping[str, int]
    host_ports: Tuple[HostPort, ...]
    sidecar: bool


@dataclass(frozen=True)
class Requirement:
    """One requirement of a selector: a key, an operator and the values it compares with."""

    key: str
    operator: str
    values: Tuple[str, ...]


@dataclass(frozen=True)
class LabelSelector:
    """A label selector: labels that must match, and requirements."""

    match_labels: Mapping[str, str]
    match_expressions: Tuple[Requirement, ...]


@dataclass(frozen=True)
class NodeSelectorTerm:
    """One term of a required node affinity; a node must meet every requirement of one term."""

    match_expressions: Tuple[Requirement, ...]
    match_fields: Tuple[Requirement, ...]


@dataclass(frozen=True)
class AffinityTerm:
    """One required pod affinity or anti-affinity term."""

    # None selects no pods.
    label_selector: Optional[LabelSelector]
    namespaces: Tuple[str, ...]
    # None means the term's namespaces alone; an empty selector means every namespace.
    namespace_selector: Optional[LabelSelector]
    topology_key: str
    match_label_keys: Tuple[str, ...]
    mismatch_label_keys: Tuple[str, ...]


@dataclass(frozen=True)
class Toleration:
    """A toleration; each part left out means what the API documents for it."""

    key: Optional[str]
    operator: Optional[str]
    value: Optional[str]
    effect: Optional[str]


@dataclass(frozen=True)
class SpreadConstraint:
    """A topology spread constraint."""

    max_skew: int
    topology_key: str
    when_unsatisfiable: str
    label_selector: Optional[LabelSelector]
    min_domains: Optional[int]
    node_affinity_policy: Optional[str]
    node_taints_policy: Optional[str]
    match_label_keys: Tuple[str, ...]


@dataclass(frozen=True)
class Waiting:
    """A container or init container that waits to run: Kubernetes' word for why, and how often it has restarted."""

    reason: str
    restarts: int


@dataclass(frozen=True)
class Pod:
    """A pod that has not ended: where it runs, what it asks for, what limits where it may run, and how it does."""

    namespace: str
    name: str
    # The controller owner reference; None for a pod nothing recreates.
    controller: Optional[OwnerRef]
    # None for a pod not placed yet.
    node: Optional[str]
    # Only the labels whose keys a required placement term uses, and the add-on manager's mode.
    labels: Mapping[str, str]
    overhead: Mapping[str, int]
    # The pod-level resources; None when the pod sets none.
    requests: Optional[Mapping[str, int]]
    limits: Optional[Mapping[str, int]]
    containers: Tuple[Container, ...]
    init_containers: Tuple[InitContainer, ...]
    node_selector: Mapping[str, str]
    # The terms of the required node affinity, one of which a node must meet; None when the pod has none.
    node_affinity: Optional[Tuple[NodeSelectorTerm, ...]]
    affinity: Tuple[AffinityTerm, ...]
    anti_affinity: Tuple[AffinityTerm, ...]
    tolerations: Tuple[Toleration, ...]
    spread: Tuple[SpreadConstraint, ...]
    # The names of the claims its volumes use.
    claims: Tuple[str, ...]
    # It claims a device, such as a GPU, by a resource claim.
    device_claims: bool
    # When its node took it on, in UTC; None for a pod no node has.
    started: Optional[datetime]
    waiting: Tuple[Waiting, ...]
    # The size Fargate gave it, such as 0.25vCPU 0.5GB; "" for a pod that isn't on Fargate.
    provisioned: str

    @property
    def static(self) -> bool:
        """Tell whether the pod is a static pod: its controller is a node, as a mirror pod's is."""
        return self.controller is not None and self.controller.kind == "Node"


@dataclass(frozen=True)
class Owned:
    """A ReplicaSet or Job and its controller, which lead from a pod to its workload."""

    kind: str
    namespace: str
    name: str
    controller: OwnerRef


@dataclass(frozen=True)
class CronJob:
    """A CronJob: when it runs, unless it is suspended."""

    namespace: str
    name: str
    schedule: str
    suspended: bool


@dataclass(frozen=True)
class Namespace:
    """A namespace, by its name and its labels."""

    name: str
    labels: Mapping[str, str]


@dataclass(frozen=True)
class Run:
    """A Job that a CronJob made: when it started and when it ended, in UTC."""

    namespace: str
    # The CronJob's.
    name: str
    started: datetime
    # None for one that hasn't ended.
    ended: Optional[datetime]
    # It did all its work, which one that failed or hasn't ended didn't.
    completed: bool


@dataclass(frozen=True)
class PersistentVolumeClaim:
    """A claim and the volume bound to it."""

    namespace: str
    name: str
    # None for a claim not bound yet.
    volume_name: Optional[str]


@dataclass(frozen=True)
class PersistentVolume:
    """A volume: its CSI driver, its disk tier and the nodes it can reach."""

    name: str
    # The CSI driver, or for an in-tree disk the driver that serves its type; None for any other volume.
    driver: Optional[str]
    # The disk tier, such as Premium_LRS; None when the volume names none.
    tier: Optional[str]
    # The terms of its required node affinity and of its zone and region labels, one of which a node must meet; None
    # when it has neither.
    node_affinity: Optional[Tuple[NodeSelectorTerm, ...]]
    # An in-tree disk (azureDisk, awsElasticBlockStore), which names no tier.
    in_tree: bool
    # The id of its EBS volume, or what its CSI driver calls it, less what comes before the last slash; "" for another.
    handle: str


@dataclass(frozen=True)
class CsiNode:
    """The CSI drivers on a node, and how many volumes each can attach there; None where a driver gives no limit."""

    name: str
    drivers: Mapping[str, Optional[int]]


@dataclass(frozen=True)
class LimitItem:
    """One limit of a LimitRange, for a Container, a Pod or a PersistentVolumeClaim."""

    type: str
    min: Mapping[str, int]
    max: Mapping[str, int]
    max_ratio: Mapping[str, Fraction]


@dataclass(frozen=True)
class LimitRange:
    """A namespace's LimitRange."""

    namespace: str
    limits: Tuple[LimitItem, ...]


@dataclass(frozen=True)
class Writer:
    """A program that wrote an autoscaler, as the API server's managed fields record it."""

    # "" for a program that gave no name.
    name: str
    # Apply for a whole object from a file, else Update.
    operation: str
    # The minimum is as this program wrote it.
    minimum: bool


@dataclass(frozen=True)
class Autoscaler:
    """A HorizontalPodAutoscaler: the object it scales, its minimum, and what shows who sets that."""

    namespace: str
    kind: str
    name: str
    # The fewest copies it keeps.
    minimum: int
    # The tool its label says manages it; "" without one.
    managed_by: str
    # A label or an annotation of Argo CD, Flux, Helm or kubectl apply is there.
    marked: bool
    owned: bool
    # Empty when the API server's record of its writers was cleared.
    writers: Tuple[Writer, ...]
    # The types of its metrics, such as Resource.
    metrics: Tuple[str, ...]
    scales_down: bool


# The API leaves an empty map or list out of an object, so one that is missing is empty.


def _texts(record: Optional[Record], key: str) -> Dict[str, str]:
    """Read an object of texts, such as labels."""
    found = None if record is None else record.optional_text_map(key)
    return {} if found is None else found


def _text(record: Optional[Record], key: str) -> str:
    """Read a text; "" when there is none."""
    found = None if record is None else record.optional_text(key)
    return "" if found is None else found


def _present(record: Optional[Record], *keys: str) -> bool:
    """Tell whether an object has one of keys, of those Present kept."""
    return record is not None and any(record.optional_flag(key) for key in keys)


def _records(record: Optional[Record], key: str) -> List[Record]:
    """Read a list of objects."""
    return [] if record is None else record.any_records(key)


def _strings(record: Record, key: str) -> Tuple[str, ...]:
    """Read a list of texts."""
    found = record.optional_texts(key)
    return () if found is None else tuple(found)


def _resources(record: Optional[Record], key: str) -> Dict[str, int]:
    """Read a resource list, such as requests, in scheduler units."""
    return resources(_texts(record, key))


def read_node(record: Record) -> Node:
    """Read one node, as slim kept it; a node that has not registered fully gives less of its status."""
    metadata, spec, status = record.record("metadata"), record.optional_record("spec"), record.optional_record("status")
    info = None if status is None else status.optional_record("nodeInfo")
    version = None if info is None else info.optional_text("kubeletVersion")
    return Node(
        name=metadata.text("name"),
        labels=_texts(metadata, "labels"),
        taints=tuple(
            Taint(item.text("key"), item.optional_text("value"), item.text("effect"))
            for item in _records(spec, "taints")
        ),
        provider_id=None if spec is None else spec.optional_text("providerID"),
        capacity=_resources(status, "capacity"),
        allocatable=_resources(status, "allocatable"),
        kubelet_version=version,
        created=utc_time(_text(metadata, "creationTimestamp")),
    )


def _requirement(record: Record) -> Requirement:
    """Read one requirement of a selector."""
    return Requirement(record.text("key"), record.text("operator"), _strings(record, "values"))


def _selector(record: Optional[Record]) -> Optional[LabelSelector]:
    """Read a label selector."""
    if record is None:
        return None
    expressions = tuple(_requirement(item) for item in _records(record, "matchExpressions"))
    return LabelSelector(_texts(record, "matchLabels"), expressions)


def _node_terms(record: Optional[Record]) -> Optional[Tuple[NodeSelectorTerm, ...]]:
    """Read the terms of a required node selector."""
    if record is None:
        return None
    return tuple(
        NodeSelectorTerm(
            tuple(_requirement(item) for item in _records(term, "matchExpressions")),
            tuple(_requirement(item) for item in _records(term, "matchFields")),
        )
        for term in record.records("nodeSelectorTerms")
    )


def _affinity_terms(affinity: Optional[Record], kind: str) -> Tuple[AffinityTerm, ...]:
    """Read the required terms of a pod's podAffinity or podAntiAffinity."""
    group = None if affinity is None else affinity.optional_record(kind)
    return tuple(
        AffinityTerm(
            label_selector=_selector(term.optional_record("labelSelector")),
            namespaces=_strings(term, "namespaces"),
            namespace_selector=_selector(term.optional_record("namespaceSelector")),
            topology_key=term.text("topologyKey"),
            match_label_keys=_strings(term, "matchLabelKeys"),
            mismatch_label_keys=_strings(term, "mismatchLabelKeys"),
        )
        for term in _records(group, REQUIRED)
    )


def _spread(record: Record) -> SpreadConstraint:
    """Read one topology spread constraint."""
    return SpreadConstraint(
        max_skew=record.integer("maxSkew"),
        topology_key=record.text("topologyKey"),
        when_unsatisfiable=record.text("whenUnsatisfiable"),
        label_selector=_selector(record.optional_record("labelSelector")),
        min_domains=record.optional_integer("minDomains"),
        node_affinity_policy=record.optional_text("nodeAffinityPolicy"),
        node_taints_policy=record.optional_text("nodeTaintsPolicy"),
        match_label_keys=_strings(record, "matchLabelKeys"),
    )


def _host_ports(record: Record) -> Tuple[HostPort, ...]:
    """Read the host ports of one container or init container."""
    return tuple(HostPort(port.integer("hostPort"), port.text("protocol")) for port in _records(record, "ports"))


def _container(record: Record) -> Container:
    """Read one container: its requests as stored, never taken from its limits."""
    lists = record.optional_record("resources")
    return Container(
        name=record.text("name"),
        requests=_resources(lists, "requests"),
        limits=_resources(lists, "limits"),
        host_ports=_host_ports(record),
    )


def _init_container(record: Record) -> InitContainer:
    """Read one init container."""
    lists = record.optional_record("resources")
    return InitContainer(
        name=record.text("name"),
        requests=_resources(lists, "requests"),
        limits=_resources(lists, "limits"),
        host_ports=_host_ports(record),
        sidecar=record.optional_text("restartPolicy") == SIDECAR_POLICY,
    )


def _controller(record: Record) -> Optional[OwnerRef]:
    """Read an object's controller, the only owner reference slim keeps."""
    owners = _records(record, "ownerReferences")
    return OwnerRef(owners[0].text("kind"), owners[0].text("name")) if owners else None


def _claim(record: Record, pod: str) -> str:
    """Name the claim that one of a pod's volumes uses; Kubernetes makes an ephemeral volume's, and names it so."""
    claim = record.optional_record("persistentVolumeClaim")
    return f"{pod}-{record.text('name')}" if claim is None else claim.text("claimName")


def _waiting(status: Optional[Record]) -> Iterator[Waiting]:
    """Read the containers and init containers of a pod that wait to run."""
    for each in (*_records(status, "initContainerStatuses"), *_records(status, "containerStatuses")):
        state = each.optional_record("state")
        waits = None if state is None else state.optional_record("waiting")
        if waits is not None:
            yield Waiting(_text(waits, "reason"), each.integer("restartCount"))


def read_pod(record: Record) -> Pod:
    """Read one pod, as slim kept it."""
    metadata, spec, status = record.record("metadata"), record.record("spec"), record.optional_record("status")
    affinity = spec.optional_record("affinity")
    node_affinity = None if affinity is None else affinity.optional_record("nodeAffinity")
    pod_lists = spec.optional_record("resources")
    return Pod(
        namespace=metadata.text("namespace"),
        name=metadata.text("name"),
        controller=_controller(metadata),
        node=spec.optional_text("nodeName"),
        labels=_texts(metadata, "labels"),
        overhead=_resources(spec, "overhead"),
        requests=None if pod_lists is None else _resources(pod_lists, "requests"),
        limits=None if pod_lists is None else _resources(pod_lists, "limits"),
        containers=tuple(_container(item) for item in spec.records("containers")),
        init_containers=tuple(_init_container(item) for item in _records(spec, "initContainers")),
        node_selector=_texts(spec, "nodeSelector"),
        node_affinity=_node_terms(None if node_affinity is None else node_affinity.optional_record(REQUIRED)),
        affinity=_affinity_terms(affinity, "podAffinity"),
        anti_affinity=_affinity_terms(affinity, "podAntiAffinity"),
        tolerations=tuple(
            Toleration(
                item.optional_text("key"),
                item.optional_text("operator"),
                item.optional_text("value"),
                item.optional_text("effect"),
            )
            for item in _records(spec, "tolerations")
        ),
        spread=tuple(_spread(item) for item in _records(spec, "topologySpreadConstraints")),
        claims=tuple(_claim(item, metadata.text("name")) for item in _records(spec, "volumes")),
        device_claims=bool(_records(spec, "resourceClaims")),
        started=utc_time(_text(status, "startTime")),
        waiting=tuple(_waiting(status)),
        provisioned=_text(metadata.optional_record("annotations"), PROVISIONED),
    )


def read_owned(record: Record, kind: str) -> Owned:
    """Read one ReplicaSet or Job, as slim kept it; its kind's test kept only those with a controller."""
    metadata = record.record("metadata")
    owner = metadata.records("ownerReferences")[0]
    return Owned(
        kind, metadata.text("namespace"), metadata.text("name"), OwnerRef(owner.text("kind"), owner.text("name"))
    )


def read_run(record: Record) -> Optional[Run]:
    """Read one Job as a CronJob's run; None for one that another controller made, or that hasn't started."""
    metadata, status = record.record("metadata"), record.optional_record("status")
    owner, started = metadata.records("ownerReferences")[0], utc_time(_text(status, "startTime"))
    if owner.text("kind") != CRON_JOBS.item_kind or started is None:
        return None
    ends = {
        each.text("type"): utc_time(_text(each, "lastTransitionTime"))
        for each in _records(status, "conditions")
        if each.text("type") in ENDED and each.text("status") == HOLDS
    }
    ended, completed = next(iter(ends.values()), None), ends.get(COMPLETE) is not None
    return Run(metadata.text("namespace"), owner.text("name"), started, ended, completed)


def read_cron_job(record: Record) -> CronJob:
    """Read one CronJob."""
    metadata, spec = record.record("metadata"), record.record("spec")
    suspended = bool(spec.optional_flag("suspend"))
    return CronJob(metadata.text("namespace"), metadata.text("name"), spec.text("schedule"), suspended)


def read_namespace(record: Record) -> Namespace:
    """Read one namespace."""
    metadata = record.record("metadata")
    return Namespace(metadata.text("name"), _texts(metadata, "labels"))


def read_claim(record: Record) -> PersistentVolumeClaim:
    """Read one claim."""
    metadata, spec = record.record("metadata"), record.optional_record("spec")
    return PersistentVolumeClaim(
        metadata.text("namespace"), metadata.text("name"), None if spec is None else spec.optional_text("volumeName")
    )


def _labelled(labels: Mapping[str, str]) -> Tuple[Requirement, ...]:
    """Read a volume's zone and region labels as what a node's must be; one with an empty part is no rule."""
    named = ((TOPOLOGY_LABELS[key], tuple(value.split(ZONES_SEPARATOR))) for key, value in labels.items())
    return tuple(Requirement(key, "In", values) for key, values in named if all(values))


def _reach(
    terms: Optional[Tuple[NodeSelectorTerm, ...]], labelled: Tuple[Requirement, ...]
) -> Optional[Tuple[NodeSelectorTerm, ...]]:
    """Give the terms that say which nodes a volume reaches: its node affinity, and its zone and region labels.

    A node that names no zone and no region is held to the node affinity alone, as the scheduler decides.
    """
    if not labelled:
        return terms
    unlabelled = tuple(Requirement(key, "DoesNotExist", ()) for key in TOPOLOGY_LABELS)
    own = (NodeSelectorTerm((), ()),) if terms is None else terms
    return tuple(
        NodeSelectorTerm((*term.match_expressions, *added), term.match_fields)
        for term in own
        # An empty term of a node affinity matches no node.
        if terms is None or term.match_expressions or term.match_fields
        for added in (labelled, unlabelled)
    )


def read_volume(record: Record) -> PersistentVolume:
    """Read one volume, as slim kept it: its attributes hold only the tier keys."""
    metadata, spec = record.record("metadata"), record.record("spec")
    csi = spec.optional_record("csi")
    in_tree = next((driver for key, driver in IN_TREE_DRIVERS if spec.optional_record(key) is not None), None)
    ebs = spec.optional_record("awsElasticBlockStore")
    named = csi.optional_text("volumeHandle") if csi is not None else ebs and ebs.optional_text("volumeID")
    tiers = set(_texts(csi, "volumeAttributes").values())
    affinity = spec.optional_record("nodeAffinity")
    return PersistentVolume(
        name=metadata.text("name"),
        driver=in_tree if csi is None else csi.text("driver"),
        # Two different tiers under the two keys name no one tier.
        tier=tiers.pop() if len(tiers) == 1 else None,
        node_affinity=_reach(
            _node_terms(None if affinity is None else affinity.optional_record("required")),
            _labelled(_texts(metadata, "labels")),
        ),
        in_tree=csi is None and in_tree is not None,
        handle=(named or "").rsplit("/", 1)[-1],
    )


def read_csi_node(record: Record) -> CsiNode:
    """Read one CSINode."""
    drivers = _records(record.optional_record("spec"), "drivers")
    return CsiNode(
        record.record("metadata").text("name"),
        {driver.text("name"): _count(driver.optional_record("allocatable")) for driver in drivers},
    )


def _count(allocatable: Optional[Record]) -> Optional[int]:
    """Read how many volumes a driver can attach on a node; None when it gives no limit."""
    return None if allocatable is None else allocatable.optional_integer("count")


def read_limit_range(record: Record) -> LimitRange:
    """Read one LimitRange."""
    limits = _records(record.optional_record("spec"), "limits")
    return LimitRange(
        record.record("metadata").text("namespace"),
        tuple(
            LimitItem(
                type=item.text("type"),
                min=_resources(item, "min"),
                max=_resources(item, "max"),
                max_ratio={name: quantity(text) for name, text in _texts(item, "maxLimitRequestRatio").items()},
            )
            for item in limits
        ),
    )


def _writer(record: Record) -> Writer:
    """Read one entry of an object's managed fields."""
    fields = record.optional_record("fieldsV1")
    spec = None if fields is None else fields.optional_record(WRITTEN_SPEC)
    return Writer(_text(record, "manager"), _text(record, "operation"), _present(spec, WRITTEN_MINIMUM))


def _scales_down(spec: Record) -> bool:
    """Tell whether an autoscaler may scale down, as one that says nothing about it may."""
    behavior = spec.optional_record("behavior")
    down = None if behavior is None else behavior.optional_record("scaleDown")
    return _text(down, "selectPolicy") != DISABLED


def read_autoscaler(record: Record) -> Autoscaler:
    """Read one HorizontalPodAutoscaler, as slim kept it."""
    metadata, spec = record.record("metadata"), record.record("spec")
    target, minimum = spec.record("scaleTargetRef"), spec.optional_integer("minReplicas")
    labels, annotations = metadata.optional_record("labels"), metadata.optional_record("annotations")
    return Autoscaler(
        namespace=metadata.text("namespace"),
        kind=target.text("kind"),
        name=target.text("name"),
        minimum=DEFAULT_MINIMUM if minimum is None else minimum,
        managed_by=_text(labels, MANAGED_BY),
        marked=_present(labels, *TOOL_LABELS) or _present(annotations, *TOOL_ANNOTATIONS),
        owned=bool(_records(metadata, "ownerReferences")),
        writers=tuple(_writer(item) for item in _records(metadata, "managedFields")),
        metrics=tuple(_text(item, "type") for item in _records(spec, "metrics")),
        scales_down=_scales_down(spec),
    )


# ---------------------------------------------------------------- the pod labels the run reads


def selector_keys(selector: Optional[LabelSelector]) -> Set[str]:
    """Name the label keys a selector reads."""
    if selector is None:
        return set()
    return {*selector.match_labels, *(requirement.key for requirement in selector.match_expressions)}


def label_keys(pods: Sequence[Pod]) -> FrozenSet[str]:
    """Name the label keys a required placement term of any pod uses, and the add-on mode.

    Those are the keys of the label selectors and matchLabelKeys of DoNotSchedule spread constraints, and of required
    pod affinity and anti-affinity terms, with their mismatchLabelKeys.
    """
    keys: Set[str] = {ADDON_MODE}
    for pod in pods:
        for constraint in pod.spread:
            if constraint.when_unsatisfiable == DO_NOT_SCHEDULE:
                keys.update(selector_keys(constraint.label_selector), constraint.match_label_keys)
        for term in (*pod.affinity, *pod.anti_affinity):
            keys.update(selector_keys(term.label_selector), term.match_label_keys, term.mismatch_label_keys)
    return frozenset(keys)


def with_kept_labels(pods: Sequence[Pod]) -> Tuple[Pod, ...]:
    """Keep of each pod's labels only those whose keys label_keys names for these pods."""
    keys = label_keys(pods)
    return tuple(replace(pod, labels={key: value for key, value in pod.labels.items() if key in keys}) for pod in pods)
