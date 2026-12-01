"""Made-up estates for the whole command: what each signed-in cloud covers, and what both parts read in it.

Each estate joins the Kubernetes and disk scenarios' answers under the scope reads that open a run, with the options
zoorik assess is run with. The shared reads (an AWS region's clusters, instances, volumes, instance types and EBS
prices, and an Azure region's Compute SKUs and disk prices) are answered once, as the run makes them once for both
parts.
"""

from dataclasses import dataclass, replace
from typing import Dict, List, Optional, Sequence, Tuple

from tests.replay import estate_clusters
from tests.replay.account import (
    ACCOUNT_DISK_PRICES,
    BATCH,
    BATCH_VOLUME,
    BUILD,
    BUILD_DISK,
    D4PS_ITEM,
    D8AS_ITEM,
    D8AS_SIZE,
    D8S_ITEMS,
    D8S_SIZE,
    FREE_DISK,
    FREE_VOLUME,
    NODES,
    STOPPED,
    aws_bill,
    azure_account,
    azure_bill,
    ec2_list,
    instance_use,
    on_instance,
    spot_group,
    started,
    vm_series,
    vm_use,
)
from tests.replay.balancers import balancer_list, ingress_balancer, shared_reads
from tests.replay.clusters import Cluster, direct_calls, top
from tests.replay.disks import (
    AWS_KERNEL,
    AZURE_PRICES,
    HOUR_ONE,
    LINUX_DISKS,
    LINUX_VM,
    NITRO_TYPE,
    XEN_TYPE,
    attached,
    cloudwatch,
    declined,
    disk_row,
    ebs_prices,
    graph_args,
    guest_output,
    hour,
    linux_vm,
    monitor,
    root_volume,
    skus,
    ssm_online,
    ssm_read,
    types_call,
    vm_row,
    volume,
)
from tests.replay.kubernetes import (
    CLUSTER_FEES,
    D4S_ITEMS,
    EC2_TYPES,
    F4S_ITEMS,
    MACHINE_PRICES,
    PRIVATE,
    aks_list,
    aks_list_refused,
    aks_private,
    aks_public,
    aks_record,
    aks_run_command_off,
    credentials,
    eks_node_kinds,
    instance_types,
    kubeconfig,
    machine_prices,
    pool_vms,
    region_volumes,
    set_machine,
)
from tests.replay.recording import Call, Fetch
from tests.replay.scenarios import (
    ACCOUNT,
    EU,
    FACTS,
    GROUP,
    NO_CLI,
    SUB,
    TENANT,
    US,
    Json,
    Scenario,
    aws_call,
    aws_failure,
    az_call,
    az_failure,
    instance,
)
from tests.replay.unused import AZURE_UNUSED, aws_unused, azure_resources, azure_unused_prices, network_balancer
from zoorik.cloud.azure import MANAGED_GROUPS_QUERY, SET_VM_QUERY, SUBSCRIPTIONS_QUERY
from zoorik.kubectl.objects import KINDS, OPTIONAL_KINDS
from zoorik.kubectl.usage import SampleWindow
from zoorik.system.env import EnvFacts

# The default window: 5 minutes, so a cluster read directly answers eleven kubectl top samples.
FIVE_MINUTES = SampleWindow(5)
ONE_SAMPLE = ("--sample-minutes", "0")
# Azure Cloud Shell sets ACC_CLOUD.
CLOUD_SHELL = replace(FACTS, env=EnvFacts("PROD", None, None))
NOT_SIGNED_IN_AZURE = "ERROR: Please run 'az login' to setup account.\n"
NOT_SIGNED_IN_AWS = 'Unable to locate credentials. You can configure credentials by running "aws configure".\n'
REFUSED_GRAPH = (
    "ERROR: (AuthorizationFailed) The client does not have authorization to perform action "
    "'Microsoft.ResourceGraph/resources/read' over scope '/subscriptions/sub-one'.\n"
)
# The report name a run started at 09:30 on 5 January 2026 takes first.
FIRST_NAME = "zoorik-assessment-20260105-0930.pdf"
# An instance with a gp2 data volume of 500 GB, beside the EKS cluster's machines; it is in the disk part.
DISK_INSTANCE = started(instance(7, "m6i.2xlarge", [("/dev/sdf", "vol-07")]))
# The Ingresses of cluster-eks, with a load balancer each.
INGRESSES = ("cart", "web")
DISK_INSTANCE_VOLUMES = (on_instance(root_volume(7), 7, own=True), on_instance(volume("vol-07", "gp2", 500, 1500), 7))
# What CloudWatch counts of a volume in its busiest minute.
BUSY = (6000.0, 6000.0, 600e6, 300e6)


