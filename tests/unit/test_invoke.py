"""The command-invoke read: one az aks command invoke per cluster, every kind and the window's peaks in one answer."""

import base64
import gzip
import lzma
import os
import tempfile
import unittest
from datetime import datetime
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence

from tests.replay.clusters import (
    AKS,
    COMMAND,
    CONTROLLER,
    FORBIDDEN,
    METRICS_MISSING,
    METRICS_NOT_YET,
    METRICS_UNAVAILABLE,
    NO_ROOM_YET,
    NOW,
    SAMPLES,
    SMALL,
    Cluster,
    Sample,
    TopFailure,
    autoscaler,
    container,
    direct_calls,
    invoke_answer,
    invoke_calls,
    invoke_logs,
    invoke_text,
    kept_autoscaler,
    kept_snapshot,
    large_cluster,
    node,
    owner,
    pod,
    result_calls,
    status,
    succeeded,
    top,
    without,
    writer,
)
from tests.replay.fake_cloud import VirtualClock
from tests.replay.invoke_script import missing_tools, run_script
from tests.replay.scenarios import FACTS
from tests.unit.clis import CloudTestCase, WatchingRunner
from zoorik.cloud.azure import COMMAND_START_TIMEOUT, AzureCli
from zoorik.cloud.cli import REASON_LENGTH
from zoorik.cloud.started import StartedCommands
from zoorik.errors import ClusterUnreadable, CommandTimedOut, UnexpectedResponse
from zoorik.kubectl.api import Scaling, Snapshot
from zoorik.kubectl.direct import DOCS, DirectKubeApi, Kubeconfig
from zoorik.kubectl.invoke import (
    INVOKE_NAMESPACE,
    INVOKE_READ_SECONDS,
    TOO_LARGE,
    InvokeKubeApi,
    script,
    sections_of,
)
from zoorik.kubectl.objects import (
    AUTOSCALERS,
    KINDS,
    MANAGED_BY,
    OPTIONAL_KINDS,
    TOOL_ANNOTATIONS,
    TOOL_LABELS,
    HostPort,
    Json,
    Waiting,
    Writer,
)
from zoorik.kubectl.usage import DEFAULT_SAMPLE_MINUTES, NO_DATA, SampleWindow, Usage, peaks, top_table, usage_of

# Azure gives back at most 512 KB of a command invoke's logs.
LOGS_LIMIT = 512 * 1024
DEFAULT_WINDOW = SampleWindow(DEFAULT_SAMPLE_MINUTES)
# One minute takes three samples, as many as the small cluster has.
SHORT_WINDOW = SampleWindow(1)
UNAVAILABLE = "Error from server (ServiceUnavailable): the server is currently unable to handle the request"
UNAVAILABLE_REASON = '"from server (ServiceUnavailable): the server is currently unable to handle the request"'
ACCESS_DENIED = f"access denied (it needs cluster-wide read access; {DOCS})"
FORBIDDEN_REASON = f"cannot list nodes: {ACCESS_DENIED}"
NO_METRICS = Usage({}, "metrics-server is not installed")


def with_usage(text: str, usage: str) -> str:
    """Give the sections of text with the usage section's body replaced by usage."""
    return text[: text.index("@@usage\n")] + f"@@usage\n{usage}\n"


def without_section(text: str, name: str) -> str:
    """Give the sections of text without the section name."""
    lines = text.splitlines()
    start = lines.index(f"@@{name}")
    return "\n".join(lines[:start] + lines[start + 2 :]) + "\n"


def expected(cluster: Cluster) -> Snapshot:
    """Give the snapshot of cluster that both read methods should give."""
    return kept_snapshot(
        cluster, usage_of([top_table(sample) for sample in cluster.samples if isinstance(sample, str)], None)
    )


