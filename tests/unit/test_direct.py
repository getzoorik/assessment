"""The direct read: kubectl with the run's kubeconfig, every kind in pages, then usage sampled over the window."""

import dataclasses
import json
import os
from datetime import timedelta
from typing import List, Mapping, Sequence

from tests.replay.clusters import (
    FORBIDDEN,
    KUBECONFIG,
    METRICS_MISSING,
    METRICS_NOT_YET,
    METRICS_UNAVAILABLE,
    READ_AT,
    SAMPLES,
    SMALL,
    Cluster,
    Sample,
    TopFailure,
    direct_calls,
    kept_snapshot,
    kubectl,
    list_calls,
    top,
    version_call,
    without,
)
from tests.replay.fake_cloud import VirtualClock
from tests.replay.recording import Call, Failure, call_key
from tests.replay.scenarios import call
from tests.unit.clis import CloudTestCase, WatchingRunner
from zoorik.cloud.cli import Host
from zoorik.errors import ApiUnreachable, ClusterUnreadable, ToolNotInstalled, UnexpectedResponse
from zoorik.kubectl.api import Snapshot
from zoorik.kubectl.direct import (
    DOCS,
    KUBECTL_REASONS,
    KUBELOGIN_MISSING,
    UNREACHABLE,
    DirectKubeApi,
    Kubeconfig,
    failure,
)
from zoorik.kubectl.objects import KINDS, NODES, OPTIONAL_KINDS, PODS
from zoorik.kubectl.usage import NO_DATA, ContainerKey, SampleWindow, Usage, top_table, usage_of
from zoorik.system.process import Completed

# One minute: a sample at the start, one at 30 s and one at 60 s, as many as the small cluster has.
WINDOW = SampleWindow(1)
UNAVAILABLE = "Error from server (ServiceUnavailable): the server is currently unable to handle the request\n"
UNAVAILABLE_REASON = '"from server (ServiceUnavailable): the server is currently unable to handle the request"'
METRICS_NOT_FOUND = (
    "Error from server (NotFound): the server could not find the requested resource (get pods.metrics.k8s.io)\n"
)
# What a sample gives that kubectl doesn't answer in time.
TIMED_OUT = Failure("CommandTimedOut", "no answer from kubectl within 180 s")
CONVERT = ["kubelogin", "convert-kubeconfig", "-l", "azurecli", "--kubeconfig", KUBECONFIG]
VERSION = kubectl("get", "--raw", "/version", request_timeout="20s")


class TimedRunner(WatchingRunner):
    """A watching runner that also keeps the clock's time when each call starts."""

    def __init__(self, calls: Sequence[Call], temp_root: str, clock: VirtualClock) -> None:
        """Answer from calls, timing each on clock."""
        super().__init__(calls, temp_root, clock)
        self._clock = clock
        self.times: List[float] = []

    def run(self, argv: Sequence[str], timeout: float, overrides: Mapping[str, str]) -> Completed:
        """Keep the time, then the call."""
        self.times.append(self._clock.monotonic())
        return super().run(argv, timeout, overrides)