@dataclass(frozen=True)
class Estate:
    """A made-up estate for the whole command: its scenario, the options, and the files its report folder holds."""

    scenario: Scenario
    options: Tuple[str, ...] = ()
    existing: Tuple[str, ...] = ()

    @property
    def name(self) -> str:
        """Name the estate as its scenario."""
        return self.scenario.name


def azure_signed_in() -> List[Call]:
    """Make az's answers for the signed-in directory, with its one enabled subscription."""
    account = {
        "id": SUB,
        "name": "subscription-one",
        "tenantId": TENANT,
        "state": "Enabled",
        "tenantDisplayName": "Directory One",
        "tenantDefaultDomain": "one.example.test",
    }
    return [az_call(["account", "show"], {"tenantId": TENANT}), az_call(["account", "list"], [account])]


def aws_signed_in() -> List[Call]:
    """Make aws's answers for the signed-in account, with its one enabled region."""
    return [
        aws_call(["sts", "get-caller-identity", "--region", US], {"Account": ACCOUNT}),
        aws_call(["ec2", "describe-regions", "--query", "Regions[].RegionName", "--region", US], [EU]),
    ]


def disk_instance_reads() -> List[Call]:
    """Make the disk part's answers for DISK_INSTANCE after a yes: 100 GB used, so its pool goes on gp3.

    As the self-managed node's: two gp3 volumes of 58 GiB, 9.28 a month against the gp2's 50, a saving of 40.72.
    The region's instances are answered with the EKS cluster's, since every part takes them from one read.
    """
    printed = guest_output("V", [("vol-07", ["/data"])], {"/data": 100}, AWS_KERNEL)
    roots: Dict[str, Sequence[float]] = {f"vol-root-{number:02}": () for number in range(1, 9)}
    return [
        types_call(),
        ssm_online(["i-07"]),
        *ssm_read("i-07", printed),
        cloudwatch({**roots, "vol-07": BUSY, "vol-root-09": BUSY}),
        *ebs_prices(),
    ]


def answered_once(calls: Sequence[Call], shared: Sequence[Call]) -> List[Call]:
    """Give calls with each shared call in place of the calls of its key: a read the run makes once for both parts."""
    keys = {each.key for each in shared}
    return [*(each for each in calls if each.key not in keys), *shared]


def scenario(
    name: str,
    calls: Sequence[Call],
    fetches: Sequence[Fetch] = (),
    answers: Sequence[Optional[bool]] = (),
    installed: Sequence[str] = ("az",),
) -> Scenario:
    """Make a run outside Cloud Shell with the programs installed, answered with calls, fetches and answers."""
    return Scenario(name, FACTS, frozenset(installed), tuple(calls), tuple(fetches), tuple(answers))


def azure_reads(
    calls: Sequence[Call], vms: Sequence[Json] = (), disks: Sequence[Json] = (), nodes: Sequence[str] = ()
) -> List[Call]:
    """Give the answers of a run signed in to Azure: calls, and those of the account part, each shared read once.

    vms and disks are the subscription's, and nodes its clusters' machines. Its bill is empty.
    """
    shared = [*azure_account(vms, disks, nodes)]
    return answered_once([*azure_signed_in(), *calls, azure_bill()], shared)


