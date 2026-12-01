"""The Kubernetes part on made-up clusters: each scenario's result, lines and started commands, against goldens."""

import dataclasses
import tempfile
import unittest
from enum import Enum
from functools import partial
from typing import Dict, List, Mapping, Sequence, Tuple

from tests.replay import golden
from tests.replay.clusters import claim, container, direct_calls, owner, pod
from tests.replay.disks import AZURE_PRICES, SKUS_ARGS, skus
from tests.replay.fake_cloud import FakeRun
from tests.replay.kubernetes import (
    CLUSTER_FEES,
    D4S_PRICES,
    MACHINE_PRICES,
    PLAN_OFF,
    PRIVATE,
    REFUSED_AUTOSCALERS,
    REFUSED_AWS,
    REFUSED_AZURE,
    REFUSED_CRON_JOBS,
    REFUSED_VOLUMES,
    SCENARIOS,
    VM_TYPES,
    WINDOW,
    KubernetesScenario,
    aks_arm,
    aks_gpu,
    aks_list,
    aks_node,
    aks_record,
    aks_windows,
    azure_scenario,
    containers,
    credentials,
    d4s_reads,
    eks_arm,
    eks_gpu,
    eks_windows,
    invoked,
    kubeconfig,
    machines_read,
    own_steps,
    pool_vms,
    quiet_hours,
    with_disks,
    worked_figure,
)
from tests.replay.recording import Call, Failure, Fetch
from tests.replay.replay import ReplayHttp, ReplayRunner
from tests.replay.scenarios import EU, FACTS, GROUP, REGION, SUB, aws_failure, az_failure
from zoorik.cloud.aws import RUNNING_ONLY, AwsCli
from zoorik.cloud.azure import AzureCli
from zoorik.cloud.cli import Host
from zoorik.cloud.keys import AWS, AZURE
from zoorik.cloud.started import StartedCommands
from zoorik.kubectl.direct import DOCS, KUBELOGIN_MISSING, UNREACHABLE, DirectKubeApi
from zoorik.kubectl.invoke import InvokeKubeApi
from zoorik.kubectl.objects import AUTOSCALERS, CRON_JOBS, VOLUMES
from zoorik.kubernetes.assessment import (
    ClusterCloud,
    KubernetesAssessment,
    PriceLists,
    aws_clusters,
    azure_clusters,
    part_one,
)
from zoorik.kubernetes.discovery import INVOKE_OFF, NO_INVOKE, NO_NAME, PRIVATE_ENDPOINT, STOPPED_REASON, Readers
from zoorik.kubernetes.model import ClusterResult, KubernetesResult
from zoorik.pricing.aws_ebs import AwsEbsPrices
from zoorik.pricing.azure_disks import AzureDiskPrices
from zoorik.pricing.fees import AwsFees, AzureFees
from zoorik.pricing.machines import AwsMachinePrices, AzureMachinePrices
from zoorik.savings import DIRECT, INDIRECT, Place, Saving
from zoorik.system.clock import Clock
from zoorik.system.process import Completed

PART = "Kubernetes"
BY_NAME = {scenario.name: scenario for scenario in SCENARIOS}
FEWER = "Fewer copies at quiet times"
GP3 = "Machine disks on gp3"
ACCESS_DENIED = f"access denied (it needs cluster-wide read access; {DOCS})"
NO_CRON_JOBS = f"cannot list cronjobs.batch: {ACCESS_DENIED}"


@dataclasses.dataclass(frozen=True)
class Outcome:
    """A scenario's run: its result, the document its golden holds, the calls in order, and the answers not used."""

    result: KubernetesResult
    document: Dict[str, object]
    asked: List[str]
    unused: List[str]


class NotingRunner(ReplayRunner):
    """A replay that notes each call it answers, as one text."""

    def __init__(self, calls: Sequence[Call], temp_root: str, clock: Clock) -> None:
        """Answer from calls as a replay does."""
        super().__init__(calls, temp_root, clock)
        self.asked: List[str] = []

    def run(self, argv: Sequence[str], timeout: float, overrides: Mapping[str, str]) -> Completed:
        """Note argv, then answer it."""
        self.asked.append(" ".join(argv))
        return super().run(argv, timeout, overrides)


def run(scenario: KubernetesScenario) -> Outcome:
    """Run the Kubernetes part on the scenario's answers."""
    with tempfile.TemporaryDirectory() as temp_root:
        fake = FakeRun(FACTS, temp_root)
        runner = NotingRunner(scenario.calls, temp_root, fake.clock)
        http = ReplayHttp(scenario.fetches)
        started = StartedCommands()
        host = Host(runner, fake.clock, temp_root, False)
        azure, aws = AzureCli(host, started), AwsCli(host, started)
        invoke = None if scenario.no_invoke else partial(InvokeKubeApi, azure)
        readers = Readers(partial(DirectKubeApi, host), invoke)
        clouds: List[ClusterCloud] = []
        if scenario.azure is not None:
            azure_prices = PriceLists(AzureMachinePrices(http), AzureDiskPrices(http), AzureFees(http))
            clouds.append(azure_clusters(azure, scenario.azure, azure_prices, readers, fake.clock))
        if scenario.aws is not None:
            aws_prices = PriceLists(AwsMachinePrices(aws, fake.clock), AwsEbsPrices(aws), AwsFees(aws))
            clouds.append(aws_clusters(aws, scenario.aws, aws_prices, readers, fake.clock))
        result = KubernetesAssessment(clouds, WINDOW, fake.console.part(PART)).run()
    document: Dict[str, object] = {
        "console": fake.console.lines.get(PART, []),
        "started": started.note(),
        "result": {
            **dataclasses.asdict(result, dict_factory=plain),
            "today": result.today,
            "after": after(result),
            "saving": result.today - after(result),
        },
    }
    return Outcome(result, document, runner.asked, [*runner.unused(), *http.unused()])


