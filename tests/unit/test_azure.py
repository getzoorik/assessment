"""Azure through az."""

import json
import os
from datetime import datetime, timezone
from typing import Dict, FrozenSet, List, Optional, Tuple, Type

from tests.replay.recording import Call
from tests.unit.clis import CloudTestCase, answer, az, failing
from zoorik.cloud.azure import (
    CLUSTERS_TIMEOUT,
    CONTAINERS_QUERY,
    DISK_QUERY,
    GRAPH_URL,
    MANAGED_GROUPS_QUERY,
    POOL_VMS_QUERY,
    RUN_COMMAND_TIMEOUT,
    SKUS_TIMEOUT,
    SUBSCRIPTIONS_QUERY,
    VM_QUERY,
    AccessProfile,
    AksCluster,
    AksSku,
    AzureCli,
    ComputeSku,
    Container,
    DataDiskRef,
    DiskRecord,
    ManagedGroup,
    MetricPoint,
    OtherDirectory,
    PoolVm,
    Subscription,
    VmRecord,
)
from zoorik.cloud.cli import Window, kubeconfig_file
from zoorik.cloud.fields import Listed
from zoorik.cloud.started import StartedCommands
from zoorik.errors import AccessDenied, AssessmentError, CommandFailed, CommandTimedOut, NotSignedIn, UnexpectedResponse

SIGNED_OUT = "ERROR: Please run 'az login' to setup account."
VM_ID = "/subscriptions/sub-one/resourceGroups/group-one/providers/Microsoft.Compute/virtualMachines/vm-one"
SET_ID = "/subscriptions/sub-one/resourceGroups/group-one/providers/Microsoft.Compute/availabilitySets/set-one"
DISK_ID = "/subscriptions/sub-one/resourceGroups/group-one/providers/Microsoft.Compute/disks/disk-one"


def account(sub: str, name: str, tenant: str) -> Dict[str, object]:
    """Make one subscription of az account list."""
    return {"id": sub, "name": name, "tenantId": tenant, "state": "Enabled", "isDefault": False}


def no_subscriptions(tenant: str) -> Dict[str, object]:
    """Make the account az lists for a directory signed in to without subscriptions."""
    return account(tenant, "N/A(tenant level account)", tenant)


def vm_row(name: str, **changes: object) -> Dict[str, object]:
    """Make a VM's Resource Graph row: a running Linux VM in zone 2 with no data disks, with changes."""
    row: Dict[str, object] = {
        "id": f"/subscriptions/sub-one/{name}",
        "name": name,
        "resourceGroup": "group-one",
        "subscriptionId": "sub-one",
        "location": "westeurope",
        "zones": ["2"],
        "size": "Standard_D4s_v5",
        "osType": "Linux",
        "power": "PowerState/running",
        "availabilitySet": "",
        "dataDisks": [],
    }
    row.update(changes)
    return row


def disk_row(disk: str, **changes: object) -> Dict[str, object]:
    """Make a managed disk's Resource Graph row: a P10 with no performance figures, with changes."""
    row: Dict[str, object] = {
        "id": disk,
        "subscriptionId": "sub-one",
        "location": "westeurope",
        "sku": "Premium_LRS",
        "tier": "P10",
        "sizeGb": 128,
        "iops": None,
        "mbps": None,
        "ade": None,
        "maxShares": None,
    }
    row.update(changes)
    return row


# The pools of a cluster with node auto-provisioning, as az aks list gives them: two of scale sets, one of them empty,
# and the one AKS keeps for the machines it provisions, which has no count, size or max pods.
NAP_POOLS: List[Dict[str, object]] = [
    {
        "name": "system",
        "type": "VirtualMachineScaleSets",
        "mode": "System",
        "vmSize": "Standard_D4s_v5",
        "count": 1,
        "maxPods": 110,
        "nodeTaints": ["CriticalAddonsOnly=true:NoSchedule"],
        "powerState": {"code": "Running"},
        "provisioningState": "Succeeded",
    },
    {
        "name": "batch",
        "type": "VirtualMachineScaleSets",
        "mode": "User",
        "vmSize": "Standard_D8s_v5",
        "count": 0,
        "maxPods": 60,
        "nodeTaints": None,
        "powerState": {"code": "Running"},
        "provisioningState": "Succeeded",
    },
    {
        "name": "aksmanagedap",
        "type": "VirtualMachines",
        "mode": "Machines",
        "vmSize": None,
        "count": None,
        "maxPods": None,
        "nodeTaints": None,
        "powerState": {"code": "Running"},
        "provisioningState": "Succeeded",
        "eTag": "etag-one",
    },
]


def cluster(**changes: object) -> Dict[str, object]:
    """Make one record of az aks list, with changes."""
    record: Dict[str, object] = {
        "name": "cluster-one",
        "resourceGroup": "group-one",
        "location": "westeurope",
        "powerState": {"code": "Running"},
        "kubernetesVersion": "1.30.4",
        "apiServerAccessProfile": {"enablePrivateCluster": True, "disableRunCommand": False},
        "aadProfile": {"managed": True},
        "agentPoolProfiles": NAP_POOLS[:2],
        "provisioningState": "Succeeded",
        "nodeResourceGroup": "nodes-one",
        "sku": {"name": "Base", "tier": "Standard"},
        "supportPlan": "KubernetesOfficial",
        "tags": {"env": "dev"},
    }
    record.update(changes)
    return record


def without(record: Dict[str, object], key: str) -> Dict[str, object]:
    """Give record with key left out."""
    return {name: value for name, value in record.items() if name != key}


def graph_call(query: str, subscriptions: List[str], page: object, token: str = "") -> Call:
    """Make one Resource Graph call over subscriptions, for the page after token, and its answer."""
    options: Dict[str, object] = {"$top": 1000, "resultFormat": "objectArray"}
    if token:
        options = {**options, "$skipToken": token}
    body = json.dumps({"subscriptions": subscriptions, "query": query, "options": options})
    return answer(az("rest", "--method", "post", "--url", GRAPH_URL, "--body", body), page)