def whole_estate(name: str = "whole-estate", options: Tuple[str, ...] = ()) -> Estate:
    """Make both clouds, read over the default window: five clusters, and VMs and disks; a yes for each cloud's VMs.

    Kubernetes: the public AKS cluster's $830 to $498, $432, $288, then $244, the EKS cluster's $409 to $297, $34, then
    $33, and estate_clusters' $1,660 to $1,122, $996 to $172 and $1,909 to $1,887: $5,804 to $3,458. Smaller pods, spare
    machines and one big pool save 332 + 375 + 166 + 332 = $1,205, cheaper machine types 66 + 197 + 66 + 22 = $351,
    start-up containers $288, the bare pod $22, fewer copies at quiet times $144, the autoscaler $72, machine disks on
    gp3 $1 and spot 44 + 175 + 44 = $263. Disks: the Azure VM's $200 to $24 and the instance's $50 to $9, so $250 to
    $33, a saving of $217. Page 1: $6,054 to $3,491, a saving of $2,563, 42% of the cost today.

    The manual steps:
    - Those on estate_clusters, and ARM machines in place of the public cluster's two that are off at quiet times, one
      of them on spot: 0.5 x (144.10 + 56.50) is 100.30, and 0.5 x (136.80 + 41.90) 89.35. Broken pods and jobs $421, an
      autoscaler $216, a Windows machine $312, a GPU one $619, ARM 40 + 11 + 7 = $58, cluster fees $73 and support $365.
    - vm-build and i-09 aren't production and ran all of the window: vm-build, on the cheaper types below, 0.16 x (730 -
      260.71) = 75.09, and i-09 0.20 x 469.29 = 93.86. With cluster-dev's 576 it is $745.
    - A 1-year commitment to a regular machine of three AKS clusters and to vm-one: today's reservation pays for 84 of
      168 hours at 0.40, 146 a month, of the three's 3 x 0.17 x 730 = 372.30, whose share is the largest. Of the 226.30
      left a commitment saves 0.06 / 0.17, 79.87, of vm-one's 0.40 x 730 = 292 0.14 / 0.40, 102.20, and to i-07 (0.40 -
      0.28) x 730 = 87.60: $270.
    - The EKS cluster's two Ingresses can share a load balancer: 730 x 0.0252 = 18.40 for the one that goes, $18.
    - The EKS cluster's pod on Fargate asks for 0.5 vCPU and 2 GB, and needs 0.25 and 0.5 with room for its peak: 730 x
      (0.5 x 0.04048 + 2 x 0.004445) = 21.26, less 730 x (0.25 x 0.04048 + 0.5 x 0.004445) = 9.01, is $12.
    - Two machines never joined their clusters, 146 + 73 = $219.
    - A P10 and a gp2 of 100 GB are attached to nothing, 20 + 10 = $30.
    - vm-build's OS disk, a P15, does what a P10 does, 40 - 20 = 20, and i-09's root of 200 GB goes from gp2 to gp3,
      200 x 0.02 = 4: $24. The root of i-01, a node that no tag tells, is in the cluster's gp3 row alone.
    - The OS disk on an E10 does 2 operations a second, 5.256 million a month at 0.002 for 10,000, 1.05: 40 - 10 - 1.05
      is 28.95, 8.95 more than as a P10: $9.
    - vm-stopped is shut down and still charged for, 0.20 x 730 = $146.
    - vm-build needs 2 vCPUs x 30% more and 8 GiB x 30% more of its D8s v5's 8 and 32, which a D4s v5 has: 0.20 x 730 =
      $146. Rebuilt for ARM on a D4ps v5 it saves 0.04 x 730 = $29 more.
    - Nothing uses an address, 0.005 x 730 = 3.65, and a NAT gateway, 0.045 x 730 = 32.85, on Azure, and an address,
      3.65, and a load balancer, 0.0252 x 730 = 18.40, on AWS: 58.55, $59.
    """
    others = (BUILD, STOPPED)
    others_azure = estate_clusters.made(FIVE_MINUTES)
    clusters_azure = aks_public(FIVE_MINUTES, estate_clusters.records())
    clusters_aws = eks_node_kinds(FIVE_MINUTES, [DISK_INSTANCE, BATCH])
    disks_azure = linux_vm(*(str(each["name"]) for each in others))
    vms = {"vm-one": vm_series(90, 4), "vm-build": vm_series(20, 24), "vm-stopped": None}
    public = [set_machine(f"node-{number}") for number in range(1, 7)]
    quiet = {f"i-0{number}": None for number in (*range(1, 7), 8)}
    reads = [
        *aws_signed_in(),
        *clusters_azure.calls,
        *estate_clusters.reads(others_azure),
        *clusters_aws.calls,
        balancer_list(*map(ingress_balancer, INGRESSES), network_balancer("balancer-idle")),
        *shared_reads(INGRESSES),
        *disks_azure.calls,
        *disk_instance_reads(),
        vm_use(vms),
        *instance_use({**quiet, "i-07": 90.0, "i-09": 20.0}),
        spot_group("workers-self"),
        *aws_unused("balancer-idle"),
        *aws_bill(
            used=[(("EU-BoxUsage:m6i.2xlarge", "RunInstances"), "168", "Hrs", "60.48")],
            disks=[(("EBS:VolumeUsage.gp2",), "1000", "GB-Month", "100")],
        ),
    ]
    bill = azure_bill(
        (126.0, 420.0, "OnDemand", "meter-d8s"),
        (25.2, 84.0, "Reservation", "meter-d8s"),
        (42.0, 2.3333333333, "OnDemand", "meter-p10"),
    )
    shared = [
        bill,
        azure_resources(*AZURE_UNUSED),
        skus(*estate_clusters.SIZES, D8S_SIZE),
        az_call(graph_args(MANAGED_GROUPS_QUERY), {"data": [NODES, *estate_clusters.node_groups(others_azure)]}),
        az_call(graph_args(SET_VM_QUERY), {"data": [*public, *estate_clusters.set_machines(others_azure)]}),
        instance_types(*EC2_TYPES, NITRO_TYPE, XEN_TYPE),
        region_volumes(*DISK_INSTANCE_VOLUMES, BATCH_VOLUME, FREE_VOLUME),
        ec2_list(),
        *ebs_prices(),
    ]
    calls = azure_reads(reads, [LINUX_VM, *others], [*LINUX_DISKS, BUILD_DISK, FREE_DISK])
    machines = machine_prices(*D4S_ITEMS, *F4S_ITEMS, *D8S_ITEMS, D4PS_ITEM, *estate_clusters.ITEMS)
    prices = [machines, ACCOUNT_DISK_PRICES, CLUSTER_FEES, *azure_unused_prices()]
    run = scenario(name, answered_once(calls, shared), prices, (True, True), ("az", "aws", "kubectl"))
    return Estate(run, options)