def after(result: KubernetesResult) -> int:
    """Give what the clusters' machines cost a month after the steps."""
    return sum(cluster.after for cluster in result.clusters)


def plain(fields: Sequence[Tuple[str, object]]) -> Dict[str, object]:
    """Give a value's fields as JSON takes them: a kind of name by the prefix its hash takes, a system by its name."""
    return {name: value.value if isinstance(value, Enum) else value for name, value in fields}


def result_of(name: str) -> KubernetesResult:
    """Give the result of the scenario called name."""
    return run(BY_NAME[name]).result


def only_cluster(name: str) -> ClusterResult:
    """Give the one cluster the scenario called name assesses."""
    clusters = result_of(name).clusters
    if len(clusters) != 1:
        raise AssertionError(f"{name} assesses {len(clusters)} clusters")
    return clusters[0]


def with_call(scenario: KubernetesScenario, answer: Call) -> KubernetesScenario:
    """Give scenario with answer in place of the same call's own."""
    calls = [answer if each.key == answer.key else each for each in scenario.calls]
    return dataclasses.replace(scenario, calls=calls)


class KubernetesGoldenTest(unittest.TestCase):
    """Each scenario's run matches its golden, and takes every answer it was given."""

    def test_each_scenario_matches_its_golden(self) -> None:
        """The result, the lines and the started commands are each scenario's golden."""
        for scenario in SCENARIOS:
            with self.subTest(scenario.name):
                outcome = run(scenario)
                self.assertEqual(outcome.unused, [])
                golden.check(f"kubernetes_{scenario.name.replace('-', '_')}", outcome.document)

    def test_no_scenario_makes_a_kubectl_config_call(self) -> None:
        """A run makes only the calls its scenario answers, and all of them; none is a kubectl config call."""
        for scenario in SCENARIOS:
            with self.subTest(scenario.name):
                self.assertEqual(run(scenario).unused, [])
                kubectl = [call.argv for call in scenario.calls if call.argv[0] == "kubectl"]
                self.assertEqual([argv for argv in kubectl if "config" in argv], [])


class WorkedFigureTest(unittest.TestCase):
    """The figure the plan works out by hand, on a cluster read with kubectl."""

    def test_a_public_cluster_goes_from_830_to_498_split_161_and_171_then_to_432_288_and_244(self) -> None:
        """Step 1 saves $0, step 2 $332 split $161 and $171, and step 4 $66: the System pool's three on F4s v2.

        Step 3 saves $0, since the pods are on as few of the cluster's machines as hold them already, and so do step 3
        again, step 5, as no pod has a start-up container, and step 6: every pod has a controller. Step 7 saves $144:
        A's 8 copies and B's 4 drop to 2 each at quiet times, on one F4s v2. Step 8 saves $0, as no app has an
        autoscaler, and so does step 9, which is EKS's. Step 10 saves $44: one of the three runs on spot, in the busy
        hours, as the one that runs alone at quiet times is the System pool's last regular machine.
        """
        cluster = only_cluster("aks-public")
        figures = [(step.name, step.before, step.after, step.saving) for step in cluster.steps]
        self.assertEqual(
            figures,
            [
                ("Smaller pods", 830, 830, 0),
                ("Spare machines", 830, 498, 332),
                ("One big pool", 498, 498, 0),
                ("Cheaper machine types", 498, 432, 66),
                ("One big pool", 432, 432, 0),
                ("Start-up containers", 432, 432, 0),
                ("Pods that nothing recreates", 432, 432, 0),
                ("Fewer copies at quiet times", 432, 288, 144),
                ("Autoscalers at quiet times", 288, 288, 0),
                (GP3, 288, 288, 0),
                ("Spot", 288, 244, 44),
            ],
        )
        lines = [(line.machine_type, line.capacity, line.today, line.after, line.quiet) for line in cluster.lines]
        regular, spot = ("Standard_F4s_v2", "regular", 0, 2, 1), ("Standard_F4s_v2", "spot", 0, 1, 0)
        self.assertEqual(lines, [("Standard_D4s_v5", "regular", 5, 0, 0), regular, spot])
        self.assertEqual([line.cost_after for line in cluster.lines], [0, 216, 28])
        self.assertEqual([(each.name, each.share) for each in cluster.workloads], [("a", 161), ("b", 171)])
        self.assertEqual([(each.name, each.copies, each.quiet) for each in cluster.apps], [("a", 8, 2), ("b", 4, 2)])
        self.assertEqual(cluster.cheaper_types, ())

    def test_a_size_that_azure_has_no_spot_machines_of_stays_regular(self) -> None:
        """The F4s v2 has a Spot price, but its SKU says it can't be bought so: the public cluster stays at $288."""
        d4s, f4s, *others = VM_TYPES
        f4s = {**f4s, "capabilities": [*f4s["capabilities"], {"name": "LowPriorityCapable", "value": "False"}]}
        outcome = run(with_call(BY_NAME["aks-public"], skus(d4s, f4s, *others)))
        (cluster,) = outcome.result.clusters
        self.assertEqual(cluster.after, 288)
        why = "fewer than 20% of the machines on spot: no spot machines of Standard_F4s_v2 in westeurope"
        self.assertEqual(cluster.cost_notes, (why,))

    def test_the_pods_nothing_recreates_move_to_a_cheaper_machine(self) -> None:
        """node-one's two bare pods keep it, $166, until step 6 moves all its pods to an F4s v2, $144: $312 to $290.

        node-two keeps its D4s v5, $146 as its disk isn't known, for db-0, whose required affinity no pod in its
        namespace meets. Each pod of node-one asks little, so the F4s v2 holds them. It has 4 vCPUs as the D4s v5 does,
        so a cluster of AKS Automatic, whose fee on each has no price here, may move to it too. It runs on spot, at
        36.50 + 20 = $57 for $144, as nothing would put db-0 on a machine in node-two's place.
        """
        disks = "machine disks not known for 1 machine"
        notes = {"aks-private": (disks,), "aks-authorized-ranges": (disks, "AKS Automatic's fee isn't counted")}
        for name, named in notes.items():
            with self.subTest(name):
                cluster = only_cluster(name)
                figures = [(step.name, step.before, step.after) for step in cluster.steps if step.saving]
                self.assertEqual(figures, [("Pods that nothing recreates", 312, 290), ("Spot", 290, 203)])
                self.assertEqual(cluster.cost_notes, named)
                lines = [(line.machine_type, line.capacity, line.today, line.after) for line in cluster.lines]
                kept, new = ("Standard_D4s_v5", "regular", 2, 1), ("Standard_F4s_v2", "spot", 0, 1)
                self.assertEqual(lines, [kept, new])
                self.assertEqual([line.pool for line in cluster.lines], ["system", "one big pool"])
                self.assertEqual(sum(each.share for each in cluster.workloads), 0)

    def test_nodes_off_the_reservation_rule_get_step_4_by_what_they_show(self) -> None:
        """A cluster whose nodes show another reservation's allocatable memory has no reason to leave step 4 out."""
        for name in ("aks-private", "aks-authorized-ranges"):
            with self.subTest(name):
                self.assertEqual(only_cluster(name).cheaper_types, ())