def rest_get(url: str, page: object) -> Call:
    """Make one az rest GET of url, and its answer."""
    return answer(az("rest", "--method", "get", "--url", url), page)


def invoked(state: str, *, logs: Optional[str] = None, reason: Optional[str] = None) -> Dict[str, object]:
    """Make az aks command invoke's answer for a command in state."""
    return {"id": "run one", "provisioningState": state, "exitCode": None, "logs": logs, "reason": reason}


def invoke_call(script: str, value: Dict[str, object]) -> Call:
    """Make the command invoke of script in cluster-one, and its answer."""
    where = ("--subscription", "sub-one", "--resource-group", "group-one", "--name", "cluster-one")
    return answer(az("aks", "command", "invoke", *where, "--command", script), value)


def result_call(value: Dict[str, object]) -> Call:
    """Make one read of the result of cluster-one's command, and its answer."""
    cluster_id = "/subscriptions/sub-one/resourceGroups/group-one/providers/Microsoft.ContainerService/managedClusters"
    return rest_get(f"{cluster_id}/cluster-one/commandResults/run%20one?api-version=2025-07-01", value)


class ScopeTest(CloudTestCase):
    """The account scope."""

    def scope_calls(self, accounts: List[Dict[str, object]]) -> List[Call]:
        """Make the two account calls, signed in to the directory tenant-home."""
        return [
            answer(az("account", "show"), {"tenantId": "tenant-home", "id": "sub-one"}),
            answer(az("account", "list"), accounts),
        ]

    def test_signed_out_is_named_as_the_run_prints_it(self) -> None:
        """A signed-out az fails the scope as NotSignedIn, which the run prints as its Azure line."""
        host, _ = self.host([failing(az("account", "show"), SIGNED_OUT)])
        with self.assertRaises(NotSignedIn) as raised:
            AzureCli(host, StartedCommands()).scope()
        self.assertEqual(f"Azure: {raised.exception}", "Azure: not signed in to Azure; run az login")

    def test_the_subscriptions_of_the_signed_in_directory_are_read(self) -> None:
        """They are sorted by name; a directory's own account is no subscription, of this directory or of another."""
        accounts = [
            account("sub-two", "Beta", "tenant-home"),
            no_subscriptions("tenant-home"),
            account("sub-one", "Alpha", "tenant-home"),
            no_subscriptions("tenant-other"),
        ]
        host, runner = self.host(self.scope_calls(accounts))
        scope = AzureCli(host, StartedCommands()).scope()
        self.assertEqual(
            scope.subscriptions,
            (Subscription("sub-one", "Alpha", "tenant-home"), Subscription("sub-two", "Beta", "tenant-home")),
        )
        self.assertEqual(scope.elsewhere, ())
        self.assertEqual(runner.argvs, [az("account", "show"), az("account", "list")])

    def test_other_directories_are_named_once_each(self) -> None:
        """Subscriptions of other directories are not read; each directory is named once, with how to add it."""
        accounts = [
            account("sub-one", "Alpha", "tenant-home"),
            account("sub-away", "Echo", "tenant-other"),
            account("sub-away-two", "Foxtrot", "tenant-other"),
            account("sub-far", "Golf", "tenant-third"),
        ]
        host, _ = self.host(self.scope_calls(accounts))
        scope = AzureCli(host, StartedCommands()).scope()
        self.assertEqual(scope.subscriptions, (Subscription("sub-one", "Alpha", "tenant-home"),))
        self.assertEqual([other.tenant for other in scope.elsewhere], ["tenant-other", "tenant-third"])
        self.assertEqual(
            [other.note for other in scope.elsewhere],
            [
                "2 subscriptions in another Azure directory; to include them, run az login --tenant tenant-other "
                "and run this again",
                "1 subscription in another Azure directory; to include it, run az login --tenant tenant-third "
                "and run this again",
            ],
        )
        self.assertEqual(
            scope.elsewhere[1],
            OtherDirectory("tenant-third", (Subscription("sub-far", "Golf", "tenant-third"),)),
        )

    def test_the_directory_is_named_by_its_name_and_domain_else_its_id(self) -> None:
        """The directory is labelled by its name and domain from az account list, else by its id."""
        named = {**account("sub-one", "Alpha", "tenant-home"), "tenantDisplayName": "Example"}
        with_domain = {**named, "tenantDefaultDomain": "example.test"}
        for accounts, label in (
            ([with_domain], "Example (example.test)"),
            ([named], "Example"),
            ([{**no_subscriptions("tenant-home"), "tenantDisplayName": "Example"}], "Example"),
            ([account("sub-one", "Alpha", "tenant-home")], "tenant-home"),
        ):
            host, _ = self.host(self.scope_calls(accounts))
            self.assertEqual(AzureCli(host, StartedCommands()).scope().label, label)