def clusters_only() -> Estate:
    """Make the public AKS cluster in Azure Cloud Shell, one sample: no VM with data disks, so no Disks pages.

    A 1-year commitment to the regular machine it keeps saves (0.17 - 0.11) x 730 = $44 a month.
    """
    clusters = aks_public()
    calls = azure_reads(clusters.calls, nodes=[f"node-{number}" for number in range(1, 7)])
    run = replace(scenario("clusters-only", calls, clusters.fetches, installed=("az", "kubectl")), facts=CLOUD_SHELL)
    return Estate(run, ONE_SAMPLE)


def disks_only(name: str = "disks-only") -> Estate:
    """Make the Azure VM with a P30 and a P20, read after a yes, in a subscription with no cluster.

    A 1-year commitment to it saves (0.40 - 0.26) x 730 = $102 a month. As a D8as v5 it would cost 0.36 x 730, $29 less,
    but that size has half the disk speed, and the pool that replaces the VM's disks may use all it has today.
    """
    disks = linux_vm()
    reads = azure_reads([aks_list(), *disks.calls, vm_use({"vm-one": vm_series(90, 4)})], [LINUX_VM], LINUX_DISKS)
    calls = answered_once(reads, [skus(D8S_SIZE, D8AS_SIZE)])
    prices = machine_prices(*D8S_ITEMS, D8AS_ITEM)
    return Estate(scenario(name, calls, (*disks.fetches, prices), disks.answers))