class QuietHoursTest(unittest.TestCase):
    """Steps 7 to 10 on a cluster read with kubectl, with its autoscalers."""

    def test_one_big_pool_quiet_times_and_spot_take_830_to_664_to_581_to_498_then_to_381(self) -> None:
        """The System machine takes three pods, so apps needs three machines; api keeps its autoscaler's 4 copies.

        Web and cart drop to 2 copies, so apps' three machines are two at quiet times. Then api's autoscaler, which a
        person made, lets it drop to 2 as well, so they are one, which runs on spot: 20% of the four machines, rounded
        up, and the one of apps' that runs all week. The System machine stays regular.
        """
        cluster = only_cluster("aks-quiet-hours")
        figures = [(step.name, step.before, step.after, step.saving) for step in cluster.steps]
        self.assertEqual(
            figures,
            [
                ("Smaller pods", 1162, 1162, 0),
                ("Spare machines", 1162, 830, 332),
                ("One big pool", 830, 664, 166),
                ("Cheaper machine types", 664, 664, 0),
                ("One big pool", 664, 664, 0),
                ("Start-up containers", 664, 664, 0),
                ("Pods that nothing recreates", 664, 664, 0),
                ("Fewer copies at quiet times", 664, 581, 83),
                ("Autoscalers at quiet times", 581, 498, 83),
                (GP3, 498, 498, 0),
                ("Spot", 498, 381, 117),
            ],
        )
        lines = [
            (line.pool, line.capacity, line.hourly, line.today, line.after, line.quiet, line.cost_after)
            for line in cluster.lines
        ]
        regular, spot = ("apps", "regular", 0.2, 6, 2, 0, 166), ("apps", "spot", 0.04, 0, 1, 1, 49)
        self.assertEqual(lines, [regular, spot, ("system", "regular", 0.2, 1, 1, 1, 166)])
        self.assertEqual(
            [(each.name, each.copies, each.quiet) for each in cluster.apps],
            [("api", 4, 2), ("cart", 4, 2), ("web", 4, 2)],
        )
        self.assertIsNone(cluster.fewer_copies)

    def test_unread_autoscalers_and_no_spot_price_count_no_step_and_say_why(self) -> None:
        """With its autoscalers refused, no app runs fewer copies; with no spot price, every machine stays regular."""
        cluster = only_cluster("aks-quiet-hours-not-counted")
        steps = [(step.name, step.saving) for step in cluster.steps[7:]]
        self.assertEqual(steps, [(FEWER, 0), ("Autoscalers at quiet times", 0), (GP3, 0), ("Spot", 0)])
        self.assertEqual(cluster.fewer_copies, f"cannot list horizontalpodautoscalers.autoscaling: {ACCESS_DENIED}")
        self.assertEqual(cluster.apps, ())
        named = (
            "machine disks not readable: access denied",
            "Defender for Containers fee not known: access denied",
            "fewer than 20% of the machines on spot: no spot price for Standard_D4s_v5 in westeurope",
        )
        self.assertEqual(cluster.cost_notes, named)
        self.assertEqual([(line.capacity, line.quiet) for line in cluster.lines], [("regular", 3), ("regular", 1)])


class SameNameTest(unittest.TestCase):
    """Two clusters of one name, in two resource groups of one subscription."""

    def test_each_is_worked_out_as_it_is_alone(self) -> None:
        """The worked figure's cluster and the quiet-hours one, as each scenario that holds one of them."""
        name, other = "cluster-one", "group-two"
        clusters = {GROUP: worked_figure(), other: quiet_hours()}
        alone = [
            run(azure_scenario("alone", d4s_reads(name, each, None), D4S_PRICES)).result.clusters[0]
            for each in clusters.values()
        ]
        records = [aks_record(name, resourceGroup=group, nodeResourceGroup=f"{group}-nodes") for group in clusters]
        reads = [
            each
            for group, cluster in clusters.items()
            for each in (
                credentials(name, group),
                pool_vms(group=f"{group}-nodes"),
                *direct_calls(cluster, kubeconfig=kubeconfig("aks", SUB, group, name)),
            )
        ]
        machines = [node["metadata"]["name"] for each in clusters.values() for node in each.objects["nodes"]]
        calls = [aks_list(*records), *containers(), *reads, skus(VM_TYPES[0]), *machines_read(machines), PLAN_OFF]
        both = run(azure_scenario("both", calls, D4S_PRICES)).result.clusters
        self.assertEqual([each.cluster.group for each in both], [GROUP, other])
        self.assertEqual([each.after for each in alone], [each.after for each in both])
        self.assertEqual([each.steps for each in alone], [each.steps for each in both])