class ClusterTest(CloudTestCase):
    """AKS records, credentials and command invoke."""

    def listed(self, *records: Dict[str, object]) -> Listed[AksCluster]:
        """List the clusters of sub-one from records."""
        host, runner = self.host([answer(az("aks", "list", "--subscription", "sub-one"), list(records))])
        clusters = AzureCli(host, StartedCommands()).clusters("sub-one")
        self.assertEqual(runner.runs[0][1], CLUSTERS_TIMEOUT)
        return clusters

    def read(self, *records: Dict[str, object]) -> List[AksCluster]:
        """Read the clusters of sub-one from records, all of which must read."""
        clusters = self.listed(*records)
        self.assertEqual(clusters.unreadable, ())
        return list(clusters.read)

    def test_a_cluster_record_is_read_in_full(self) -> None:
        """Every field the run uses comes from the record."""
        self.assertEqual(
            self.read(cluster()),
            [
                AksCluster(
                    subscription="sub-one",
                    name="cluster-one",
                    resource_group="group-one",
                    location="westeurope",
                    power="Running",
                    access=AccessProfile(private_cluster=True, authorized_ip_ranges=None, run_command_disabled=False),
                    entra_id=True,
                    tags={"env": "dev"},
                    sku=AksSku("Base", "Standard"),
                    support_plan="KubernetesOfficial",
                    machines=1,
                    states=("Succeeded", "Succeeded", "Succeeded"),
                    node_group="nodes-one",
                    stopping_pools=frozenset(),
                    spot_pools=frozenset(),
                )
            ],
        )

    def test_what_a_cluster_pays_for_may_be_left_out(self) -> None:
        """Every field of it is optional: without it the record still reads, and says nothing of what it pays."""
        bare = cluster(sku=None, supportPlan=None, tags=None, provisioningState=None, agentPoolProfiles=None)
        empty = cluster(sku={}, agentPoolProfiles=[{"name": "odd"}], tags={"env": None, "team": "one"})
        found = self.read(bare, without(empty, "provisioningState"))
        self.assertEqual([each.sku for each in found], [AksSku("", "")] * 2)
        self.assertEqual([each.support_plan for each in found], ["", "KubernetesOfficial"])
        self.assertEqual([each.machines for each in found], [0, 0])
        self.assertEqual([each.states for each in found], [("",), ("", "")])
        self.assertEqual([each.tags for each in found], [{}, {"team": "one"}])
        self.assertEqual([each.node_group for each in found], ["nodes-one"] * 2)
        (unnamed,) = self.read(without(cluster(), "nodeResourceGroup"))
        self.assertEqual(unnamed.node_group, "")

    def test_what_a_cluster_pays_for_never_hides_the_cluster(self) -> None:
        """A field of it of another type says nothing, and so does a pool that isn't one; the cluster still reads."""
        for odd in (True, 3, "odd", ["odd"], {"name": ["odd"], "tier": 1}):
            fields = ("sku", "provisioningState", "nodeResourceGroup", "supportPlan", "agentPoolProfiles", "tags")
            with self.subTest(odd):
                self.read(cluster(**{field: odd for field in fields}))
                self.read(cluster(agentPoolProfiles=[odd, {key: odd for key in NAP_POOLS[0]}]))
        pools = [{"name": "one", "count": "3", "provisioningState": 1, "scaleDownMode": []}, None, NAP_POOLS[0]]
        (found,) = self.read(cluster(agentPoolProfiles=pools, sku=[], supportPlan=1))
        self.assertEqual((found.machines, found.states), (1, ("Succeeded", "", "Succeeded")))
        self.assertEqual((found.sku, found.support_plan, found.stopping_pools), (AksSku("", ""), "", frozenset()))

    def test_the_machines_of_every_pool_are_added(self) -> None:
        """1 and 4 machines are 5; the pool of node auto-provisioning gives no count."""
        pools = [NAP_POOLS[0], {**NAP_POOLS[1], "count": 4}, NAP_POOLS[2]]
        self.assertEqual(self.read(cluster(agentPoolProfiles=pools))[0].machines, 5)

    def test_each_pools_state_is_read(self) -> None:
        """The cluster's state comes first, then each pool's, so a change of one pool alone shows."""
        pools = [NAP_POOLS[0], {**NAP_POOLS[1], "provisioningState": "Upgrading"}]
        states = self.read(cluster(agentPoolProfiles=pools))[0].states
        self.assertEqual(states, ("Succeeded", "Succeeded", "Upgrading"))

    def test_the_pools_that_keep_stopped_machines_are_read(self) -> None:
        """One stops the machines it doesn't need, one the spot machines Azure takes back; the third deletes both."""
        settings: List[Dict[str, object]] = [
            {"name": "one", "scaleDownMode": "Deallocate", "scaleSetEvictionPolicy": None},
            {"name": "two", "scaleDownMode": "Delete", "scaleSetEvictionPolicy": "Deallocate"},
            {"name": "three", "scaleDownMode": "Delete", "scaleSetEvictionPolicy": "Delete"},
        ]
        (found,) = self.read(cluster(agentPoolProfiles=settings))
        self.assertEqual(found.stopping_pools, {"one", "two"})

    def test_the_pools_on_spot_are_read(self) -> None:
        """A pool on spot says so; one whose priority is Regular, or isn't given, is not."""
        settings: List[Dict[str, object]] = [
            {"name": "one", "scaleSetPriority": "Spot"},
            {"name": "two", "scaleSetPriority": "Regular"},
            {"name": "three", "scaleSetPriority": None},
            {"name": "four", "scaleSetPriority": ["Spot"]},
        ]
        (found,) = self.read(cluster(agentPoolProfiles=settings))
        self.assertEqual(found.spot_pools, {"one"})

    def test_a_public_cluster_has_no_access_profile(self) -> None:
        """apiServerAccessProfile, null or left out on a public cluster with no access settings, reads as None."""
        for record in (cluster(apiServerAccessProfile=None), without(cluster(), "apiServerAccessProfile")):
            self.assertIsNone(self.read(record)[0].access)

    def test_authorized_ranges_are_read(self) -> None:
        """A cluster limited to authorized IP ranges keeps them."""
        access = {"authorizedIpRanges": ["192.0.2.0/24"], "enablePrivateCluster": False}
        self.assertEqual(
            self.read(cluster(apiServerAccessProfile=access))[0].access,
            AccessProfile(private_cluster=False, authorized_ip_ranges=("192.0.2.0/24",), run_command_disabled=None),
        )

    def test_a_cluster_without_entra_id_has_no_aad_profile(self) -> None:
        """aadProfile, null without Entra ID integration, reads as no Entra ID."""
        self.assertFalse(self.read(cluster(aadProfile=None))[0].entra_id)
        self.assertFalse(self.read(without(cluster(), "aadProfile"))[0].entra_id)

    def test_a_cluster_is_read_whatever_its_pools_hold(self) -> None:
        """Node auto-provisioning's pool has no size, count or max pods, a pool needs only a name, and none may be."""
        access = {"authorizedIpRanges": ["192.0.2.0/24"], "disableRunCommand": None, "enablePrivateCluster": False}
        provisioned = cluster(name="cluster-nap", apiServerAccessProfile=access, agentPoolProfiles=NAP_POOLS)
        clusters = self.read(
            provisioned,
            cluster(agentPoolProfiles=[{"name": "odd"}]),
            cluster(agentPoolProfiles=None),
            without(cluster(), "agentPoolProfiles"),
        )
        self.assertEqual([each.name for each in clusters], ["cluster-nap", *["cluster-one"] * 3])
        self.assertEqual(clusters[0].access, AccessProfile(False, ("192.0.2.0/24",), None))

    def test_a_power_state_that_isnt_reported_reads_as_none(self) -> None:
        """A cluster's powerState and its code, which Azure may leave out, read as None; any code reads as it is."""
        records = (
            without(cluster(), "powerState"),
            cluster(powerState=None),
            cluster(powerState={}),
            cluster(powerState={"code": "Starting"}),
        )
        self.assertEqual([each.power for each in self.read(*records)], [None, None, None, "Starting"])

    def test_a_location_is_read_in_one_form(self) -> None:
        """A location written with capitals and a space reads as prices, SKUs and zone labels write it."""
        self.assertEqual(self.read(cluster(location="West Europe"))[0].location, "westeurope")

    def test_a_record_that_cant_be_read_leaves_out_only_itself(self) -> None:
        """A required field left out, or any field of another type, leaves out that cluster, with the field named."""
        clusters = self.listed(
            cluster(name="cluster-first"),
            without(cluster(name="cluster-nowhere"), "location"),
            cluster(name="cluster-odd", apiServerAccessProfile={"enablePrivateCluster": "true"}),
            cluster(name="cluster-last"),
        )
        self.assertEqual([each.name for each in clusters.read], ["cluster-first", "cluster-last"])
        self.assertEqual(
            [(each.record.known_text("name"), each.reason) for each in clusters.unreadable],
            [
                ("cluster-nowhere", "its record can't be read: location is missing"),
                (
                    "cluster-odd",
                    "its record can't be read: apiServerAccessProfile.enablePrivateCluster is not true or false",
                ),
            ],
        )

    def test_credentials_go_to_the_clusters_own_kubeconfig(self) -> None:
        """get-credentials writes the cluster's kubeconfig in the temporary folder and answers with no JSON."""
        path = kubeconfig_file(self.temp_root, ("aks", "sub-one", "group-one", "cluster-one"))
        argv = az(
            "aks",
            "get-credentials",
            "--subscription",
            "sub-one",
            "--resource-group",
            "group-one",
            "--name",
            "cluster-one",
            "--file",
            "<temp>/kube/" + os.path.basename(path),
            "--overwrite-existing",
        )
        host, _ = self.host([answer(argv, None)])
        record = self.read(cluster())[0]
        self.assertEqual(AzureCli(host, StartedCommands()).write_kubeconfig(record), path)

    def test_command_invoke_gives_the_logs_and_is_kept_as_started(self) -> None:
        """A command invoke that ended while az waited gives its logs, and the run keeps that it started there."""
        host, runner = self.host([invoke_call("kubectl get nodes", invoked("Succeeded", logs="node-one Ready\n"))])
        started = StartedCommands()
        logs = AzureCli(host, started).invoke(self.read(cluster())[0], "kubectl get nodes", 90.0)
        self.assertEqual(logs, "node-one Ready\n")
        self.assertEqual([timeout for _, timeout, _ in runner.runs], [90.0])
        self.assertEqual(
            started.note(),
            "az aks command invoke had already started in 1 cluster (see the activity log); "
            "nothing else in your cloud was changed.",
        )

    def test_a_command_invoke_that_did_not_succeed_is_named(self) -> None:
        """A failed command invoke is named by its reason, or by its state when it gives none."""
        gone = invoked("Failed", reason="(ResourceNotFound) the pod is gone")
        self.assertEqual(self.failure(gone), (CommandFailed, "not found"))
        self.assertEqual(self.failure(invoked("Canceled")), (CommandFailed, "command invoke ended as Canceled"))

    def test_a_command_still_running_when_az_stops_waiting_is_read_until_it_ends(self) -> None:
        """The command's result is read every 10 seconds: it has no properties yet, then it runs, then it has ended."""
        calls = [
            invoke_call("true", invoked("Running")),
            result_call({"id": "run one"}),
            result_call({"id": "run one", "properties": {"startedAt": "2026-01-05T09:30:00Z"}}),
            result_call({"id": "run one", "properties": {"provisioningState": "Running"}}),
            result_call({"id": "run one", "properties": {"provisioningState": "Succeeded", "logs": "a"}}),
        ]
        host, runner = self.host(calls)
        logs = AzureCli(host, StartedCommands()).invoke(self.read(cluster())[0], "true", 1560.0)
        self.assertEqual((logs, len(runner.runs), self.clock.monotonic()), ("a", 5, 40.0))

    def test_a_command_still_running_at_the_end_of_its_time_is_named(self) -> None:
        """A command given 25 seconds is read at 10, 20 and 30 seconds, then it has had its time."""
        running = result_call({"id": "run one", "properties": {"provisioningState": "Running"}})
        with self.assertRaisesRegex(CommandTimedOut, "^no answer in time$"):
            host, runner = self.host([invoke_call("true", invoked("Running")), running, running, running])
            AzureCli(host, StartedCommands()).invoke(self.read(cluster())[0], "true", 25.0)
        self.assertEqual((len(runner.runs), self.clock.monotonic()), (4, 30.0))

    def test_a_command_that_ended_without_success_after_az_stopped_waiting_is_named(self) -> None:
        """The result's reason names the failure, and its state where it gives none, as the first answer's do."""
        failed = {"provisioningState": "Failed", "reason": "(Forbidden) access to the pod"}
        found = self.failure(invoked("Running"), result_call({"properties": failed}))
        self.assertEqual(found, (AccessDenied, "access denied"))
        found = self.failure(invoked("Running"), result_call({"properties": {"provisioningState": "Canceled"}}))
        self.assertEqual(found, (CommandFailed, "command invoke ended as Canceled"))

    def test_a_command_that_printed_nothing_gives_no_logs(self) -> None:
        """Azure leaves logs out, or sends null, for a command that printed nothing."""
        for ended in (invoked("Succeeded"), without(invoked("Succeeded"), "logs")):
            host, _ = self.host([invoke_call("true", ended)])
            self.assertEqual(AzureCli(host, StartedCommands()).invoke(self.read(cluster())[0], "true", 60.0), "")

    def failure(self, value: Dict[str, object], *results: Call) -> Tuple[Type[AssessmentError], str]:
        """Run a command whose invoke answers value, and whose result answers results, and give its failure."""
        host, _ = self.host([invoke_call("true", value), *results])
        with self.assertRaises(AssessmentError) as raised:
            AzureCli(host, StartedCommands()).invoke(self.read(cluster())[0], "true", 60.0)
        return type(raised.exception), str(raised.exception)