def nothing_to_save() -> Estate:
    """Make a VM with a P30, $130 a month, in which a "no" reads nothing: it has no saving, and did nothing since."""
    disks = declined()
    vms, rows = [vm_row("vm-one", [attached(0, "data-one", 1024)])], [disk_row("data-one", 1024, "P30")]
    busy = [hour(HOUR_ONE, (2500, 2000), (90e6, 60e6))]
    calls = [aks_list(), *disks.calls, *monitor({"vm-one": {0: busy}}), vm_use({"vm-one": None})]
    prices = (*disks.fetches, machine_prices(*D8S_ITEMS))
    return Estate(scenario("nothing-to-save", azure_reads(calls, vms, rows), prices, disks.answers))


def nothing_found() -> Estate:
    """Make a subscription with no cluster and no VM: nothing to report, and nothing failed."""
    return Estate(scenario("nothing-found", answered_once([*azure_signed_in(), aks_list()], azure_account())))


def nothing_readable() -> Estate:
    """Make a subscription whose cluster list and Resource Graph are refused: nothing to report, and both failed."""
    refused = az_failure(graph_args(SUBSCRIPTIONS_QUERY), REFUSED_GRAPH)
    return Estate(scenario("nothing-readable", [*azure_signed_in(), *aks_list_refused().calls, refused]))


def manual_only() -> Estate:
    """Make a subscription whose one cluster can't be read: no cost today, and $365 a month of long-term support."""
    clusters = aks_run_command_off()
    prices = (*clusters.fetches, MACHINE_PRICES, AZURE_PRICES)
    return Estate(scenario("manual-only", azure_reads(clusters.calls), prices))


def no_machines() -> Estate:
    """Make a subscription whose one cluster has no machine and no app: long-term support costs 730 x 0.60 = $438."""
    name = "cluster-empty"
    record = aks_record(name, sku={"name": "Base", "tier": "Premium"}, supportPlan="AKSLongTermSupport")
    cluster = Cluster({kind.name: [] for kind in (*KINDS, *OPTIONAL_KINDS)}, (top(),))
    reads = direct_calls(cluster, kubeconfig=kubeconfig("aks", SUB, GROUP, name))
    calls = azure_reads([aks_list(record), credentials(name), *reads, pool_vms()])
    prices = [CLUSTER_FEES, MACHINE_PRICES, AZURE_PRICES]
    return Estate(scenario("no-machines", calls, prices, installed=("az", "kubectl")), ONE_SAMPLE)


def signed_out() -> Estate:
    """Make both CLIs installed and neither signed in."""
    calls = [
        az_failure(["account", "show"], NOT_SIGNED_IN_AZURE),
        aws_failure(["sts", "get-caller-identity", "--region", US], NOT_SIGNED_IN_AWS),
    ]
    return Estate(scenario("signed-out", calls, installed=("az", "aws")))


def no_invoke() -> Estate:
    """Make the public AKS cluster beside a private one under --no-invoke: the private one is named, not read."""
    clusters = aks_public(others=[aks_record("cluster-private", apiServerAccessProfile=PRIVATE)])
    calls = azure_reads(clusters.calls, nodes=[f"node-{number}" for number in range(1, 7)])
    return Estate(
        scenario("no-invoke", calls, clusters.fetches, installed=("az", "kubectl")), ("--no-invoke", *ONE_SAMPLE)
    )


def existing_report() -> Estate:
    """Make the disks-only estate with a report of the same minute in the folder: the new one takes -2."""
    return replace(disks_only("existing-report"), existing=(FIRST_NAME,))


def invoked_cluster() -> Estate:
    """Make a private AKS cluster, read through command invoke over one sample, and no VM."""
    clusters = aks_private()
    calls = azure_reads(clusters.calls, nodes=["node-one"])
    return Estate(scenario("invoked-cluster", calls, clusters.fetches), ONE_SAMPLE)


# The estates whose whole run a golden holds.
GOLDEN = (
    whole_estate(),
    clusters_only(),
    disks_only(),
    nothing_to_save(),
    nothing_found(),
    nothing_readable(),
    manual_only(),
    Estate(NO_CLI),
    signed_out(),
    no_invoke(),
    whole_estate("anonymize", ("--anonymize",)),
    existing_report(),
)