class FeesTest(unittest.TestCase):
    """What the clusters of the scenarios pay for themselves and could do without."""

    def fees(self, scenario: KubernetesScenario) -> List[Tuple[int, Tuple[str, ...]]]:
        """Give what each kind of fee saves a month, and why some isn't known: the tiers, then the support."""
        return [(saving.month, saving.unread) for saving in run(scenario).result.fees]

    def test_a_non_production_cluster_on_the_standard_tier_could_be_free(self) -> None:
        """730 x 0.10 = $73 a month; the same cluster without its tag is production, and keeps its tier."""
        self.assertEqual(self.fees(BY_NAME["aks-private"]), [(73, ()), (0, ())])
        self.assertEqual(self.fees(invoked("plain", "cluster-private", PRIVATE, "Base")), [(0, ()), (0, ())])

    def test_a_cluster_the_run_cant_read_pays_its_fees_all_the_same(self) -> None:
        """Long-term support costs 730 x (0.60 - 0.10) = $365, and extended support 730 x 0.50 = $365."""
        for name in ("aks-run-command-off", "eks-named"):
            with self.subTest(name):
                scenario = BY_NAME[name]
                self.assertEqual(run(scenario).result.clusters, ())
                self.assertEqual(self.fees(scenario), [(0, ()), (365, ())])

    def test_fees_that_arent_known_are_named(self) -> None:
        """The price list that can't be read, and the versions."""
        private = BY_NAME["aks-private"]
        fetches = [
            Fetch(each.url, Failure("PriceListUnreachable", "refused")) if each is CLUSTER_FEES else each
            for each in private.fetches
        ]
        refused = dataclasses.replace(private, fetches=fetches)
        why = "cluster fees not readable for westeurope: refused"
        self.assertEqual(self.fees(refused), [(0, (why,)), (0, ())])
        versions = aws_failure(["eks", "describe-cluster-versions", "--region", EU], REFUSED_AWS)
        why = "Kubernetes versions not readable for eu-west-1: access denied"
        self.assertEqual(self.fees(with_call(BY_NAME["eks-named"], versions)), [(0, ()), (0, (why,))])


class UnusedTest(unittest.TestCase):
    """What the clusters of the scenarios pay for that nobody uses."""

    def unused(self, scenario: KubernetesScenario) -> Saving:
        """Give the scenario's row of it."""
        (row,) = run(scenario).result.unused
        return row

    def test_machines_that_never_joined_count_at_their_price(self) -> None:
        """The sixth D4s v5, 730 x 0.20 = $146, and the second m6i.large of the group, 730 x 0.10 = $73."""
        one = "1 machine with no node"
        for name, pool, dollars in (("aks-public", "system", 146.0), ("eks-node-kinds", "apps-on-demand", 73.0)):
            row = self.unused(BY_NAME[name])
            self.assertEqual([(each.name, each.change, each.dollars) for each in row.items], [(pool, one, dollars)])
            self.assertEqual(row.unread, ())

    def test_the_machines_of_a_cluster_are_read_after_its_nodes(self) -> None:
        """So a machine deleted meanwhile isn't taken for one that never joined."""
        for name, machines in (("aks-public", "aks-managed-poolName"), ("eks-node-kinds", RUNNING_ONLY)):
            asked = run(BY_NAME[name]).asked
            first = [next(at for at, call in enumerate(asked) if text in call) for text in ("/api/v1/nodes", machines)]
            self.assertEqual(first, sorted(first), name)

    def test_a_cluster_with_no_apps_counts_whole_and_in_no_other_row(self) -> None:
        """Of the machine the steps leave, $166, its P10's 20, as its capacity is reserved; and its fee, 73.

        The Free tier isn't counted for it too.
        """
        result = result_of("aks-no-apps")
        self.assertEqual((result.today, after(result)), (332, 166))
        ((item,),) = [row.items for row in result.unused]
        self.assertEqual((item.name, item.change, round(item.dollars, 2)), ("cluster-idle", "no apps", 93.0))
        self.assertEqual([row.items for row in result.fees], [(), ()])
        self.assertEqual((result.manual, result.all_day), ((), ()))

    def test_the_clusters_with_apps_are_those_read_and_those_that_werent(self) -> None:
        """The one with no apps isn't among them, nor one that doesn't run; one of no known region is in no place."""
        idle, region = result_of("aks-no-apps"), Place(AZURE, SUB, REGION)
        self.assertEqual(idle.with_apps, ())
        self.assertEqual(idle.places, (dataclasses.replace(region, cluster="cluster-idle"),))
        public = (dataclasses.replace(region, cluster="cluster-public"),)
        self.assertEqual((result_of("aks-public").with_apps, result_of("aks-public").places), (public, public))
        named, waits = result_of("eks-named"), ["cluster-private", "cluster-public"]
        self.assertEqual([each.cluster for each in named.with_apps], waits)
        self.assertEqual([each.cluster for each in named.places], ["cluster-creating", *waits])
        self.assertEqual({each.cloud for each in (*named.with_apps, *named.places)}, {AWS})
        odd = result_of("aks-odd-records")
        self.assertEqual([each.name for each in odd.not_assessed], ["cluster-odd", NO_NAME])
        self.assertEqual([each.cluster for each in odd.places], [NO_NAME])

    def test_machines_that_cant_be_read_are_named(self) -> None:
        """The region's instances are refused."""
        why = "machines with no node: EC2 instances not readable for eu-west-1: access denied"
        self.assertEqual(self.unused(BY_NAME["eks-instances-refused"]).unread, (why,))