class ResourceGraphTest(CloudTestCase):
    """Resource Graph reads."""

    def test_pages_are_followed(self) -> None:
        """Each page's skip token asks for the next page, until a page has none, or an empty one."""
        subscriptions = ["sub-one", "sub-two"]
        host, _ = self.host(
            [
                graph_call(
                    SUBSCRIPTIONS_QUERY, subscriptions, {"data": [{"subscriptionId": "sub-one"}], "$skipToken": "next"}
                ),
                graph_call(
                    SUBSCRIPTIONS_QUERY,
                    subscriptions,
                    {"data": [{"subscriptionId": "sub-two"}], "$skipToken": ""},
                    token="next",
                ),
            ]
        )
        self.assertEqual(
            AzureCli(host, StartedCommands()).readable_subscriptions(subscriptions), frozenset(subscriptions)
        )

    def test_subscriptions_go_1000_to_a_query(self) -> None:
        """A query over 1,001 subscriptions is made twice: for the first 1,000, then for the last one."""
        subscriptions = [f"sub-{number}" for number in range(1001)]
        host, runner = self.host(
            [
                graph_call(SUBSCRIPTIONS_QUERY, subscriptions[:1000], {"data": [{"subscriptionId": "sub-0"}]}),
                graph_call(SUBSCRIPTIONS_QUERY, subscriptions[1000:], {"data": []}),
            ]
        )
        self.assertEqual(AzureCli(host, StartedCommands()).readable_subscriptions(subscriptions), frozenset(["sub-0"]))
        self.assertEqual(len(runner.runs), 2)

    def vms(self, *rows: object) -> Listed[VmRecord]:
        """Read the VMs of Resource Graph's rows."""
        host, _ = self.host([graph_call(VM_QUERY, ["sub-one"], {"data": list(rows)})])
        return AzureCli(host, StartedCommands()).virtual_machines(["sub-one"])

    def test_vms_are_read_with_their_data_disks(self) -> None:
        """A VM in no zone has zones None, one in an availability set says so, and no list of data disks is none.

        An unmanaged data disk has no managed disk; a managed disk whose id the record leaves out has an empty one. A
        location is read as the prices write it.
        """
        data_disks = [
            {"lun": 0, "managedDisk": {"id": DISK_ID}, "diskSizeGB": 128},
            {"lun": 1, "vhd": {"uri": "https://example.test/disk.vhd"}, "diskSizeGB": 64},
            {"lun": 2, "managedDisk": {"storageAccountType": "Premium_LRS"}, "diskSizeGB": 32},
        ]
        other = vm_row(
            "vm-two",
            zones=None,
            size="Standard_B2s",
            osType="Windows",
            power="",
            availabilitySet=SET_ID,
            dataDisks=None,
        )
        found = self.vms(vm_row("vm-one", location="West Europe", dataDisks=data_disks), other)
        self.assertEqual(found.unreadable, ())
        first, second = found.read
        self.assertEqual((first.zones, first.location, first.in_set), (("2",), "westeurope", False))
        self.assertEqual(
            first.data_disks, (DataDiskRef(0, DISK_ID, 128), DataDiskRef(1, None, 64), DataDiskRef(2, "", 32))
        )
        self.assertEqual(
            second,
            VmRecord(
                id="/subscriptions/sub-one/vm-two",
                name="vm-two",
                resource_group="group-one",
                subscription="sub-one",
                location="westeurope",
                zones=None,
                in_set=True,
                size="Standard_B2s",
                os_type="Windows",
                power="",
                data_disks=(),
            ),
        )

    def test_a_vm_row_that_cannot_be_read_leaves_out_only_itself(self) -> None:
        """The second of three rows has a data disk without its LUN: the first and the third are read."""
        odd = vm_row("vm-two", dataDisks=[{"managedDisk": {"id": DISK_ID}}])
        found = self.vms(vm_row("vm-one"), odd, vm_row("vm-three"))
        self.assertEqual([vm.name for vm in found.read], ["vm-one", "vm-three"])
        (left_out,) = found.unreadable
        self.assertEqual(left_out.record.known_text("name"), "vm-two")
        self.assertEqual(left_out.reason, "its record can't be read: dataDisks[0].lun is missing")

    def test_a_disk_row_that_cannot_be_read_leaves_out_only_itself(self) -> None:
        """The second of three rows gives its size as a text: the first and the third are read."""
        rows = [disk_row("disk-one"), disk_row("disk-two", sizeGb="128 GB"), disk_row("disk-three")]
        host, _ = self.host([graph_call(DISK_QUERY, ["sub-one"], {"data": rows})])
        found = AzureCli(host, StartedCommands()).managed_disks(["sub-one"])
        self.assertEqual([disk.id for disk in found.read], ["disk-one", "disk-three"])
        (left_out,) = found.unreadable
        self.assertEqual(left_out.reason, "its record can't be read: sizeGb is not a whole number")

    def test_a_managed_group_that_cannot_be_read_fails_them_all(self) -> None:
        """The group may be a cluster's, whose VMs would count twice."""
        rows = [{"subscriptionId": "sub-one", "name": "group-nodes", "managedBy": None}]
        host, _ = self.host([graph_call(MANAGED_GROUPS_QUERY, ["sub-one"], {"data": rows})])
        with self.assertRaisesRegex(UnexpectedResponse, r"data\[0\]\.managedBy is missing"):
            AzureCli(host, StartedCommands()).managed_groups(["sub-one"])

    def test_subscriptions_and_their_resource_groups_are_read(self) -> None:
        """Each gives its tags, and a subscription its offer; a row that can't be read leaves out only itself."""
        subscription = {
            "id": "/subscriptions/sub-one",
            "type": "microsoft.resources/subscriptions",
            "subscriptionId": "sub-one",
            "name": "Alpha",
            "tags": {"env": "prod"},
            "offer": "MSDNDevTest_2014-09-01",
        }
        group: Dict[str, object] = {
            "id": "/subscriptions/sub-one/resourceGroups/group-one",
            "type": "Microsoft.Resources/subscriptions/resourceGroups",
            "subscriptionId": "sub-one",
            "name": "group-one",
            "tags": None,
            "offer": "",
        }
        rows = [subscription, without(group, "name"), group]
        host, _ = self.host([graph_call(CONTAINERS_QUERY, ["sub-one"], {"data": rows})])
        self.assertEqual(
            AzureCli(host, StartedCommands()).containers(["sub-one"]),
            [
                Container("sub-one", False, "Alpha", {"env": "prod"}, "MSDNDevTest_2014-09-01"),
                Container("sub-one", True, "group-one", {}, ""),
            ],
        )

    def test_a_clusters_pool_vms_are_read_from_its_node_group(self) -> None:
        """One of a scale set has its pool's name, one of node auto-provisioning its NodePool's; an odd row is left out.

        The query names the group as a quoted text, whichever characters it holds.
        """
        row: Dict[str, object] = {
            "id": "/subscriptions/sub-one/x/vmss/virtualMachines/0",
            "size": "Standard_D4s_v5",
            "power": "PowerState/running",
            "state": "Succeeded",
            "created": "2026-01-05T08:00:00.4026012Z",
            "priority": "Spot",
            "pool": "batch",
            "nodePool": "",
        }
        provisioned = {**row, "id": "/subscriptions/sub-one/x/vm", "priority": "", "nodePool": "default", "power": ""}
        query = POOL_VMS_QUERY.replace("{group}", '"nodes \\"(one)"')
        own = '| where resourceGroup =~ "nodes \\"(one)" and isnotempty(tags[\'aks-managed-poolName\'])\n'
        self.assertIn(own, query)
        call = graph_call(query, ["sub-one"], {"data": [row, without(row, "state"), provisioned]})
        host, _ = self.host([call])
        created = "2026-01-05T08:00:00.4026012Z"
        self.assertEqual(
            AzureCli(host, StartedCommands()).pool_vms("sub-one", 'nodes "(one)'),
            [
                PoolVm(
                    "/subscriptions/sub-one/x/vmss/virtualMachines/0",
                    "Standard_D4s_v5",
                    "PowerState/running",
                    "Succeeded",
                    created,
                    "Spot",
                    "batch",
                ),
                PoolVm("/subscriptions/sub-one/x/vm", "Standard_D4s_v5", "", "Succeeded", created, "", "default"),
            ],
        )

    def test_disks_and_managed_groups_are_read(self) -> None:
        """A disk's performance figures are None where it has none; managed groups name their manager."""
        disk = disk_row(DISK_ID, location="West Europe")
        group = {"subscriptionId": "sub-one", "name": "group-nodes", "managedBy": "/subscriptions/sub-one/clusters/one"}
        host, _ = self.host(
            [
                graph_call(DISK_QUERY, ["sub-one"], {"data": [disk]}),
                graph_call(MANAGED_GROUPS_QUERY, ["sub-one"], {"data": [group]}),
            ]
        )
        cli = AzureCli(host, StartedCommands())
        self.assertEqual(
            cli.managed_disks(["sub-one"]),
            Listed((DiskRecord(DISK_ID, "sub-one", "westeurope", "Premium_LRS", "P10", 128, *[None] * 4),), ()),
        )
        self.assertEqual(
            cli.managed_groups(["sub-one"]),
            [ManagedGroup("sub-one", "group-nodes", "/subscriptions/sub-one/clusters/one")],
        )