class InvokeTestCase(CloudTestCase):
    """A test that reads a cluster through command invoke, on made-up answers."""

    def setUp(self) -> None:
        """Make the run's temporary folder, its clock, and a runner that has had no call."""
        super().setUp()
        self.runner = WatchingRunner([], self.temp_root, self.clock)

    def invoke(self, logs: str, window: SampleWindow = DEFAULT_WINDOW) -> Snapshot:
        """Read the cluster whose command invoke gives logs; the runner that answered stays in self.runner."""
        host, self.runner = self.host(invoke_calls(window, logs))
        return InvokeKubeApi(AzureCli(host, StartedCommands()), AKS).read(window)

    def direct(self, cluster: Cluster, window: SampleWindow) -> Snapshot:
        """Read cluster with kubectl directly at the run's start, for the answer the invoke read should match."""
        self.clock = VirtualClock(FACTS.started)
        host, _ = self.host(direct_calls(cluster))
        return DirectKubeApi(host, Kubeconfig(os.path.join(self.temp_root, "kube", "one.yaml"), False)).read(window)

    def unreadable(self, logs: str) -> str:
        """Read a cluster whose command invoke gives logs, and give why it is unreadable."""
        with self.assertRaises(ClusterUnreadable) as raised:
            self.invoke(logs)
        return str(raised.exception)