class OwnStepsTest(unittest.TestCase):
    """What the customer saves with steps of their own, on a cluster read with kubectl."""

    def test_the_customers_steps_take_the_cluster_from_1260_to_928_to_776_to_527(self) -> None:
        """Without old's two pods: 98 for two machines on spot, and 5 x 166 for the others. Then report's is $14.

        And then three of the other six machines go for half the week: 3 x 83 = $249.
        """
        cluster = only_cluster("aks-own-steps")
        self.assertEqual((cluster.today, cluster.after), (1660, 1260))
        rows = [(row.row, [(item.name, item.change, item.dollars) for item in row.items]) for row in cluster.manual]
        old, report = ("old", "2 pods in CrashLoopBackOff", 332), ("report", "14 of 168 hours a week", 152)
        api = ("api", "minimum 5 to 2 at quiet times", 249)
        self.assertEqual(
            rows,
            [
                ("Broken pods, and jobs for the hours they run", [old, report]),
                ("Autoscalers in Git, Helm or KEDA", [api]),
                ("Spare Windows machines", []),
                ("Cheaper GPU machines", []),
                ("ARM machines", []),
                ("Non-production off at nights and weekends", []),
            ],
        )

    def test_unread_autoscalers_leave_no_row_of_the_managed_ones(self) -> None:
        """Step 7's reason says why, and nothing is counted: old's 332 and report's 152 stay."""
        calls = d4s_reads("cluster-one", own_steps(), (AUTOSCALERS, REFUSED_AUTOSCALERS))
        rows = run(azure_scenario("own", calls, D4S_PRICES)).result.manual
        self.assertEqual([(row.month, row.unread) for row in rows], [(484, ()), *[(0, ())] * 5])

    def test_unread_cron_jobs_leave_the_scheduled_jobs_as_they_are_and_say_why(self) -> None:
        """Old's 332 stays, and the row has the reason. A cluster with no scheduled job's pods has none."""
        for cluster, reasons in ((own_steps(), (f"scheduled jobs: {NO_CRON_JOBS}",)), (quiet_hours(), ())):
            with self.subTest(reasons):
                calls = d4s_reads("cluster-one", cluster, (CRON_JOBS, REFUSED_CRON_JOBS))
                row = run(azure_scenario("own", calls, D4S_PRICES)).result.manual[0]
                self.assertEqual((row.month, row.unread), (332 if reasons else 0, reasons))


class PartOneTest(unittest.TestCase):
    """The rows the steps count in, on the clusters of the scenarios."""

    def test_the_rows_of_each_scenario_add_up_to_its_saving(self) -> None:
        """Each step's saving is the cost before it less the cost after it, so the rows add up to the whole dollar."""
        for scenario in SCENARIOS:
            with self.subTest(scenario.name):
                result = run(scenario).result
                self.assertEqual(sum(row.month for row in part_one(result)), result.today - after(result))

    def test_a_row_says_what_it_assumes_and_how_it_is_saved(self) -> None:
        """The quiet-hours cluster saves 332 + 166 on its machines, 83 and 83 at quiet times, and 117 on spot."""
        rows = part_one(result_of("aks-quiet-hours"))
        any_pool = "an app may run in any pool: a selector or a taint that names a pool ties no app to it"
        started = "a start-up step needs no more reserved than its app's running containers do; its limit stays"
        again = "you create these pods again once, and they then run on other machines"
        copies = "2 copies hold each app for 12 hours a day"
        minimum = "a minimum of 2 holds each app for 12 hours a day"
        spot = "20% of the machines, rounded up, run on spot: the ones where it saves the most"
        self.assertEqual(
            [(row.row, row.assumption, row.todo, row.month) for row in rows],
            [
                ("smaller pods, spare machines and one big pool", any_pool, DIRECT, 498),
                ("cheaper machine types", "", DIRECT, 0),
                ("start-up containers", started, DIRECT, 0),
                ("pods that nothing recreates", again, INDIRECT, 0),
                ("fewer copies at quiet times", copies, DIRECT, 83),
                ("autoscalers at quiet times", minimum, DIRECT, 83),
                ("machine disks on gp3", "", INDIRECT, 0),
                ("spot", spot, DIRECT, 117),
            ],
        )


class ClosedMachinesTest(unittest.TestCase):
    """A cluster whose machines stay as they are."""

    def test_gpu_machines_are_left_as_they_are_and_counted(self) -> None:
        """Four machines with a GPU, and a pod that asks for one: $664 stays, though one machine would hold every pod.

        The region's machine types are read for them all the same, since they say which types have a GPU.
        """
        gpu = {"nvidia.com/gpu": "1"}
        disks = with_disks()
        nodes = [aks_node(f"node-{number}") for number in range(1, 5)]
        for node in nodes:
            node["status"]["allocatable"].update(gpu)
        trainer = pod("shop", "train-1", "node-1", [container("app", {"cpu": "1", **gpu}, gpu)])
        objects = {**disks.objects, "nodes": nodes, "pods": [*disks.objects["pods"], trainer]}
        calls = d4s_reads("cluster-gpu", dataclasses.replace(disks, objects=objects), None)
        outcome = run(azure_scenario("aks-gpu", calls, D4S_PRICES))
        result = outcome.result.clusters[0]
        self.assertEqual(outcome.unused, [])
        self.assertEqual((result.today, result.after, result.gpu_machines), (664, 664, 4))
        self.assertEqual((result.workloads, result.cheaper_types), ((), ()))