class RunCommandTest(CloudTestCase):
    """Run Command in a VM."""

    def argv(self, script: str) -> List[str]:
        """Give the Run Command call for script in the made-up VM."""
        return az("vm", "run-command", "invoke", "--ids", VM_ID, "--command-id", "RunShellScript", "--scripts", script)

    def test_what_the_script_printed_is_given_and_the_start_is_kept(self) -> None:
        """The text between the stdout and stderr marks is the answer; the run keeps that it started."""
        message = "Enable succeeded: \n[stdout]\nS\nK 6.8.0\n\n[stderr]\nwarning\n"
        host, runner = self.host(
            [answer(self.argv("echo S"), {"value": [{"code": "ProvisioningState/succeeded", "message": message}]})]
        )
        started = StartedCommands()
        self.assertEqual(AzureCli(host, started).run_shell_script(VM_ID, "echo S"), "\nS\nK 6.8.0\n\n")
        self.assertEqual(runner.runs[0][1], RUN_COMMAND_TIMEOUT)
        self.assertIn("Azure Run Command had already started in 1 VM", started.note())

    def test_an_answer_without_the_stdout_mark_is_unexpected(self) -> None:
        """Run Command's answer always marks the script's output; one without the mark or a message is unexpected."""
        reason = r"^unexpected answer: az vm run-command invoke gave no \[stdout\] part$"
        for printed in ({"value": [{"message": "Enable succeeded"}]}, {"value": [{"message": None}]}, {"value": None}):
            host, _ = self.host([answer(self.argv("echo S"), printed)])
            with self.subTest(printed), self.assertRaisesRegex(UnexpectedResponse, reason):
                AzureCli(host, StartedCommands()).run_shell_script(VM_ID, "echo S")