class DirectReadTest(CloudTestCase):
    """DirectKubeApi.read."""

    def setUp(self) -> None:
        """Make the run's temporary folder, its clock, and an empty list of calls made."""
        super().setUp()
        self.runner = TimedRunner([], self.temp_root, self.clock)

    def read(self, calls: Sequence[Call], *, entra_id: bool = False) -> Snapshot:
        """Read the cluster whose kubectl gives calls; the runner that answered stays in self.runner."""
        self.runner = TimedRunner(calls, self.temp_root, self.clock)
        kube = Kubeconfig(os.path.join(self.temp_root, "kube", "one.yaml"), entra_id)
        return DirectKubeApi(Host(self.runner, self.clock, self.temp_root, False), kube).read(WINDOW)

    def keys(self) -> List[str]:
        """Give the key of each call the runner was given, in order."""
        return [call_key(argv, self.temp_root) for argv in self.runner.argvs]

    def unreadable(self, calls: Sequence[Call], *, entra_id: bool = False) -> str:
        """Read a cluster whose read fails, and give the failure's reason."""
        with self.assertRaises(ClusterUnreadable) as raised:
            self.read(calls, entra_id=entra_id)
        return str(raised.exception)

    def test_every_kind_is_listed_in_pages_of_500(self) -> None:
        """/version comes first, then each of the eleven kinds page by page, then the samples."""
        calls = direct_calls(SMALL, {kind.name: 1 for kind in (*KINDS, *OPTIONAL_KINDS)})
        self.read(calls)
        self.assertEqual(self.keys(), [made.key for made in calls])
        lists = [made.argv[-1] for made in calls[1 : -len(SAMPLES)]]
        self.assertEqual(
            sorted({path.split("?")[0] for path in lists}), sorted(kind.path for kind in (*KINDS, *OPTIONAL_KINDS))
        )
        self.assertIn("/api/v1/pods?limit=500&continue=page3%3D", lists)
        self.assertEqual(
            [timeout for _, timeout, _ in self.runner.runs],
            [60.0] + [120.0] * len(lists) + [180.0] * len(SAMPLES),
        )
        self.assertEqual([overrides for _, _, overrides in self.runner.runs], [{}] * len(calls))

    def test_the_snapshot_holds_what_the_allowlist_keeps(self) -> None:
        """The snapshot holds every kind's kept items, read, and each container's peak over the samples."""
        usage = usage_of([top_table(sample) for sample in SAMPLES], None)
        self.assertEqual(self.read(direct_calls(SMALL)), kept_snapshot(SMALL, usage))

    def test_the_time_is_taken_once_the_kinds_are_listed(self) -> None:
        """Eleven lists of 5 s each end at 9:30:55, whatever the samples take."""
        calls = [
            dataclasses.replace(made, seconds=5.0) if "?" in made.argv[-1] else made for made in direct_calls(SMALL)
        ]
        self.assertEqual(self.read(calls).read_at, READ_AT + timedelta(seconds=55))

    def test_samples_start_30_seconds_apart_however_long_each_takes(self) -> None:
        """Each sample starts 30 s after the one before, counted from the first, even when each takes 5 s."""
        calls = [dataclasses.replace(made, seconds=5.0) if "top" in made.argv else made for made in direct_calls(SMALL)]
        self.read(calls)
        self.assertEqual(self.runner.times[-len(SAMPLES) :], [0.0, 30.0, 60.0])
        self.assertEqual(self.clock.monotonic(), 65.0)

    def test_a_kubelogin_conversion_comes_first(self) -> None:
        """A cluster whose users sign in through Entra ID gets its kubeconfig converted to the Azure CLI's sign-in."""
        calls = [call(CONVERT), *direct_calls(SMALL)]
        self.read(calls, entra_id=True)
        self.assertEqual(self.keys(), [made.key for made in calls])
        self.assertEqual(self.runner.runs[0][1], 60.0)

    def test_kubelogin_missing_is_named(self) -> None:
        """With no kubelogin, the read stops and says how to install it, whether the run or kubectl found it missing."""
        missing = Call(json.dumps(CONVERT), CONVERT, Failure("ToolNotInstalled", "kubelogin is not installed"), {}, 0.0)
        with self.assertRaisesRegex(ToolNotInstalled, f"^{KUBELOGIN_MISSING}$"):
            self.read([missing], entra_id=True)
        stderr = (
            "error: getting credentials: exec: executable kubelogin not found\n\nIt looks like you are trying to use"
        )
        with self.assertRaisesRegex(ToolNotInstalled, f"^{KUBELOGIN_MISSING}$"):
            self.read([call(VERSION, exit_code=1, stderr=stderr)])

    def test_a_failed_conversion_is_named(self) -> None:
        """A conversion that fails gives its reason, and nothing else runs."""
        converted = call(CONVERT, exit_code=1, stderr="AADSTS50076: due to a configuration change you must sign in\n")
        reason = self.unreadable([converted], entra_id=True)
        self.assertEqual(reason, "Entra ID sign-in failed; run az login, then run this again")
        self.assertEqual(len(self.runner.runs), 1)

    def test_an_api_server_that_cannot_be_reached_is_named(self) -> None:
        """When /version can't be reached, the read stops there and says so, as an API server out of reach."""
        error = "Unable to connect to the server: dial tcp 10.0.0.1:443: i/o timeout\n"
        with self.assertRaises(ApiUnreachable) as raised:
            self.read([call(VERSION, exit_code=1, stderr=error)])
        self.assertEqual(str(raised.exception), UNREACHABLE)
        self.assertEqual(len(self.runner.runs), 1)

    def test_a_list_that_times_out_after_the_version_check_is_not_out_of_reach(self) -> None:
        """The API server answered /version, so a list that times out leaves the cluster unreadable."""
        nodes = call(kubectl("get", "--raw", "/api/v1/nodes?limit=500"), exit_code=1, stderr="i/o timeout\n")
        with self.assertRaises(ClusterUnreadable) as raised:
            self.read([version_call(), nodes])
        self.assertEqual(
            (type(raised.exception), str(raised.exception)), (ClusterUnreadable, f"cannot list nodes: {UNREACHABLE}")
        )

    def test_forbidden_is_named(self) -> None:
        """A list the identity may not read names the access it needs."""
        nodes = call(kubectl("get", "--raw", "/api/v1/nodes?limit=500"), exit_code=1, stderr=FORBIDDEN)
        self.assertEqual(
            self.unreadable([version_call(), nodes]),
            f"cannot list nodes: access denied (it needs cluster-wide read access; {DOCS})",
        )

    def test_a_kind_that_fails_makes_the_cluster_unreadable(self) -> None:
        """Nodes, pods, ReplicaSets or Jobs that fail stop the read with no snapshot: no other call is made."""
        for index, name in enumerate(("nodes", "pods", "replicasets.apps", "jobs.batch")):
            with self.subTest(name=name):
                calls = direct_calls(SMALL)
                # The version check comes first, then each kind's one page.
                calls[index + 1] = call(calls[index + 1].argv, exit_code=1, stderr=UNAVAILABLE)
                self.assertEqual(self.unreadable(calls), f"cannot list {name}: {UNAVAILABLE_REASON}")
                self.assertEqual(len(self.runner.runs), index + 2)

    def test_a_kind_the_cluster_is_read_without_gives_why(self) -> None:
        """Volume kinds, LimitRanges or autoscalers that can't be listed give why, and the cluster is read without them.

        One volume kind that can't be listed leaves all three out, and without the LimitRanges no pod can be sized.
        """
        whole = kept_snapshot(SMALL, usage_of([top_table(sample) for sample in SAMPLES], None))
        for kind in OPTIONAL_KINDS:
            with self.subTest(kind=kind.name):
                path = f"{kind.path}?limit=500"
                failed = call(kubectl("get", "--raw", path), exit_code=1, stderr=FORBIDDEN)
                read = self.read([failed if made.argv[-1] == path else made for made in direct_calls(SMALL)])
                reason = f"cannot list {kind.resource}: access denied (it needs cluster-wide read access; {DOCS})"
                self.assertEqual(read, dataclasses.replace(without(whole, kind, reason), read_at=read.read_at))

    def test_a_page_that_fails_makes_the_cluster_unreadable(self) -> None:
        """A later page that fails stops the read as the first page would."""
        first = list_calls(PODS, SMALL.objects["pods"], per_page=5)[0]
        second = call(
            kubectl("get", "--raw", "/api/v1/pods?limit=500&continue=page1%3D"), exit_code=1, stderr=UNAVAILABLE
        )
        calls = [version_call(), *list_calls(NODES, SMALL.objects["nodes"]), first, second]
        self.assertEqual(self.unreadable(calls), f"cannot list pods: {UNAVAILABLE_REASON}")
        self.assertEqual(len(self.runner.runs), len(calls))

    def test_an_answer_of_another_kind_is_unexpected(self) -> None:
        """A list that answers with another kind of object is refused."""
        status = json.dumps({"kind": "Status", "apiVersion": "v1", "status": "Failure"})
        calls = [version_call(), call(kubectl("get", "--raw", "/api/v1/nodes?limit=500"), status)]
        with self.assertRaisesRegex(UnexpectedResponse, "^unexpected answer: kubectl gave a Status for nodes$"):
            self.read(calls)

    def test_missing_metrics_give_no_usage_named(self) -> None:
        """When no sample answers because metrics-server is missing, the kinds are read and the usage says why."""
        for stderr in (METRICS_MISSING, METRICS_NOT_FOUND):
            with self.subTest(stderr=stderr):
                read = self.read(direct_calls(Cluster(SMALL.objects, [TopFailure(stderr)] * len(SAMPLES))))
                self.assertEqual(read.usage, Usage({}, "metrics-server is not installed"))
                self.assertEqual(len(read.nodes), 2)

    def test_a_metrics_server_that_gives_no_use_is_named_and_no_pod_is(self) -> None:
        """One with no pod's use yet returned no data, and one that can't handle the request is not answering."""
        cases = {METRICS_NOT_YET: NO_DATA, METRICS_UNAVAILABLE: "metrics-server is not answering"}
        for stderr, reason in cases.items():
            with self.subTest(stderr=stderr):
                read = self.read(direct_calls(Cluster(SMALL.objects, [TopFailure(stderr)] * len(SAMPLES))))
                self.assertEqual(read.usage, Usage({}, reason))

    def test_a_failed_sample_is_skipped(self) -> None:
        """A sample that fails gives nothing; the peaks come from the samples that answered."""
        samples: List[Sample] = [SAMPLES[0], TopFailure("error: context deadline exceeded\n"), SAMPLES[2]]
        read = self.read(direct_calls(Cluster(SMALL.objects, samples)))
        self.assertEqual(read.usage, usage_of([top_table(SAMPLES[0]), top_table(SAMPLES[2])], None))

    def test_a_sample_with_no_answer_in_time_is_skipped(self) -> None:
        """The first and the last sample time out, so the peaks are the second's; when all do, the usage says why."""
        calls = direct_calls(SMALL)
        first, _, last = (dataclasses.replace(made, outcome=TIMED_OUT) for made in calls[-3:])
        read = self.read([*calls[:-3], first, calls[-2], last])
        self.assertEqual(read.usage, usage_of([top_table(SAMPLES[1])], None))
        self.assertEqual(self.read([*calls[:-3], first, first, last]).usage, Usage({}, TIMED_OUT.reason))

    def test_a_container_whose_top_line_cant_be_read_has_no_reading_in_that_sample(self) -> None:
        """Its peak is that of the other samples, and the other containers of the sample keep theirs."""
        odd = top("shop  web-6d4b75cb6d-abcde  app  <unknown>  <unknown>", "shop  db-0  db  400m  1500Mi")
        samples = [SAMPLES[0], odd, SAMPLES[2]]
        usage = self.read(direct_calls(Cluster(SMALL.objects, samples))).usage
        self.assertEqual(usage.peaks[ContainerKey("shop", "web-6d4b75cb6d-abcde", "app")].cpu, 150)
        self.assertEqual(usage.peaks[ContainerKey("shop", "db-0", "db")].cpu, 400)