class GpuTest(unittest.TestCase):
    """A cluster with GPU machines, whose apps each ask for a GPU, 1 CPU and 1 GiB, and peak at 900m and MiB."""

    def row(self, cluster: ClusterResult) -> Saving:
        """Give the row of the GPU machines."""
        return next(row for row in cluster.manual if row.row == "Cheaper GPU machines")

    def test_they_become_the_cheapest_size_with_the_same_gpus(self) -> None:
        """Two NC16as T4 v3 are 2 x (1,098.65 + 20) = 2,237.30 with their P10s, and the D4s v5 166: 2,403.

        No step lowers that, with the one that has no GPU the System one. Two NC4as T4 v3 are 2 x (480.34 + 20) =
        1,000.68: 2,237 - 1,001 = $1,236.
        """
        outcome = run(aks_gpu())
        cluster = outcome.result.clusters[0]
        self.assertEqual(outcome.unused, [])
        self.assertEqual((cluster.today, cluster.after, cluster.gpu_machines), (2403, 2403, 2))
        found = [(item.name, item.change, item.dollars) for item in self.row(cluster).items]
        self.assertEqual(found, [("gpu", "2 machines to Standard_NC4as_T4_v3", 1236)])
        self.assertEqual(self.row(cluster).unread, ())

    def test_an_eks_machine(self) -> None:
        """A g5.2xlarge is 884.76 + 5 = 889.76, and 888.88 with its root on gp3, $4.12: 890 to 889.

        A g5.xlarge is 734.38 + 4.12 = 738.50 then, $739: 889 - 739 = $150. Their spot prices aren't there.
        """
        outcome = run(eks_gpu())
        cluster = outcome.result.clusters[0]
        self.assertEqual(outcome.unused, [])
        self.assertEqual((cluster.today, cluster.after, cluster.gpu_machines), (890, 889, 1))
        found = [(item.name, item.change, item.dollars) for item in self.row(cluster).items]
        self.assertEqual(found, [("gpu", "1 machine to g5.xlarge", 150)])


class ArmTest(unittest.TestCase):
    """A cluster whose apps can move to ARM machines, after the customer's other steps."""

    def row(self, cluster: ClusterResult) -> Tuple[List[float], Tuple[str, ...]]:
        """Give what the row of ARM machines saves, and what couldn't be read for it."""
        (row,) = [row for row in cluster.manual if row.row == "ARM machines"]
        return [item.dollars for item in row.items], row.unread

    def test_an_aks_cluster(self) -> None:
        """The steps before leave $527: $166 for the System machine, 98 for two on spot, 14 and 3 x 83 for half a week.

        The System machine stays. A D4ps v5 is 109.50 + 20 = 129.50 with its P10, or 21.90 + 20 = 41.90 on spot: two on
        spot are 84, and three for half the week 194.25. So 166 + 84 + 194 + 14 = 458 is left, and $69 is saved.
        """
        for version in ("1.29.1", "1.30.4"):
            with self.subTest(version):
                outcome = run(aks_arm(version))
                self.assertEqual(outcome.unused, [])
                cluster = outcome.result.clusters[0]
                self.assertEqual([row.month for row in cluster.manual], [484, 249, 0, 0, 69, 0])
                self.assertEqual(self.row(cluster), ([69], ()))

    def test_an_aks_cluster_with_defender_on_an_old_kubernetes_takes_none(self) -> None:
        """The other steps save what they do, and the row says why."""
        cluster = run(aks_arm("1.29.0")).result.clusters[0]
        self.assertEqual([row.month for row in cluster.manual], [484, 249, 0, 0, 0, 0])
        self.assertEqual(self.row(cluster)[1], ("ARM machines need Kubernetes 1.30 with Defender",))

    def test_an_eks_cluster(self) -> None:
        """An m6i.xlarge is 146 + 5 = $151, and on spot with its root on gp3, $4.12, 58.40 + 4.12 = 62.52: $63.

        An m7g.xlarge is 132.79 + 5 without the two, and 43.80 + 4.12 = 47.92 with them, $48: $15.
        """
        outcome = run(eks_arm())
        cluster = outcome.result.clusters[0]
        self.assertEqual(outcome.unused, [])
        self.assertEqual((cluster.today, cluster.after, self.row(cluster)), (151, 63, ([15], ())))


class WindowsTest(unittest.TestCase):
    """A cluster with Windows machines, with a pod of 1 core on each."""

    def rows(self, cluster: ClusterResult) -> List[Tuple[str, str, float]]:
        """Give what the row of the Windows machines has: each pool's name, what changes and what that saves."""
        (row,) = [row for row in cluster.manual if row.row == "Spare Windows machines"]
        return [(item.name, item.change, item.dollars) for item in row.items]

    def test_they_cost_the_price_of_windows_and_go_to_one(self) -> None:
        """Each of three is 292 + 20 = $312 with its P10, and the Linux one $166: $1,102, which no step lowers.

        Their 3 cores are one machine's, so two go: $624.
        """
        outcome = run(aks_windows("None", 0.4))
        cluster = outcome.result.clusters[0]
        self.assertEqual(outcome.unused, [])
        self.assertEqual((cluster.today, cluster.after, cluster.windows_machines), (1102, 1102, 3))
        self.assertEqual(self.rows(cluster), [("win", "3 machines to 1", 624)])

    def test_a_licence_of_the_customers_own_leaves_the_price_of_linux(self) -> None:
        """All four are $166 then, $664, and two that go are $332."""
        cluster = run(aks_windows("Windows_Server", None)).result.clusters[0]
        self.assertEqual((cluster.today, cluster.after), (664, 664))
        self.assertEqual(self.rows(cluster), [("win", "3 machines to 1", 332)])

    def test_a_type_with_no_list_price_of_windows_leaves_them_out(self) -> None:
        """The cluster has the Linux machine's $166 alone, and the lines say why."""
        cluster = run(aks_windows("None", None)).result.clusters[0]
        self.assertEqual((cluster.today, cluster.after, cluster.windows_machines), (166, 166, 0))
        notes = {line.note for line in cluster.lines if line.hourly is None}
        self.assertEqual(notes, {"no Windows list price for Standard_D4s_v5 in westeurope"})

    def test_an_eks_cluster_prices_those_that_windows_alone_is_charged_for(self) -> None:
        """Two m6i.xlarge at $0.40 with a root of $5, 594, and one with SQL Server's licence, which is in no cost.

        On gp3 a root is $4.12: 592.24. The two's pods are one machine's, so the other goes: $296. The spot prices of
        Windows aren't read.
        """
        outcome = run(eks_windows())
        cluster = outcome.result.clusters[0]
        self.assertEqual(outcome.unused, [])
        self.assertEqual((cluster.today, cluster.after, cluster.windows_machines), (594, 592, 2))
        self.assertEqual(self.rows(cluster), [("win", "2 machines to 1", 296)])
        unread = [reason for row in cluster.manual for reason in row.unread]
        self.assertEqual(unread, ["Windows machines: their licence isn't priced"])
        lines = [(line.today, line.hourly, line.note, line.cost_today) for line in cluster.lines]
        self.assertEqual(lines, [(2, 0.4, "", 594), (1, None, "its licence isn't priced", 0)])