class MonitorTest(CloudTestCase):
    """Azure Monitor metrics."""

    def test_the_busiest_minute_of_each_hour_is_read(self) -> None:
        """Each hour gives its Maximum; an hour with no data gives None, and a series without points gives none."""
        url = (
            DISK_ID + "/providers/Microsoft.Insights/metrics?api-version=2023-10-01"
            "&metricnames=Composite%20Disk%20Read%20Operations%2Fsec%2CComposite%20Disk%20Write%20Operations%2Fsec"
            "&timespan=2026-01-04T09%3A00%3A00Z%2F2026-01-05T09%3A00%3A00Z&interval=PT1H&aggregation=Maximum"
        )
        series = {
            "data": [{"timeStamp": "2026-01-04T09:00:00Z", "maximum": 120}, {"timeStamp": "2026-01-04T10:00:00Z"}]
        }
        metric = {"name": {"value": "Composite Disk Read Operations/sec"}, "timeseries": [{}, series]}
        host, _ = self.host([rest_get(url, {"value": [metric]})])
        window = Window(datetime(2026, 1, 4, 9, tzinfo=timezone.utc), datetime(2026, 1, 5, 9, tzinfo=timezone.utc))
        metrics = ["Composite Disk Read Operations/sec", "Composite Disk Write Operations/sec"]
        self.assertEqual(
            AzureCli(host, StartedCommands()).monitor_maxima(DISK_ID, metrics, window),
            [
                MetricPoint("Composite Disk Read Operations/sec", "2026-01-04T09:00:00Z", 120.0),
                MetricPoint("Composite Disk Read Operations/sec", "2026-01-04T10:00:00Z", None),
            ],
        )