class InvokeReadTest(InvokeTestCase):
    """InvokeKubeApi.read, on answers worked out in Python as the script works them out."""

    def test_one_call_reads_every_kind_and_one_peak_table_for_any_window(self) -> None:
        """One command invoke gives every kind and one table of peaks, whatever the window's number of samples."""
        logs = invoke_logs(invoke_text(SMALL))
        for minutes in (0, 3, 15):
            with self.subTest(minutes=minutes):
                window = SampleWindow(minutes)
                self.assertEqual(self.invoke(logs, window), expected(SMALL))
                self.assertEqual([argv[1] for argv in self.runner.argvs], ["aks", "rest"])
                self.assertIn(f'[ "$i" -ge {window.samples} ] && break', script(window))

    def test_the_timeout_is_the_window_the_samples_requests_and_the_reads(self) -> None:
        """A window of 15 minutes takes 31 samples of up to 60 s each, and the reads 600 s: 900 + 1,860 + 600 s.

        The default window's 5 minutes give 300 + 11 x 60 + 600 s, 3 minutes 180 + 7 x 60 + 600, and none 60 + 600.
        """
        self.assertEqual(INVOKE_READ_SECONDS, 600)
        for minutes, timeout in ((15, 3360), (DEFAULT_SAMPLE_MINUTES, 1560), (3, 1200), (0, 660)):
            with self.subTest(minutes=minutes):
                window, begun = SampleWindow(minutes), self.clock.monotonic()
                running = result_calls(AKS, [{"provisioningState": "Running"}] * (timeout // 10))
                host, runner = self.host([invoke_answer(window, AKS), *running])
                with self.assertRaises(CommandTimedOut):
                    InvokeKubeApi(AzureCli(host, StartedCommands()), AKS).read(window)
                self.assertEqual(self.clock.monotonic() - begun, timeout)
                self.assertEqual(runner.runs[0][1], COMMAND_START_TIMEOUT)

    def test_an_answer_over_512_kb_is_named_and_not_read_again(self) -> None:
        """Logs with no end mark, as Azure keeps at most 512 KB of them, are named, and nothing is read again."""
        logs = invoke_logs(invoke_text(SMALL))
        self.assertEqual(self.unreadable(logs[: logs.index("@@end")]), TOO_LARGE)
        self.assertEqual([argv[1] for argv in self.runner.argvs], ["aks", "rest"])
        self.assertEqual(TOO_LARGE, "its inventory is larger than command invoke can return (512 KB)")

    def test_a_kind_that_fails_makes_the_cluster_unreadable(self) -> None:
        """Nodes, pods, ReplicaSets or Jobs whose section is an error stop the read, named by their kind."""
        resources = {"nodes": "nodes", "pods": "pods", "replicasets": "replicasets.apps", "jobs": "jobs.batch"}
        for name, resource in resources.items():
            with self.subTest(name=name):
                logs = invoke_logs(invoke_text(SMALL, {name: UNAVAILABLE}))
                self.assertEqual(self.unreadable(logs), f"cannot list {resource}: {UNAVAILABLE_REASON}")

    def test_forbidden_is_named(self) -> None:
        """A kind the identity may not list names the access it needs."""
        logs = invoke_logs(invoke_text(SMALL, {"nodes": FORBIDDEN.replace("\n", " ")}))
        self.assertEqual(self.unreadable(logs), FORBIDDEN_REASON)

    def test_a_kind_the_cluster_is_read_without_gives_why(self) -> None:
        """Volume kinds, LimitRanges or autoscalers whose section is an error give why, as in the direct read."""
        for kind in OPTIONAL_KINDS:
            with self.subTest(kind=kind.name):
                read = self.invoke(invoke_logs(invoke_text(SMALL, {kind.name: FORBIDDEN.replace("\n", " ")})))
                self.assertEqual(read, without(expected(SMALL), kind, f"cannot list {kind.resource}: {ACCESS_DENIED}"))

    def test_missing_metrics_give_no_usage_named(self) -> None:
        """When no sample answered, the kinds are read and the usage says why."""
        cluster = Cluster(SMALL.objects, [TopFailure(METRICS_MISSING)] * len(SAMPLES))
        read = self.invoke(invoke_logs(invoke_text(cluster)))
        self.assertEqual(read.usage, NO_METRICS)
        self.assertEqual(len(read.nodes), 2)

    def test_the_command_invoke_pod_is_left_out(self) -> None:
        """The pod command invoke runs in, and its use, are not the customer's, so neither is kept."""
        invoked = pod(INVOKE_NAMESPACE, "command-3f2a9c", "node-one", [container("command", {"cpu": "100m"})])
        objects = {**SMALL.objects, "pods": [*SMALL.objects["pods"], invoked]}
        samples: List[Sample] = [f"{sample}{INVOKE_NAMESPACE} command-3f2a9c command 90m 120Mi\n" for sample in SAMPLES]
        read = self.invoke(invoke_logs(invoke_text(Cluster(objects, samples))))
        self.assertEqual(read, expected(SMALL))

    def test_logs_with_no_inventory_are_unexpected(self) -> None:
        """Logs with no begin mark hold no inventory."""
        with self.assertRaisesRegex(UnexpectedResponse, "^unexpected answer: command invoke gave no inventory$"):
            self.invoke("error: the pod was evicted\n")

    def test_an_inventory_that_does_not_decode_is_unexpected(self) -> None:
        """Text between the marks that is no base64, is not packed, or is cut short, is refused."""
        cut = (base64.b64encode(packed[:-4]).decode("ascii") for packed in (gzip.compress(b"@@"), lzma.compress(b"@@")))
        for payload in ("bm90IGd6aXA=", "abc", *cut):
            with self.subTest(payload=payload), self.assertRaisesRegex(UnexpectedResponse, "does not decode$"):
                self.invoke(f"@@begin\n{payload}\n@@end\n")

    def test_an_error_cut_inside_a_character_is_read(self) -> None:
        """The script keeps an error's first 300 bytes, so half a character may end it: here, the first byte of two."""
        text = invoke_text(SMALL, {AUTOSCALERS.name: "error: no caf\udcc3"})
        read = self.invoke(invoke_logs(text))
        self.assertEqual(read.scaling, Scaling((), f'cannot list {AUTOSCALERS.resource}: "no caf\ufffd"'))
        self.assertEqual(len(read.pods), 8)

    def test_a_missing_section_is_unexpected(self) -> None:
        """An inventory without one of its sections is refused, naming the section."""
        logs = invoke_logs(without_section(invoke_text(SMALL), "jobs"))
        with self.assertRaisesRegex(UnexpectedResponse, "^unexpected answer: command invoke gave no jobs section$"):
            self.invoke(logs)

    def test_a_time_that_is_none_is_unexpected(self) -> None:
        """Without the cluster's time nothing tells how old its pods are, so the inventory is refused."""
        for text in ("Mon Jan  5 09:30:00 UTC 2026", "!sh: date: not found", ""):
            with self.subTest(text), self.assertRaisesRegex(
                UnexpectedResponse, "^unexpected answer: command invoke's now section is not a time$"
            ):
                self.invoke(invoke_logs(invoke_text(SMALL).replace(f"@@now\n{NOW}\n", f"@@now\n{text}\n")))

    def test_output_before_the_first_section_is_unexpected(self) -> None:
        """An inventory that starts with anything but a section is refused."""
        logs = invoke_logs("stray\n" + invoke_text(SMALL))
        with self.assertRaisesRegex(UnexpectedResponse, "output before its first section$"):
            self.invoke(logs)

    def test_a_section_that_is_not_a_list_is_unexpected(self) -> None:
        """A kind's section that is not a list of items is refused."""
        text = invoke_text(SMALL)
        lines = text.splitlines()
        lines[lines.index("@@nodes") + 1] = "{}"
        with self.assertRaisesRegex(
            UnexpectedResponse, "^unexpected answer: command invoke's nodes section is not a list$"
        ):
            self.invoke(invoke_logs("\n".join(lines) + "\n"))

    def test_a_line_that_is_not_a_containers_use_is_left_out(self) -> None:
        """A usage section whose only line can't be read gives no peak, and says metrics-server gave no data."""
        logs = invoke_logs(with_usage(invoke_text(SMALL), "shop  web-6d4b75cb6d-abcde  app  120m"))
        self.assertEqual(self.invoke(logs).usage, Usage({}, NO_DATA))

    def test_a_cluster_sized_like_a_large_one_stays_under_the_limit(self) -> None:
        """200 nodes and 2,000 pods with 6,000 containers, at the default window, fit in one answer."""
        large = large_cluster()
        logs = invoke_logs(invoke_text(large))
        self.assertLess(len(logs.encode("ascii")), LOGS_LIMIT)
        read = self.invoke(logs)
        self.assertEqual(
            (len(read.nodes), len(read.pods), sum(len(item.containers) for item in read.pods)), (200, 2000, 6000)
        )
        self.assertEqual(len(read.usage.peaks), 6000)
        self.assertEqual(len(large.samples), DEFAULT_WINDOW.samples)


class PassingTest(InvokeTestCase):
    """Which node came to make room for the command's pod alone, and goes with it.

    The result is read every 10 seconds, and the pod has no room in the first two reads: it waited for 20 seconds, or
    up to 10 more. It starts at 09:30:00, so a node made from 09:29:30 on came while it waited.
    """

    def passing(
        self, made: str, *others: Json, waits: int = 2, command: str = COMMAND, on: str = "node-new"
    ) -> FrozenSet[str]:
        """Read a cluster with a node made then, and give the nodes it leaves out: the command's pod is on one node."""
        new = node("node-new", "westeurope-1")
        new["metadata"]["creationTimestamp"] = made
        own = pod(INVOKE_NAMESPACE, f"command-{command}", on, [container("command")], started="2026-01-05T09:30:00Z")
        objects = {
            **SMALL.objects,
            "nodes": [*SMALL.objects["nodes"], new],
            "pods": [*SMALL.objects["pods"], *others, own],
        }
        text = invoke_text(Cluster(objects, SMALL.samples))
        results = [*[NO_ROOM_YET] * waits, succeeded(invoke_logs(text))]
        host, _ = self.host([invoke_answer(DEFAULT_WINDOW, AKS), *result_calls(AKS, results)])
        read = InvokeKubeApi(AzureCli(host, StartedCommands()), AKS).read(DEFAULT_WINDOW)
        self.assertEqual(len(read.nodes), 3)
        return read.passing

    def test_the_node_that_came_while_the_pod_waited_goes_with_it(self) -> None:
        """Every node has the DaemonSets' pods and its own static ones, so they keep none."""
        agent = pod("kube-system", "agent-new", "node-new", [container("agent")], owners=[owner("DaemonSet", "agent")])
        proxy = pod("kube-system", "proxy-new", "node-new", [container("proxy")], owners=[owner("Node", "node-new")])
        self.assertEqual(self.passing("2026-01-05T09:29:30Z", agent, proxy), {"node-new"})

    def test_the_pod_of_another_command_changes_nothing(self) -> None:
        """Azure keeps a command's pod for a while: here one that ran before, on a node that was there."""
        before = pod(INVOKE_NAMESPACE, "command-9f8e7d", "node-one", [container("command")])
        self.assertEqual(self.passing("2026-01-05T09:29:30Z", before), {"node-new"})

    def test_a_node_that_was_there_before_the_pod_waited_stays(self) -> None:
        """It was made a second before the wait could have begun."""
        self.assertEqual(self.passing("2026-01-05T09:29:29Z"), frozenset())

    def test_a_node_with_another_app_stays(self) -> None:
        """An app of the customer's took the room too, with a controller or without, or another command's pod did."""
        apps = (
            pod("shop", "cart-new", "node-new", [container("app")], owners=[owner("ReplicaSet", "cart")]),
            pod("shop", "shell", "node-new", [container("app")]),
            pod(INVOKE_NAMESPACE, "command-9f8e7d", "node-new", [container("command")]),
        )
        for app in apps:
            with self.subTest(app["metadata"]["name"]):
                self.assertEqual(self.passing("2026-01-05T09:29:30Z", app), frozenset())

    def test_where_the_pod_had_room_at_once_every_node_stays(self) -> None:
        """A node that came in the same seconds came for something else."""
        self.assertEqual(self.passing("2026-01-05T09:30:00Z", waits=0), frozenset())

    def test_a_node_the_pod_is_not_on_stays(self) -> None:
        """The pod got its room on a node of before, or the pod there is another command's."""
        self.assertEqual(self.passing("2026-01-05T09:29:30Z", on="node-one"), frozenset())
        self.assertEqual(self.passing("2026-01-05T09:29:30Z", command="9f8e7d"), frozenset())


@unittest.skipIf(missing_tools(), "the command-invoke script runs on POSIX with sh, jq, awk, sort and base64")
class ScriptTest(InvokeTestCase):
    """The script itself, run here against a made-up cluster, read by InvokeKubeApi."""

    def run_in_folder(
        self, cluster: Cluster, window: SampleWindow, failures: Optional[Mapping[str, str]] = None
    ) -> List[str]:
        """Run window's script against cluster, give the commands it ran, and keep its logs in self.logs."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        run = run_script(cluster, window, folder.name, failures)
        self.logs = run.logs
        return run.calls

    def test_the_script_packs_with_what_the_pod_has(self) -> None:
        """Azure's image has had gzip alone, and xz alone; with neither the answer comes as it is."""
        starts = {("gzip",): b"\x1f\x8b", ("xz",): b"\xfd7zXZ", ("gzip", "xz"): b"\xfd7zXZ", (): b"@@nodes"}
        for packers, start in starts.items():
            with self.subTest(packers), tempfile.TemporaryDirectory() as folder:
                logs = run_script(SMALL, SampleWindow(0), folder, packers=packers).logs
                payload = "".join(logs.split("@@begin\n")[1].split("@@end")[0].split())
                self.assertTrue(base64.b64decode(payload).startswith(start))
                self.assertEqual(len(self.invoke(logs).pods), 8)

    def test_a_python_that_cannot_read_xz_asks_for_gzip(self) -> None:
        """Nothing it can't read comes back."""
        self.assertIn("xz -2 -c", script(SampleWindow(0), xz=True))
        self.assertNotIn("xz", script(SampleWindow(0), xz=False).split("b | p")[0].split("p(){")[1])

    def test_the_script_reads_what_the_direct_read_reads(self) -> None:
        """On the same objects and samples, the script's answer reads as the same snapshot as the direct read."""
        calls = self.run_in_folder(SMALL, SHORT_WINDOW)
        read = self.invoke(self.logs, SHORT_WINDOW)
        self.assertEqual(read, self.direct(SMALL, SHORT_WINDOW))
        self.assertEqual(read, expected(SMALL))
        sample = "kubectl top pods -A --containers --no-headers --request-timeout=60s"
        more = {AUTOSCALERS.name: " --show-managed-fields"}
        self.assertEqual(
            calls,
            [
                f"kubectl get {kind.versioned} -A -o json --chunk-size=500 --request-timeout=60s"
                + more.get(kind.name, "")
                for kind in (*KINDS, *OPTIONAL_KINDS)
            ]
            + ["date -u +%Y-%m-%dT%H:%M:%SZ", sample, "sleep 30", sample, "sleep 30", sample],
        )

    def test_the_script_asks_for_each_kind_in_the_version_the_direct_read_asks_for(self) -> None:
        """Left to itself, kubectl takes the version the cluster prefers.

        Before Kubernetes 1.27 that is autoscaling/v1, which gives no metrics, so one on a queue's length would count.
        """
        calls = self.run_in_folder(SMALL, SHORT_WINDOW)
        self.assertEqual(
            [call.split()[2] for call in calls if call.startswith("kubectl get ")],
            [
                "nodes",
                "pods",
                "replicasets.v1.apps",
                "jobs.v1.batch",
                "persistentvolumeclaims",
                "persistentvolumes",
                "csinodes.v1.storage.k8s.io",
                "limitranges",
                "horizontalpodautoscalers.v2.autoscaling",
                "cronjobs.v1.batch",
                "namespaces",
            ],
        )

    def test_the_script_keeps_the_volumes_and_host_ports_the_direct_read_keeps(self) -> None:
        """A claim's volume and an ephemeral volume are kept, one with both fields once, and a ConfigMap's isn't.

        Of a sidecar's ports, the one on the node is kept.
        """
        volumes = [
            {"name": "data", "persistentVolumeClaim": {"claimName": "data-db-0"}},
            {"name": "scratch", "ephemeral": {"volumeClaimTemplate": {"spec": {"storageClassName": "managed-csi"}}}},
            {"name": "both", "persistentVolumeClaim": {"claimName": "both-db-0"}, "ephemeral": {}},
            {"name": "config", "configMap": {"name": "db-config"}},
        ]
        ports = [
            {"containerPort": 8080, "hostPort": 8080, "protocol": "TCP"},
            {"containerPort": 9100, "protocol": "TCP"},
        ]
        proxy = container("proxy", ports=ports, restartPolicy="Always")
        spec = {"initContainers": [proxy], "volumes": volumes}
        pods = [pod("shop", "db-0", "node-two", [container("db")], spec=spec)]
        cluster = Cluster({**SMALL.objects, "pods": pods}, SAMPLES)
        self.run_in_folder(cluster, SHORT_WINDOW)
        read = self.invoke(self.logs, SHORT_WINDOW)
        self.assertEqual(read.pods[0].claims, ("data-db-0", "db-0-scratch", "both-db-0"))
        self.assertEqual(read.pods[0].init_containers[0].host_ports, (HostPort(8080, "TCP"),))
        self.assertEqual(read, self.direct(cluster, SHORT_WINDOW))

    def test_the_script_keeps_how_a_pods_containers_do_as_the_direct_read_does(self) -> None:
        """When the pod started, and why each container waits, how often it has restarted: no message, no last state."""
        spec = {"initContainers": [container("setup")]}
        statuses = [status("app", "CrashLoopBackOff", 16), status("proxy")]
        pods = [
            pod("shop", "web-0", "node-one", [container("app"), container("proxy")], statuses=statuses),
            pod("shop", "web-1", "node-one", [container("app")], spec=spec, started="2026-01-05T07:30:00Z"),
            pod("shop", "web-2", None, [container("app")], phase="Pending"),
        ]
        pods[1]["status"]["initContainerStatuses"] = [status("setup", "ImagePullBackOff")]
        cluster = Cluster({**SMALL.objects, "pods": pods}, SAMPLES)
        self.run_in_folder(cluster, SHORT_WINDOW)
        read = self.invoke(self.logs, SHORT_WINDOW)
        self.assertEqual(read, self.direct(cluster, SHORT_WINDOW))
        self.assertEqual(
            [(each.started, each.waiting) for each in read.pods],
            [
                (datetime(2026, 1, 1), (Waiting("CrashLoopBackOff", 16),)),
                (datetime(2026, 1, 5, 7, 30), (Waiting("ImagePullBackOff", 0),)),
                (None, ()),
            ],
        )
        self.assertNotIn("private", sections_of(self.logs)["pods"])

    def test_the_script_keeps_what_shows_who_sets_an_autoscalers_minimum(self) -> None:
        """The script keeps each mark, its values left out, and who wrote the autoscaler, as the direct read does.

        kubectl get leaves the managed fields out of JSON unless it is asked for them, and so does the stub.
        """
        marks: Dict[str, Json] = {
            "labels": {MANAGED_BY: "Helm", "app": "web", **{key: "shop" for key in TOOL_LABELS}},
            "annotations": {"note": "private-note", **{key: "private-file" for key in TOOL_ANNOTATIONS}},
            "ownerReferences": [owner("ScaledObject", "web")],
            "managedFields": [writer("helm"), writer("argocd-controller", "Apply", {}), CONTROLLER, {}],
        }
        autoscalers = [
            autoscaler("shop", "web", **marks),
            autoscaler("shop", "api"),
            autoscaler("shop", "cart", labels={"app": "cart"}, annotations=None, managedFields=None),
        ]
        autoscalers[1]["spec"]["behavior"] = {"scaleDown": {"selectPolicy": "Disabled"}}
        cluster = Cluster({**SMALL.objects, AUTOSCALERS.name: autoscalers}, SAMPLES)
        self.run_in_folder(cluster, SHORT_WINDOW)
        read = self.invoke(self.logs, SHORT_WINDOW)
        self.assertEqual(read.scaling, self.direct(cluster, SHORT_WINDOW).scaling)
        self.assertEqual(read.scaling, Scaling(tuple(kept_autoscaler(each) for each in autoscalers), None))
        self.assertEqual(
            read.scaling.autoscalers[0].writers,
            (
                Writer("helm", "Update", True),
                Writer("argocd-controller", "Apply", False),
                Writer("kube-controller-manager", "Update", False),
                Writer("", "", False),
            ),
        )
        kept = sections_of(self.logs)[AUTOSCALERS.name]
        self.assertNotIn("private", kept)
        self.assertNotIn("ScaledObject", kept)

    def test_a_label_no_placement_term_uses_is_dropped_the_same_way(self) -> None:
        """The script's jq drops the labels the direct read drops, and keeps the same ones."""
        self.run_in_folder(SMALL, SHORT_WINDOW)
        through_script = {item.name: item.labels for item in self.invoke(self.logs, SHORT_WINDOW).pods}
        direct = {item.name: item.labels for item in self.direct(SMALL, SHORT_WINDOW).pods}
        self.assertEqual(through_script, direct)
        self.assertEqual(
            through_script["web-6d4b75cb6d-abcde"],
            {"app": "web", "pod-template-hash": "6d4b75cb6d", "version": "v2"},
        )

    def test_the_script_prints_one_peak_table_for_any_window(self) -> None:
        """However many samples the window takes, the answer holds one row per container: its peak."""
        for minutes in (0, 15):
            with self.subTest(minutes=minutes):
                window = SampleWindow(minutes)
                samples: List[Sample] = [SAMPLES[number % len(SAMPLES)] for number in range(window.samples)]
                calls = self.run_in_folder(Cluster(SMALL.objects, samples), window)
                answered = [top_table(sample) for sample in samples if isinstance(sample, str)]
                self.assertEqual(len(sections_of(self.logs)["usage"].splitlines()), len(peaks(answered)))
                self.assertEqual(sum(1 for line in calls if line.startswith("kubectl top")), window.samples)
                self.assertEqual(self.invoke(self.logs, window).usage, usage_of(answered, None))

    def test_the_peak_is_the_same_for_both_readers_on_the_same_samples(self) -> None:
        """The awk in the cluster and usage.py here skip the same failed sample, and the same lines of the last one."""
        odd = SAMPLES[2] + top("shop web-6d4b75cb6d-abcde app <unknown> <unknown>", "shop db-0 db 900m 2048Mi 0Mi")
        samples: Sequence[Sample] = [SAMPLES[0], TopFailure("error: context deadline exceeded\n"), odd]
        cluster = Cluster(SMALL.objects, samples)
        self.run_in_folder(cluster, SHORT_WINDOW)
        self.assertEqual(len(sections_of(self.logs)["usage"].splitlines()), 5)
        self.assertEqual(self.invoke(self.logs, SHORT_WINDOW).usage, self.direct(cluster, SHORT_WINDOW).usage)

    def test_failures_read_the_same_through_the_script(self) -> None:
        """Forbidden, and metrics that are missing, not there yet or not answering, give what the direct read gives."""
        self.run_in_folder(SMALL, SHORT_WINDOW, {"nodes": FORBIDDEN})
        self.assertEqual(self.unreadable(self.logs), FORBIDDEN_REASON)
        cases = {
            METRICS_MISSING: NO_METRICS,
            METRICS_NOT_YET: Usage({}, NO_DATA),
            METRICS_UNAVAILABLE: Usage({}, "metrics-server is not answering"),
        }
        for stderr, usage in cases.items():
            with self.subTest(stderr=stderr):
                failing = Cluster(SMALL.objects, [TopFailure(stderr)] * len(SAMPLES))
                self.run_in_folder(failing, SHORT_WINDOW)
                self.assertEqual(self.invoke(self.logs, SHORT_WINDOW).usage, usage)
                self.assertEqual(self.direct(failing, SHORT_WINDOW).usage, usage)

    def test_an_error_the_script_cuts_inside_a_character_is_read(self) -> None:
        """Byte 300, the last the script keeps, is the first of the last character's two."""
        self.run_in_folder(SMALL, SHORT_WINDOW, {AUTOSCALERS.name: "error: " + "x" * 292 + "\u00e9"})
        read = self.invoke(self.logs, SHORT_WINDOW)
        self.assertEqual(read.scaling, Scaling((), f'cannot list {AUTOSCALERS.resource}: "{"x" * REASON_LENGTH}"'))
        self.assertEqual(len(read.pods), 8)

    def test_a_large_cluster_through_the_script_stays_under_the_limit(self) -> None:
        """The script's own answer for 200 nodes and 2,000 pods with 6,000 containers fits in 512 KB, sorted."""
        self.run_in_folder(large_cluster(), DEFAULT_WINDOW)
        self.assertLess(len(self.logs.encode("ascii")), LOGS_LIMIT)
        rows = sections_of(self.logs)["usage"].splitlines()
        self.assertEqual(rows, sorted(rows))
        read = self.invoke(self.logs)
        self.assertEqual((len(read.nodes), len(read.pods), len(read.usage.peaks)), (200, 2000, 6000))