class VolumesNotReadTest(unittest.TestCase):
    """The cluster with disks, read with kubectl, with its volumes refused."""

    def test_the_pods_with_volume_claims_stay_and_the_others_join_them(self) -> None:
        """The web pods join the db pods, so two of four machines go, and the reason is named.

        A machine is $202.50 with its disk and what Defender for Containers charges for its vCPUs: $810 to $405.
        """
        cluster = only_cluster("aks-volumes-not-read")
        figures = [(step.name, step.before, step.after) for step in cluster.steps if step.saving]
        self.assertEqual(figures, [("Spare machines", 810, 405)])
        self.assertEqual(cluster.volumes, f"cannot list persistentvolumes: {ACCESS_DENIED}")

    def test_an_unbound_claim_on_one_machine_leaves_step_4_its_attach_limits(self) -> None:
        """db-0's claim is bound to no volume, so its machine takes no other disk; step 4's rule is still checked.

        db-0 stays, and db-1's disk can go on any other machine, so two machines hold the four pods: $664 to $332. The
        other one runs on spot: 166 + 49.20 is $215. Every CSINode says 8 disks, as a D4s v5's eight slots do.
        """
        disks = with_disks()
        claims = [claim("shop", "data-db-0", None), disks.objects["persistentvolumeclaims"][1]]
        cluster = dataclasses.replace(disks, objects={**disks.objects, "persistentvolumeclaims": claims})
        outcome = run(azure_scenario("aks-claim", d4s_reads("cluster-disks", cluster, None), D4S_PRICES))
        result = outcome.result.clusters[0]
        self.assertEqual((result.today, result.after), (664, 215))
        self.assertEqual((result.cheaper_types, result.volumes), ((), None))

    def test_no_reason_is_named_when_it_leaves_no_pod_in_place(self) -> None:
        """Only a DaemonSet's pod has a disk, and it stays on its machine whether its volume is known or not."""
        disk = {"name": "cache", "persistentVolumeClaim": {"claimName": "cache"}}
        owners = [owner("DaemonSet", "agent")]
        agent = pod("shop", "agent-1", "apps-1", [container("agent")], owners=owners, spec={"volumes": [disk]})
        apps = quiet_hours()
        cluster = dataclasses.replace(apps, objects={**apps.objects, "pods": [*apps.objects["pods"], agent]})
        calls = d4s_reads("cluster-quiet", cluster, (VOLUMES, REFUSED_VOLUMES))
        outcome = run(azure_scenario("aks-no-disks", calls, D4S_PRICES))
        self.assertIsNone(outcome.result.clusters[0].volumes)


class UnreadableListTest(unittest.TestCase):
    """A list that can't be read leaves out only what it prices or offers, and the reason ends with its cause."""

    def test_a_price_list_that_does_not_answer_prices_no_machine(self) -> None:
        """Each machine names the region's list and why it wasn't read."""
        cause = "the public price list (prices.azure.com) is not reachable"
        fetch = Fetch(MACHINE_PRICES.url, Failure("PriceListUnreachable", cause))
        outcome = run(dataclasses.replace(BY_NAME["aks-public"], fetches=(fetch, AZURE_PRICES)))
        (line,) = outcome.result.clusters[0].lines
        self.assertEqual((line.hourly, line.note), (None, f"price list not readable for westeurope: {cause}"))

    def test_refused_spot_prices_leave_the_regular_machines_priced(self) -> None:
        """The spot machines name the spot prices and why they weren't read; the others keep their price."""
        scenario = BY_NAME["eks-node-kinds"]
        (spot,) = (each for each in scenario.calls if "describe-spot-price-history" in each.argv)
        outcome = run(with_call(scenario, dataclasses.replace(spot, outcome=Completed(255, "", REFUSED_AWS))))
        lines = outcome.result.clusters[0].lines
        notes = {line.pool: (line.hourly, line.note) for line in lines if line.today}
        refused = (None, "spot prices not readable for eu-west-1: access denied")
        self.assertEqual((notes["apps-spot"], notes["workers-self"]), (refused, refused))
        self.assertEqual((notes["apps-on-demand"], notes["burst"]), ((0.1, ""), (0.2, "")))

    def test_machine_types_that_are_refused_count_no_cheaper_type(self) -> None:
        """Step 4 saves nothing, and names the region's machine types and why they weren't read."""
        outcome = run(with_call(BY_NAME["aks-public"], az_failure(SKUS_ARGS, REFUSED_AZURE)))
        (cluster,) = outcome.result.clusters
        self.assertEqual(cluster.cheaper_types, ("machine types not readable for westeurope: access denied",))
        self.assertEqual([step.saving for step in cluster.steps if step.name == "Cheaper machine types"], [0])