class ComputeSkusTest(CloudTestCase):
    """The Compute SKUs of a region."""

    URL = (
        "/subscriptions/sub-one/providers/Microsoft.Compute/skus?api-version=2021-07-01"
        "&%24filter=location%20eq%20%27westeurope%27"
    )

    def sku(self, resource_type: str, name: str, **changes: object) -> Dict[str, object]:
        """Make one Compute SKU, offered in zones 1 to 3 with no restrictions, with changes."""
        record: Dict[str, object] = {
            "resourceType": resource_type,
            "name": name,
            "locations": ["westeurope"],
            "locationInfo": [{"location": "westeurope", "zones": ["1", "2", "3"]}],
            "capabilities": [],
            "restrictions": [],
        }
        record.update(changes)
        return record

    def test_sizes_and_disk_types_are_read_once_per_region(self) -> None:
        """Both pages are read, other kinds of SKU are left out, and a second ask reads nothing."""
        capabilities = [
            {"name": "vCPUs", "value": "8"},
            {"name": "vCPUsAvailable", "value": "4"},
            {"name": "MemoryGB", "value": "16"},
            {"name": "CpuArchitectureType", "value": "x64"},
            {"name": "PremiumIO", "value": "True"},
            {"name": "MaxDataDiskCount", "value": "8"},
            {"name": "UncachedDiskIOPS", "value": "6400"},
            {"name": "UncachedDiskBytesPerSecond", "value": "145000000"},
        ]
        zonal = self.sku(
            "virtualMachines",
            "Standard_D4s_v5",
            family="standardDSv5Family",
            capabilities=capabilities,
            locationInfo=[
                {
                    "location": "westeurope",
                    "zones": ["1", "2", "3"],
                    "zoneDetails": [{"Name": ["2"], "capabilities": [{"name": "UltraSSDAvailable", "value": "True"}]}],
                }
            ],
            restrictions=[{"type": "Zone", "restrictionInfo": {"zones": ["3"], "locations": ["westeurope"]}}],
        )
        burstable = self.sku(
            "virtualMachines",
            "Standard_B2s",
            family="standardBSFamily",
            restrictions=[{"type": "Location", "restrictionInfo": {"locations": ["westeurope"]}}],
        )
        gpu = self.sku("virtualMachines", "Standard_NC6s_v3", capabilities=[{"name": "GPUs", "value": "0"}])
        page_two = self.URL + "&%24skiptoken=two"
        host, runner = self.host(
            [
                rest_get(
                    self.URL,
                    {"value": [zonal, burstable, self.sku("availabilitySets", "Aligned")], "nextLink": page_two},
                ),
                rest_get(page_two, {"value": [gpu, self.sku("disks", "PremiumV2_LRS")]}),
            ]
        )
        cli = AzureCli(host, StartedCommands())
        skus = cli.compute_skus("sub-one", "westeurope")
        self.assertIs(cli.compute_skus("sub-one", "westeurope"), skus)
        self.assertEqual([run[1] for run in runner.runs], [SKUS_TIMEOUT, SKUS_TIMEOUT])
        self.assertEqual(sorted(skus.vm_sizes), ["standard_b2s", "standard_d4s_v5", "standard_nc6s_v3"])
        size = skus.vm_sizes["standard_d4s_v5"]
        self.assertEqual(
            (size.vcpus, size.memory_gb, size.architecture, size.premium_io, size.max_data_disks),
            (4, 16.0, "x64", True, 8),
        )
        self.assertEqual((size.uncached_iops, size.uncached_mbps, size.gpu, size.burstable), (6400, 145, False, False))
        self.assertEqual((size.zones, size.offered), (frozenset({"1", "2"}), True))
        self.assertEqual((size.ultra_ssd_zones, size.ultra_ssd), ({"2"}, False))
        small = skus.vm_sizes["standard_b2s"]
        self.assertEqual((small.zones, small.offered, small.burstable, small.vcpus), (frozenset(), False, True, None))
        self.assertIs(skus.vm_sizes["standard_nc6s_v3"].gpu, True)
        self.assertEqual(skus.disk_types["PremiumV2_LRS"].zones, frozenset({"1", "2", "3"}))

    def sizes(self, *items: object) -> Dict[str, ComputeSku]:
        """Read the region's VM sizes from one page of SKUs; an empty link is no next page."""
        host, _ = self.host([rest_get(self.URL, {"value": list(items), "nextLink": ""})])
        return dict(AzureCli(host, StartedCommands()).compute_skus("sub-one", "westeurope").vm_sizes)

    def size(self, **changes: object) -> ComputeSku:
        """Read one VM size with changes to its record."""
        (read,) = self.sizes(self.sku("virtualMachines", "Standard_X", **changes)).values()
        return read

    def test_a_capability_of_another_form_is_not_listed(self) -> None:
        """A capability the run reads as a number or a flag, written otherwise, reads as one the SKU doesn't list."""
        for value in ("four", "12a", "4.5", "-4", "", "\N{SUPERSCRIPT TWO}"):
            with self.subTest(value):
                listed = [{"name": name, "value": value} for name in ("vCPUsAvailable", "MaxDataDiskCount")]
                read = self.size(capabilities=listed)
                self.assertEqual((read.vcpus, read.max_data_disks), (None, None))
        for value in ("n/a", "", "NaN", "Infinity"):
            with self.subTest(value):
                self.assertIsNone(self.size(capabilities=[{"name": "MemoryGB", "value": value}]).memory_gb)
        odd = self.size(capabilities=[{"name": name, "value": "yes"} for name in ("PremiumIO", "UltraSSDAvailable")])
        self.assertEqual((odd.premium_io, odd.ultra_ssd), (None, False))

    def test_a_capability_without_its_name_or_its_value_is_not_listed(self) -> None:
        """The capabilities beside it are; a SKU without capabilities lists none."""
        partial = [{"name": "PremiumIO"}, {"value": "64"}, {"name": "MaxDataDiskCount", "value": "8"}]
        self.assertEqual(self.size(capabilities=partial).capabilities, {"MaxDataDiskCount": "8"})
        self.assertEqual(self.size(capabilities=None).capabilities, {})

    def test_a_sku_that_cannot_be_read_leaves_out_only_itself(self) -> None:
        """Of five SKUs, one has no resource type, one no name and one zones that are no list: two sizes are read."""
        whole = [self.sku("virtualMachines", name) for name in ("Standard_D2s_v5", "Standard_D4s_v5")]
        no_kind = self.sku("virtualMachines", "Standard_D8s_v5", resourceType=None)
        no_name = {**self.sku("virtualMachines", ""), "name": None}
        wrong = self.sku("virtualMachines", "Standard_D32s_v5", locationInfo=[{"zones": "1"}])
        read = self.sizes(whole[0], no_kind, no_name, wrong, whole[1])
        self.assertEqual(sorted(read), ["standard_d2s_v5", "standard_d4s_v5"])

    def test_a_sku_without_its_location_is_offered_nowhere(self) -> None:
        """Neither in a zone nor in the region; with a location that lists no zones, it is offered in the region."""
        cases: List[Tuple[object, bool]] = [(None, False), ([], False), ([{"location": "westeurope"}], True)]
        for locations, offered in cases:
            with self.subTest(locations=locations):
                read = self.size(locationInfo=locations)
                self.assertEqual((read.zones, read.offered), (frozenset(), offered))

    def test_zone_details_without_their_zones_or_capabilities_name_no_ultra_disk(self) -> None:
        """Only the detail that gives both names a zone that offers Ultra Disk."""
        ultra = [{"name": "UltraSSDAvailable", "value": "True"}]
        details = [{"capabilities": ultra}, {"Name": ["1"]}, {"Name": ["2"], "capabilities": ultra}]
        read = self.size(locationInfo=[{"zones": ["1", "2", "3"], "zoneDetails": details}])
        self.assertEqual(read.ultra_ssd_zones, {"2"})

    def test_a_restriction_that_leaves_a_part_out_restricts_more_never_less(self) -> None:
        """Without its zones a zone restriction takes every zone; without a known type, a restriction takes the region.

        A SKU without restrictions has none.
        """
        everywhere: FrozenSet[str] = frozenset({"1", "2", "3"})
        nowhere: FrozenSet[str] = frozenset()
        cases: List[Tuple[str, object, FrozenSet[str], bool]] = [
            ("no restrictions", None, everywhere, True),
            ("a zone", [{"type": "Zone", "restrictionInfo": {"zones": ["3"]}}], frozenset({"1", "2"}), True),
            ("no zones", [{"type": "Zone", "restrictionInfo": {}}], nowhere, True),
            ("no info", [{"type": "Zone"}], nowhere, True),
            ("another type", [{"type": "Tenant", "restrictionInfo": {"zones": ["3"]}}], nowhere, False),
            ("no type", [{"restrictionInfo": {"zones": ["3"]}}], nowhere, False),
        ]
        for name, restrictions, zones, offered in cases:
            with self.subTest(name):
                read = self.size(restrictions=restrictions)
                self.assertEqual((read.zones, read.offered), (zones, offered))