class FailureTest(CloudTestCase):
    """failure and KUBECTL_REASONS."""

    def test_kubectls_errors_are_named(self) -> None:
        """Each kind of kubectl error gets its reason; one that no row names keeps its first line, without names."""
        cases = [
            (
                "error: You must be logged in to the server (Unauthorized)",
                f"this identity has no access to the cluster ({DOCS})",
            ),
            ("Please run 'az login' to setup account.", "not signed in to Azure; run az login"),
            (
                "Unable to locate credentials. You can configure credentials by running",
                "no AWS credentials; run aws configure or aws sso login",
            ),
            (
                "An error occurred (ExpiredToken) when calling the GetCallerIdentity operation",
                "AWS credentials have expired",
            ),
            ("failed to connect to MSI endpoint", "Cloud Shell sign-in issue; run az login, then run this again"),
            (
                'error: the server doesn\'t have a resource type "csinodes"',
                '"the server doesn\'t have a resource type ..."',
            ),
        ]
        for text, reason in cases:
            with self.subTest(text=text):
                error = failure(text)
                self.assertEqual((type(error), str(error)), (ClusterUnreadable, reason))

    def test_an_api_server_out_of_reach_is_its_own_kind(self) -> None:
        """A network error makes the cluster unreadable as an API server out of reach, which a reader can tell apart."""
        error = failure("dial tcp: lookup one.example.test on 10.0.0.2:53: no such host")
        self.assertEqual((type(error), str(error)), (ApiUnreachable, UNREACHABLE))
        self.assertIsInstance(error, ClusterUnreadable)

    def test_only_a_missing_kubelogin_is_a_missing_tool(self) -> None:
        """Every reason makes the cluster unreadable, except a missing kubelogin, which is a tool to install."""
        kinds = {row.text: row.kind for row in KUBECTL_REASONS}
        self.assertEqual(kinds.pop(KUBELOGIN_MISSING), ToolNotInstalled)
        self.assertEqual(kinds.pop(UNREACHABLE), ApiUnreachable)
        self.assertEqual(set(kinds.values()), {ClusterUnreadable})