class ReadMethodTest(unittest.TestCase):
    """How a cluster is read follows from its settings alone."""

    def test_a_private_or_ip_limited_cluster_is_read_through_command_invoke(self) -> None:
        """Both clusters are read, and the run says it started command invoke in each."""
        for name in ("aks-private", "aks-authorized-ranges"):
            with self.subTest(name):
                outcome = run(BY_NAME[name])
                started = str(outcome.document["started"])
                self.assertEqual(len(outcome.result.clusters), 1)
                self.assertIn("az aks command invoke had already started in 1 cluster", started)

    def test_each_aks_cluster_not_read_is_named_with_why(self) -> None:
        """Each cluster that is not read is named, with the reason.

        Stopped, command invoke off, --no-invoke, Entra ID without kubelogin, and a record that can't be read.
        """
        cases = {
            "aks-stopped": {"cluster-stopped": STOPPED_REASON},
            "aks-run-command-off": {"cluster-private": INVOKE_OFF},
            "aks-no-invoke": {"cluster-private": NO_INVOKE, "cluster-ranges": NO_INVOKE},
            "aks-odd-records": {
                "cluster-odd": "its record can't be read: location is missing",
                NO_NAME: "its record can't be read: name is missing",
            },
            "aks-entra-without-kubelogin": {"cluster-entra": KUBELOGIN_MISSING},
        }
        for name, reasons in cases.items():
            with self.subTest(name):
                result = result_of(name)
                self.assertEqual({named.name: named.reason for named in result.not_assessed}, reasons)
                self.assertEqual(result.clusters, ())

    def test_each_eks_cluster_not_read_is_named_with_why(self) -> None:
        """A status other than ACTIVE or UPDATING and an API server out of reach are named."""
        result = result_of("eks-named")
        reasons = {named.name: named.reason for named in result.not_assessed}
        self.assertEqual(
            reasons,
            {
                "cluster-creating": "the cluster's status is CREATING",
                "cluster-private": PRIVATE_ENDPOINT,
                "cluster-public": UNREACHABLE,
            },
        )
        self.assertEqual([(scope.name, scope.reason) for scope in result.unread], [("us-east-1", "access denied")])


class AutoModeTest(unittest.TestCase):
    """A cluster whose machines EKS Auto Mode runs, which EC2's lists leave out."""

    def test_its_machines_cost_its_fee_too_on_spot_too_and_go_from_331_to_166_to_85_to_84_to_41(self) -> None:
        """An m6i.xlarge is $165.60 with its fee and its gp2 root, and an m6i.large $85.30; with a gp3 root 84.42.

        On spot that is $40.62. An m6i.large holds both pods once they reserve no more than they run with. The workload
        table goes by step 1, which frees nothing of the CPU they reserve to start.
        """
        cluster = only_cluster("eks-auto-mode")
        figures = [(step.name, step.before, step.after) for step in cluster.steps if step.saving]
        expected = [("Spare machines", 331, 166), ("Start-up containers", 166, 85), (GP3, 85, 84), ("Spot", 84, 41)]
        self.assertEqual(figures, expected)
        self.assertEqual([(each.name, each.cpu, each.share) for each in cluster.workloads], [("web", 0, 165)])
        self.assertEqual(cluster.cost_notes, ())


class NodeKindsTest(unittest.TestCase):
    """Each kind of EKS node is its own pool, priced as it is bought."""

    def test_each_kind_is_a_pool_and_fargate_is_not_a_machine(self) -> None:
        """Spot lines take the zones' average spot price; each node group drops a machine, and then every pod fits one.

        It is a spot machine, the cheapest per share: the other machines go, and neither spot pool gains one. At spot
        prices no other type costs less. No app has 3 copies, and the machine left runs spot already, so steps 4 to 8
        and 10 save nothing; its root volume costs 88 cents less on gp3. Smaller pods, spare machines and one big pool
        save 409 - 34 = 375, split 218 and 157.
        """
        cluster = only_cluster("eks-node-kinds")
        lines = [
            (line.kind, line.pool, line.machine_type, line.capacity, line.hourly, line.today, line.after)
            for line in cluster.lines
        ]
        self.assertEqual(
            lines,
            [
                ("Auto Scaling group", "workers-self", "m6i.large", "spot", 0.04, 1, 1),
                ("NodePool", "burst", "m6i.xlarge", "regular", 0.2, 1, 0),
                ("node group", "apps-on-demand", "m6i.large", "regular", 0.1, 2, 0),
                ("node group", "apps-spot", "m6i.large", "spot", 0.04, 2, 0),
            ],
        )
        figures = [(step.name, step.before, step.after) for step in cluster.steps]
        self.assertEqual(
            figures[2:],
            [
                ("One big pool", 297, 34),
                ("Cheaper machine types", 34, 34),
                ("One big pool", 34, 34),
                ("Start-up containers", 34, 34),
                ("Pods that nothing recreates", 34, 34),
                (FEWER, 34, 34),
                ("Autoscalers at quiet times", 34, 34),
                (GP3, 34, 33),
                ("Spot", 33, 33),
            ],
        )
        self.assertEqual((cluster.today, cluster.after, cluster.not_machines), (409, 33, 1))
        shares = {each.name: each.share for each in cluster.workloads}
        self.assertEqual(shares, {"report": 0, "tools": 0, "web": 218, "worker": 157})

    def test_where_the_instances_are_refused_only_the_node_that_needs_its_own_has_no_price(self) -> None:
        """The self-managed node is named with the reason; the rest go from 350 to the spot machine's 29.

        Their own volumes aren't known either, so they cost their prices alone.
        """
        cluster = only_cluster("eks-instances-refused")
        unpriced = [(line.kind, line.pool, line.note) for line in cluster.lines if line.hourly is None]
        self.assertEqual(unpriced, [("node", "self-1", "could not read its EC2 instance: access denied")])
        self.assertEqual((cluster.today, cluster.after), (350, 29))
        self.assertEqual(cluster.cost_notes, ("machine disks not readable: access denied",))
        self.assertEqual([(step.before, step.after) for step in cluster.steps][1:4], [(350, 248), (248, 29), (29, 29)])
