"""Azure through az."""

import json
import os
import re
from dataclasses import replace
from datetime import datetime, timezone
from typing import Dict, FrozenSet, List, Optional, Sequence, Tuple, Type

from tests.replay.bills import COSTS_URL, DAYS, cost_page, cost_query
from tests.replay.clusters import NO_ROOM_YET
from tests.replay.recording import Call
from tests.replay.scenarios import call
from tests.unit.clis import CloudTestCase, answer, az, failing
from zoorik.cloud.azure import (
    AUTOSCALE_QUERY,
    CHANGES_QUERY,
    CLUSTERS_TIMEOUT,
    COMMAND_START_TIMEOUT,
    CONTAINERS_QUERY,
    DISK_QUERY,
    GRAPH_URL,
    MANAGED_GROUPS_QUERY,
    POOL_VMS_QUERY,
    RESOURCES_QUERY,
    RUN_COMMAND_TIMEOUT,
    SCALE_SET_QUERY,
    SET_VM_QUERY,
    SKUS_TIMEOUT,
    SUBSCRIPTIONS_QUERY,
    VM_QUERY,
    AccessProfile,
    AksCluster,
    AksSku,
    AzureCli,
    AzureCost,
    Changes,
    ComputeSku,
    Container,
    DataDiskRef,
    DiskRecord,
    Invoked,
    ManagedGroup,
    MetricBatch,
    MetricPoint,
    MetricSeries,
    OsDisk,
    OtherDirectory,
    PoolVm,
    ReservedMachines,
    ResourceMetrics,
    ScaleSet,
    Subscription,
    Terms,
    VmFacts,
    VmRecord,
    cluster_node,
    in_uniform_set,
    managing_types,
)
from zoorik.cloud.cli import DEFAULT_TIMEOUT, Window, kubeconfig_file
from zoorik.cloud.fields import Listed
from zoorik.cloud.gpus import Gpus
from zoorik.cloud.started import StartedCommands
from zoorik.errors import AccessDenied, AssessmentError, CommandFailed, CommandTimedOut, NotSignedIn, UnexpectedResponse
from zoorik.system.process import Completed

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


def bare_terms() -> Dict[str, object]:
    """Give what a VM's and a scale set's rows say of its terms: nothing."""
    return dict.fromkeys(("priority", "licence", "host", "reservation", "proximity"), "")


# What a row that says nothing gives.
NO_FACTS = VmFacts(
    tags={},
    created="",
    scale_set="",
    terms=Terms("", "", "", "", ""),
    security="",
    host_encryption=False,
    generation="",
    controller="",
    ultra=False,
    hibernation=False,
    interfaces=None,
    os_disk="",
    os_cached=False,
    os_accelerated=False,
    os_on_host=False,
    own_disk=None,
)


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
        "osDisk": None,
        "created": "",
        **bare_terms(),
        "scaleSet": "",
        "security": "",
        "hostEncryption": "",
        "generation": "",
        "controller": "",
        "ultra": "",
        "hibernation": "",
        "interfaces": None,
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
        "ade": "",
        "maxShares": None,
        "resourceGroup": "group-one",
        "state": "Attached",
        "holder": "",
        "osType": "",
        "created": "",
        "bursting": "",
        "sector": None,
        "image": "",
        "encryption": "",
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
        "kubernetesVersion": "1.35",
        "currentKubernetesVersion": "1.35.9",
        "securityProfile": {"defender": {"securityMonitoring": {"enabled": True}}},
        "apiServerAccessProfile": {"enablePrivateCluster": True, "disableRunCommand": False},
        "aadProfile": {"managed": True},
        "agentPoolProfiles": NAP_POOLS[:2],
        "provisioningState": "Succeeded",
        "nodeResourceGroup": "nodes-one",
        "sku": {"name": "Base", "tier": "Standard"},
        "supportPlan": "KubernetesOfficial",
        "tags": {"env": "dev"},
        "windowsProfile": {"adminUsername": "azureuser", "licenseType": "Windows_Server"},
    }
    record.update(changes)
    return record


def without(record: Dict[str, object], key: str) -> Dict[str, object]:
    """Give record with key left out."""
    return {name: value for name, value in record.items() if name != key}


def own_disk(**changes: object) -> Dict[str, object]:
    """Make a VM's own disk as its record lists it: a P10, with changes."""
    disk: Dict[str, object] = {"diskSizeGB": 128, "managedDisk": {"storageAccountType": "Premium_LRS"}}
    return {**disk, **changes}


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


def ended(state: str, *, logs: Optional[str] = None, reason: Optional[str] = None) -> Dict[str, object]:
    """Make the result of a command in state."""
    return {"properties": {"provisioningState": state, "exitCode": None, "logs": logs, "reason": reason}}


def invoke_call(text: str = "command id: 1f, started at: None, status: Running\nPlease use command\n") -> Call:
    """Make the command invoke of true in cluster-one, and what az says when it has started it."""
    where = ("--subscription", "sub-one", "--resource-group=group-one", "--name", "cluster-one")
    return call(az("aks", "command", "invoke", *where, "--command", "true", "--no-wait"), text)


def result_call(value: Dict[str, object]) -> Call:
    """Make one read of the result of cluster-one's command 1f, and its answer."""
    cluster_id = "/subscriptions/sub-one/resourceGroups/group-one/providers/Microsoft.ContainerService/managedClusters"
    return rest_get(f"{cluster_id}/cluster-one/commandResults/1f?api-version=2025-07-01", value)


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
                    licence="Windows_Server",
                    defender=True,
                    version="1.35.9",
                    reserved_pools=frozenset(),
                    host_pools=frozenset(),
                    stoppable=True,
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
            texts = ("provisioningState", "nodeResourceGroup", "supportPlan")
            objects = ("agentPoolProfiles", "tags", "windowsProfile", "securityProfile")
            fields = ("sku", *texts, *objects, "currentKubernetesVersion")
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

    def test_the_pools_on_reserved_capacity_and_on_dedicated_hosts_are_read(self) -> None:
        """A pool names the group of either; one with none, or with something else there, is on neither."""
        settings: List[Dict[str, object]] = [
            {"name": "one", "capacityReservationGroupId": "/groups/reserved", "hostGroupId": None},
            {"name": "two", "capacityReservationGroupId": "", "hostGroupId": "/groups/hosts"},
            {"name": "three", "capacityReservationGroupId": 1, "hostGroupId": []},
        ]
        (found,) = self.read(cluster(agentPoolProfiles=settings))
        self.assertEqual((found.reserved_pools, found.host_pools), ({"one"}, {"two"}))

    def test_a_cluster_of_scale_sets_can_be_stopped(self) -> None:
        """Not one with a pool of another kind, as node auto-provisioning has, nor one that names no pools."""
        scale_set, machines = NAP_POOLS[0], NAP_POOLS[2]
        for pools, expected in (
            ([scale_set], True),
            ([scale_set, machines], False),
            ([{"name": "odd"}], False),
            ([], False),
        ):
            with self.subTest(pools):
                self.assertIs(self.read(cluster(agentPoolProfiles=pools))[0].stoppable, expected)

    def test_a_cluster_with_node_auto_provisioning_can_not_be_stopped(self) -> None:
        """Its mode is Auto, also while it has made no machine; in mode Manual, which is the default, it makes none."""
        for mode, expected in (("Auto", False), ("Manual", True), (None, True)):
            with self.subTest(mode):
                found = self.read(cluster(nodeProvisioningProfile={"defaultNodePools": "Auto", "mode": mode}))
                self.assertIs(found[0].stoppable, expected)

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

    def test_a_cluster_of_aks_automatic_is_known_by_its_sku(self) -> None:
        """The SKU's name says so; a cluster is none when it is of the Base SKU, or Azure gives no SKU or no name."""
        skus = [{"name": "Automatic", "tier": "Standard"}, {"name": "Base", "tier": "Free"}, {"name": None}, {}, None]
        records = [*(cluster(sku=sku) for sku in skus), cluster()]
        self.assertEqual([each.automatic for each in self.read(*records)], [True, False, False, False, False, False])

    def test_a_cluster_with_defender_takes_arm_machines_from_kubernetes_1_29_1(self) -> None:
        """One on 1.29.0 or lower takes none, nor does one whose version isn't given; without Defender any does."""
        sensor: Dict[str, object] = {"defender": {"securityMonitoring": {"enabled": True}}}
        off: List[object] = [None, {}, {"defender": None}, {"defender": {"securityMonitoring": None}}]
        off += [{"defender": {"securityMonitoring": {"enabled": False}}}, "odd", {"defender": ["odd"]}]
        old, new = ("1.29.0", "1.28.15", "1.9.11", None, 1.29), ("1.29.1", "1.29.10", "1.30.0", "2.0.0")

        def reasons(profile: object, versions: Sequence[object]) -> List[str]:
            records = [cluster(securityProfile=profile, currentKubernetesVersion=version) for version in versions]
            return [each.no_arm for each in self.read(*records)]

        reason = "ARM machines need Kubernetes 1.30 with Defender"
        self.assertEqual(reasons(sensor, old), [reason] * 5)
        self.assertEqual(reasons(sensor, new), [""] * 4)
        for profile in off:
            with self.subTest(profile):
                self.assertEqual(reasons(profile, (*old, *new)), [""] * 9)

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
            "--resource-group=group-one",
            "--name",
            "cluster-one",
            "--file",
            "<temp>/kube/" + os.path.basename(path),
            "--overwrite-existing",
        )
        host, _ = self.host([answer(argv, None)])
        record = self.read(cluster())[0]
        self.assertEqual(AzureCli(host, StartedCommands()).write_kubeconfig(record), path)

    def test_a_group_whose_name_starts_with_a_dash_is_no_option(self) -> None:
        """Azure lets a resource group be called -a, which az would read as its own short option for --admin."""
        record = replace(self.read(cluster())[0], resource_group="-a")
        path = kubeconfig_file(self.temp_root, ("aks", "sub-one", "-a", "cluster-one"))
        host, runner = self.host(
            [
                answer(
                    az(
                        *("aks", "get-credentials", "--subscription", "sub-one", "--resource-group=-a"),
                        *("--name", "cluster-one", "--file", "<temp>/kube/" + os.path.basename(path)),
                        "--overwrite-existing",
                    ),
                    None,
                )
            ]
        )
        self.assertEqual(AzureCli(host, StartedCommands()).write_kubeconfig(record), path)
        self.assertNotIn("-a", runner.argvs[0])

    def test_command_invoke_gives_the_logs_and_is_kept_as_started(self) -> None:
        """Az doesn't wait for the command. Its result gives its logs, and the run keeps that it started there."""
        host, runner = self.host([invoke_call(), result_call(ended("Succeeded", logs="node-one Ready\n"))])
        started = StartedCommands()
        found = AzureCli(host, started).invoke(self.read(cluster())[0], "true", 90.0)
        self.assertEqual(found, Invoked("1f", "node-one Ready\n", 0.0))
        self.assertEqual([timeout for _, timeout, _ in runner.runs], [COMMAND_START_TIMEOUT, DEFAULT_TIMEOUT])
        self.assertEqual(
            started.note(),
            "az aks command invoke had already started in 1 cluster (see the activity log); "
            "nothing else in your cloud was changed.",
        )

    def test_the_command_is_found_in_whatever_az_says_of_it(self) -> None:
        """Az says two lines, and one where it can't read the command's result yet."""
        texts = (
            'command id: 1f, started at: None, status: Failed\nPlease use command "az aks command result"\n',
            "failed to fetch command result for command id: 1f\n",
        )
        for text in texts:
            with self.subTest(text):
                host, _ = self.host([invoke_call(text), result_call(ended("Succeeded", logs="a"))])
                found = AzureCli(host, StartedCommands()).invoke(self.read(cluster())[0], "true", 90.0)
                self.assertEqual(found.command, "1f")

    def test_an_answer_that_names_no_command_is_unexpected(self) -> None:
        """Without the command's id its result can't be read."""
        self.assertEqual(
            self.failure(invoke_call("\n")),
            (UnexpectedResponse, "unexpected answer: az aks command invoke named no command"),
        )

    def test_a_command_that_cannot_start_is_named(self) -> None:
        """Az fails the call before there is a command."""
        refused = replace(invoke_call(), outcome=Completed(1, "", "ERROR: (ResourceNotFound) the cluster is gone"))
        self.assertEqual(self.failure(refused), (CommandFailed, "not found"))

    def test_a_command_that_did_not_succeed_is_named(self) -> None:
        """The result's reason names the failure, and its state where it gives none."""
        cases = (
            (ended("Failed", reason="(ResourceNotFound) the pod is gone"), (CommandFailed, "not found")),
            (ended("Failed", reason="(Forbidden) access to the pod"), (AccessDenied, "access denied")),
            (ended("Canceled"), (CommandFailed, "command invoke ended as Canceled")),
        )
        for result, failure in cases:
            with self.subTest(failure):
                self.assertEqual(self.failure(invoke_call(), result_call(result)), failure)

    def test_the_result_is_read_until_the_command_has_ended(self) -> None:
        """It is read every 10 seconds: it has no properties yet, then no state, then the command runs, then it ends."""
        calls = [
            invoke_call(),
            result_call({"id": "1f"}),
            result_call({"id": "1f", "properties": {"startedAt": "2026-01-05T09:30:00Z"}}),
            result_call({"id": "1f", "properties": {"provisioningState": "Running"}}),
            result_call(ended("Succeeded", logs="a")),
        ]
        host, runner = self.host(calls)
        found = AzureCli(host, StartedCommands()).invoke(self.read(cluster())[0], "true", 1560.0)
        self.assertEqual((found.logs, found.waited, len(runner.runs), self.clock.monotonic()), ("a", 0.0, 5, 40.0))

    def test_a_command_still_running_at_the_end_of_its_time_is_named(self) -> None:
        """A command given 25 seconds is read at 10, 20 and 30 seconds, then it has had its time."""
        running = result_call(ended("Running"))
        self.assertEqual(
            self.failure(invoke_call(), running, running, running, timeout=25.0),
            (CommandTimedOut, "no answer in time"),
        )
        self.assertEqual(self.clock.monotonic(), 30.0)

    def test_a_command_whose_pod_waits_for_room_is_read_until_it_ran(self) -> None:
        """Azure says it failed at 10 and 20 seconds, as no machine has room, and it runs once one has.

        It has its 25 seconds from the last time that no machine had room: 20 + 25 = 45, so it is read at 50 too.
        """
        no_room, running = result_call({"properties": NO_ROOM_YET}), result_call(ended("Running"))
        calls = [invoke_call(), no_room, no_room, running, running, result_call(ended("Succeeded", logs="a"))]
        host, runner = self.host(calls)
        found = AzureCli(host, StartedCommands()).invoke(self.read(cluster())[0], "true", 25.0)
        self.assertEqual((found, self.clock.monotonic()), (Invoked("1f", "a", 20.0), 50.0))
        self.assertEqual([argv[1] for argv in runner.argvs].count("aks"), 1)

    def test_a_command_whose_pod_finds_no_room_says_what_kubernetes_says(self) -> None:
        """The result is read at 10, 20 and up to 300 seconds, 30 times: 5 minutes. The reason is its first sentence."""
        no_room = [result_call({"properties": NO_ROOM_YET})] * 30
        self.assertEqual(
            self.failure(invoke_call(), *no_room),
            (
                CommandFailed,
                "no machine had room for the pod that reads it (200m of CPU and 500 MiB) in 5 minutes: "
                '"0/2 nodes are available: 1 Insufficient memory, 1 node(s) had untolerated taint(s)"',
            ),
        )
        self.assertEqual(self.clock.monotonic(), 300.0)

    def test_a_pod_with_no_room_and_no_reason_is_named(self) -> None:
        """Azure says Unschedulable alone."""
        no_room = [result_call(ended("Failed", reason="Unschedulable"))] * 30
        error, text = self.failure(invoke_call(), *no_room)
        self.assertIs(error, CommandFailed)
        self.assertEqual(
            text, "no machine had room for the pod that reads it (200m of CPU and 500 MiB) in 5 minutes: unknown error"
        )

    def test_a_command_that_printed_nothing_gives_no_logs(self) -> None:
        """Azure leaves logs out, or sends null, for a command that printed nothing."""
        bare: Dict[str, object] = {"properties": {"provisioningState": "Succeeded"}}
        for result in (ended("Succeeded"), bare):
            host, _ = self.host([invoke_call(), result_call(result)])
            found = AzureCli(host, StartedCommands()).invoke(self.read(cluster())[0], "true", 60.0)
            self.assertEqual(found.logs, "")

    def failure(self, *calls: Call, timeout: float = 60.0) -> Tuple[Type[AssessmentError], str]:
        """Run a command that calls answer, and give its failure."""
        host, _ = self.host(calls)
        with self.assertRaises(AssessmentError) as raised:
            AzureCli(host, StartedCommands()).invoke(self.read(cluster())[0], "true", timeout)
        return type(raised.exception), str(raised.exception)


class ResourceGraphTest(CloudTestCase):
    """Resource Graph reads."""

    def test_pages_are_followed(self) -> None:
        """Each page's skip token asks for the next page, until a page has none, or an empty one."""
        subscriptions = ["sub-two", "sub-one"]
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
        readable = AzureCli(host, StartedCommands()).readable_subscriptions(("sub-two", "sub-one"))
        self.assertEqual(readable, ("sub-two", "sub-one"))

    def test_subscriptions_go_1000_to_a_query(self) -> None:
        """A query over 1,001 subscriptions is made twice: for the first 1,000, then for the last one."""
        subscriptions = [f"sub-{number}" for number in range(1001)]
        host, runner = self.host(
            [
                graph_call(SUBSCRIPTIONS_QUERY, subscriptions[:1000], {"data": [{"subscriptionId": "sub-0"}]}),
                graph_call(SUBSCRIPTIONS_QUERY, subscriptions[1000:], {"data": []}),
            ]
        )
        cli = AzureCli(host, StartedCommands())
        self.assertEqual([cli.readable_subscriptions(tuple(subscriptions)) for _ in range(2)], [("sub-0",)] * 2)
        self.assertEqual(len(runner.runs), 2)

    def test_vms_are_read_once(self) -> None:
        """Both parts of the run ask for the VMs; Resource Graph is asked once."""
        host, runner = self.host([graph_call(VM_QUERY, ["sub-one"], {"data": [vm_row("vm-one")]})])
        cli = AzureCli(host, StartedCommands())
        self.assertIs(cli.virtual_machines(("sub-one",)), cli.virtual_machines(("sub-one",)))
        self.assertEqual(len(runner.runs), 1)

    def test_what_changed_is_read_once_and_a_disk_with_an_earlier_holder_was_detached(self) -> None:
        """A VM and a set changed size, one disk was attached only, one was moved, and one let go."""
        rows = [
            {"id": "disk-attached", "heldBy": ""},
            {"id": "disk-let-go", "heldBy": VM_ID},
            {"id": "disk-moved", "heldBy": ""},
            {"id": "disk-moved", "heldBy": VM_ID},
            {"id": "set-resized", "heldBy": ""},
            {"id": "vm-resized", "heldBy": ""},
        ]
        host, _ = self.host([graph_call(CHANGES_QUERY, ["sub-one"], {"data": rows})])
        cli = AzureCli(host, StartedCommands())
        changed = frozenset({"disk-attached", "disk-let-go", "disk-moved", "set-resized", "vm-resized"})
        expected = Changes(changed, frozenset({"disk-let-go", "disk-moved"}))
        self.assertEqual([cli.changes(("sub-one",)) for _ in range(2)], [expected] * 2)

    def vms(self, *rows: object) -> Listed[VmRecord]:
        """Read the VMs of Resource Graph's rows."""
        host, _ = self.host([graph_call(VM_QUERY, ["sub-one"], {"data": list(rows)})])
        return AzureCli(host, StartedCommands()).virtual_machines(("sub-one",))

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
            first.data_disks,
            (
                DataDiskRef(0, DISK_ID, 128, cached=False, own=True, accelerated=False),
                DataDiskRef(1, None, 64, cached=False, own=True, accelerated=False),
                DataDiskRef(2, "", 32, cached=False, own=True, accelerated=False),
            ),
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
                facts=NO_FACTS,
            ),
        )

    def facts(self, **changes: object) -> VmFacts:
        """Read the facts of a VM whose row has changes."""
        (vm,) = self.vms(vm_row("vm-one", **changes)).read
        return vm.facts

    def test_a_vm_says_how_it_is_bought_and_what_it_may_become(self) -> None:
        """Each fact from its own field; a true is a text in either case, as Resource Graph writes it."""
        found = self.facts(
            tags={"env": "dev", "cost": 5},
            created="2025-01-15T08:00:00Z",
            scaleSet="/sets/one",
            priority="Spot",
            licence="Windows_Server",
            host="/hosts/one",
            reservation="/reservations/one",
            proximity="/placements/one",
            security="TrustedLaunch",
            hostEncryption="true",
            generation="V2",
            controller="NVMe",
            ultra="True",
            hibernation="true",
            interfaces=2,
        )
        expected = VmFacts(
            tags={"env": "dev"},
            created="2025-01-15T08:00:00Z",
            scale_set="/sets/one",
            terms=Terms("Spot", "Windows_Server", "/hosts/one", "/reservations/one", "/placements/one"),
            security="TrustedLaunch",
            host_encryption=True,
            generation="V2",
            controller="NVMe",
            ultra=True,
            hibernation=True,
            interfaces=2,
            os_disk="",
            os_cached=False,
            os_accelerated=False,
            os_on_host=False,
            own_disk=None,
        )
        self.assertEqual(found, expected)

    def test_a_vm_says_how_its_os_disk_is_kept(self) -> None:
        """A managed disk by its id; one that isn't managed, or whose id is left out, has none; one on the host."""
        for os_disk, expected in (
            ({"managedDisk": {"id": DISK_ID}, "caching": "ReadWrite"}, (DISK_ID, True, False)),
            ({"managedDisk": {"storageAccountType": "Premium_LRS"}, "caching": "None"}, ("", False, False)),
            ({"vhd": {"uri": "https://example.test/disk.vhd"}, "caching": "ReadOnly"}, ("", True, False)),
            ({"diffDiskSettings": {"option": "Local"}, "caching": "ReadOnly"}, ("", True, True)),
        ):
            facts = self.facts(osDisk=os_disk)
            with self.subTest(os_disk):
                self.assertEqual((facts.os_disk, facts.os_cached, facts.os_on_host), expected)

    def test_a_data_disk_says_how_it_is_cached_and_whether_it_is_its_vms_own(self) -> None:
        """Only a disk that was attached to the VM isn't its own; a disk with no caching setting isn't cached."""
        for caching, created, cached, own in (
            ("ReadOnly", "Attach", True, False),
            ("ReadWrite", "Empty", True, True),
            ("None", "FromImage", False, True),
            (None, None, False, True),
        ):
            disk = {"lun": 3, "managedDisk": {"id": DISK_ID}, "caching": caching, "createOption": created}
            (vm,) = self.vms(vm_row("vm-one", dataDisks=[disk])).read
            with self.subTest(caching):
                self.assertEqual(vm.data_disks, (DataDiskRef(3, DISK_ID, None, cached, own, accelerated=False),))

    def test_a_disk_says_whether_its_write_accelerator_is_on(self) -> None:
        """The OS disk and a data disk alike; a disk with no such setting has it off."""
        for setting, accelerated in (
            ({"writeAcceleratorEnabled": True}, True),
            ({"writeAcceleratorEnabled": False}, False),
        ):
            disk = {"lun": 3, "managedDisk": {"id": DISK_ID}, **setting}
            (vm,) = self.vms(vm_row("vm-one", osDisk=disk, dataDisks=[disk])).read
            with self.subTest(setting):
                self.assertEqual((vm.facts.os_accelerated, vm.data_disks[0].accelerated), (accelerated, accelerated))

    def test_the_vms_of_uniform_scale_sets_are_read_once(self) -> None:
        """They are in a table of their own, with the same fields."""
        row = vm_row("web_0", id="/sets/web/virtualMachines/0")
        host, runner = self.host([graph_call(SET_VM_QUERY, ["sub-one"], {"data": [row]})])
        cli = AzureCli(host, StartedCommands())
        for _ in range(2):
            (vm,) = cli.set_virtual_machines(("sub-one",)).read
            self.assertEqual((vm.id, vm.name), ("/sets/web/virtualMachines/0", "web_0"))
        self.assertEqual(len(runner.runs), 1)

    def test_scale_sets_are_read_by_their_ids(self) -> None:
        """In lowercase, with their VMs' terms; one that can't be read is left out."""
        terms = {"priority": "Spot", "licence": "RHEL_BYOS", "host": "/h", "reservation": "/r", "proximity": "/p"}
        row = {"id": "/Sets/Web", "size": "Standard_D4s_v5", "tags": {"env": "qa"}, **terms}
        rows = [row, {**row, "id": "/Sets/Odd", "size": None}]
        host, _ = self.host([graph_call(SCALE_SET_QUERY, ["sub-one"], {"data": rows})])
        web = ScaleSet("/sets/web", "Standard_D4s_v5", {"env": "qa"}, Terms(*terms.values()))
        self.assertEqual(AzureCli(host, StartedCommands()).scale_sets(("sub-one",)), {"/sets/web": web})

    def test_only_an_autoscale_setting_that_is_on_counts(self) -> None:
        """One that doesn't say is on, as Azure takes it."""
        rows = [
            {"target": f"/sets/{name}", "enabled": said}
            for name, said in (("on", "true"), ("off", "false"), ("unset", ""), ("capital", "False"))
        ]
        host, _ = self.host([graph_call(AUTOSCALE_QUERY, ["sub-one"], {"data": rows})])
        self.assertEqual(AzureCli(host, StartedCommands()).autoscaled(("sub-one",)), {"/sets/on", "/sets/unset"})

    def test_subscriptions_and_resource_groups_are_read_with_their_tags(self) -> None:
        """A resource group by its type, both in either case; one that can't be read is left out. They are read once."""
        subscription = {
            "type": "microsoft.resources/subscriptions",
            "subscriptionId": "sub-one",
            "name": "Alpha",
            "tags": {"env": "prod"},
            "offer": "MSDNDevTest_2014-09-01",
        }
        group = {
            "type": "Microsoft.Resources/subscriptions/resourceGroups",
            "subscriptionId": "sub-one",
            "name": "Group-One",
            "tags": None,
            "offer": None,
        }
        rows = [subscription, group, {**group, "name": None}]
        host, _ = self.host([graph_call(CONTAINERS_QUERY, ["sub-one"], {"data": rows})])
        cli = AzureCli(host, StartedCommands())
        expected = {
            ("sub-one", ""): Container("sub-one", False, "Alpha", {"env": "prod"}, "MSDNDevTest_2014-09-01"),
            ("sub-one", "group-one"): Container("sub-one", True, "Group-One", {}, ""),
        }
        self.assertEqual([cli.containers(each) for each in (("sub-one",), ["sub-one"])], [expected, expected])

    def test_some_offers_pay_no_windows_price(self) -> None:
        """Dev/Test's, those of Visual Studio, partners and start-ups, and one that isn't known."""
        paying = {
            "PayAsYouGo_2014-09-01": True,
            "EnterpriseAgreement_2014-09-01": True,
            "MSDNDevTest_2014-09-01": False,
            "CSPDEVTEST_2018-05-01": False,
            "MSDN_2014-09-01": False,
            "MPN_2014-09-01": False,
            "BizSpark_2014-09-01": False,
            "": False,
        }
        found = {offer: Container("sub-one", False, "Alpha", {}, offer).windows_price for offer in paying}
        self.assertEqual(found, paying)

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

    def test_a_disk_with_azure_disk_encryption_says_so(self) -> None:
        """Resource Graph writes a true in either case, a false, or nothing for a disk with no such settings."""
        rows = [disk_row(f"disk-{said}", ade=said) for said in ("true", "True", "false", "")]
        host, _ = self.host([graph_call(DISK_QUERY, ["sub-one"], {"data": rows})])
        found = AzureCli(host, StartedCommands()).managed_disks(["sub-one"])
        self.assertEqual([disk.ade for disk in found.read], [True, True, False, False])

    def test_the_query_gives_azure_disk_encryption_as_a_text(self) -> None:
        """Resource Graph gives tobool's true as 1, which no record could be read with."""
        self.assertIn("ade = tostring(properties.encryptionSettingsCollection.enabled)", DISK_QUERY)

    def test_a_managed_group_that_cannot_be_read_fails_them_all(self) -> None:
        """The group may be a cluster's, whose VMs would count twice."""
        rows = [{"subscriptionId": "sub-one", "name": "group-nodes", "managedBy": None}]
        host, _ = self.host([graph_call(MANAGED_GROUPS_QUERY, ["sub-one"], {"data": rows})])
        with self.assertRaisesRegex(UnexpectedResponse, r"data\[0\]\.managedBy is missing"):
            AzureCli(host, StartedCommands()).managed_groups(["sub-one"])

    def test_machines_own_disks_come_from_the_records_of_the_vms(self) -> None:
        """A VM's goes with it only when its delete option says so; a scale set's machine always takes its own.

        A disk on local storage needs no kind. One with no size and one with neither aren't known, and a row that can't
        be read leaves out only itself. The records are those of every other read: they are read once.
        """
        scaled = "virtualMachineScaleSets/pool-one/virtualMachines/"
        disks = [
            ("vm-one", own_disk(deleteOption="Delete")),
            ("vm-two", own_disk()),
            ("vm-three", own_disk(deleteOption="Detach")),
            ("no-size", own_disk(diskSizeGB=None)),
            ("no-kind", own_disk(managedDisk=None)),
            ("no-disk", None),
            ("unreadable", own_disk(diskSizeGB="128 GB")),
        ]
        on_host = own_disk(diskSizeGB=300, managedDisk=None, diffDiskSettings={"option": "Local"})
        vms = {"data": [vm_row(name, osDisk=disk) for name, disk in disks]}
        set_vms = {"data": [vm_row(f"{scaled}0", osDisk=own_disk()), vm_row(f"{scaled}1", osDisk=on_host)]}
        host, runner = self.host(
            [
                graph_call(VM_QUERY, ["sub-one", "sub-two"], vms),
                graph_call(SET_VM_QUERY, ["sub-one", "sub-two"], set_vms),
            ]
        )
        cli = AzureCli(host, StartedCommands())
        prefix = "/subscriptions/sub-one/"
        expected = {
            f"{prefix}vm-one": OsDisk("Premium_LRS", 128, False, True),
            f"{prefix}vm-two": OsDisk("Premium_LRS", 128, False, False),
            f"{prefix}vm-three": OsDisk("Premium_LRS", 128, False, False),
            f"{prefix}{scaled}0".lower(): OsDisk("Premium_LRS", 128, False, True),
            f"{prefix}{scaled}1".lower(): OsDisk("", 300, True, True),
        }
        self.assertEqual([cli.os_disks(("sub-one", "sub-two")) for _ in range(2)], [expected, expected])
        self.assertEqual(len(runner.runs), 2)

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
        """Once each: a disk's performance figures are None where it has none; managed groups name their manager."""
        disk = disk_row(
            DISK_ID,
            location="West Europe",
            tags={"env": "dev", "cost": 5},
            state="Reserved",
            holder=VM_ID,
            osType="Windows",
            created="2025-01-15T08:00:00Z",
            bursting="true",
            sector=4096,
            image="/images/one",
            encryption="EncryptionAtRestWithCustomerKey",
        )
        group = {"subscriptionId": "sub-one", "name": "group-nodes", "managedBy": "/subscriptions/sub-one/clusters/one"}
        host, runner = self.host(
            [
                graph_call(DISK_QUERY, ["sub-one"], {"data": [disk]}),
                graph_call(MANAGED_GROUPS_QUERY, ["sub-one"], {"data": [group]}),
            ]
        )
        cli = AzureCli(host, StartedCommands())
        record = DiskRecord(
            id=DISK_ID,
            subscription="sub-one",
            location="westeurope",
            sku="Premium_LRS",
            tier="P10",
            size_gb=128,
            iops=None,
            mbps=None,
            ade=False,
            max_shares=None,
            resource_group="group-one",
            tags={"env": "dev"},
            state="Reserved",
            holder=VM_ID,
            os_type="Windows",
            created="2025-01-15T08:00:00Z",
            bursting=True,
            sector=4096,
            image="/images/one",
            encryption="EncryptionAtRestWithCustomerKey",
        )
        for _ in range(2):
            self.assertEqual(cli.managed_disks(["sub-one"]), Listed((record,), ()))
            self.assertEqual(
                cli.managed_groups(["sub-one"]),
                [ManagedGroup("sub-one", "group-nodes", "/subscriptions/sub-one/clusters/one")],
            )
        self.assertEqual(len(runner.runs), 2)

    def test_a_managed_group_names_the_type_that_runs_it(self) -> None:
        """By its subscription and its name in lowercase; a group whose managedBy names no type is no cluster's."""
        found = managing_types(
            [
                ManagedGroup(
                    "sub-one", "MC_One", "/subscriptions/s/providers/Microsoft.ContainerService/managedClusters/a"
                ),
                ManagedGroup("sub-one", "lake", "/subscriptions/s/providers/Microsoft.Databricks/workspaces/b"),
                ManagedGroup("sub-one", "odd", "somebody"),
            ]
        )
        cluster = found["sub-one", "mc_one"]
        self.assertEqual(cluster, "Microsoft.ContainerService/managedClusters")
        self.assertEqual(found["sub-one", "lake"], "Microsoft.Databricks/workspaces")
        self.assertEqual(found["sub-one", "odd"], "unknown")
        self.assertEqual([cluster_node(each) for each in (cluster, "unknown", None)], [True, False, False])

    def test_the_vms_of_a_uniform_scale_set_are_told_by_their_ids(self) -> None:
        """A Uniform set's VM is a part of its set, in either case; a Flexible set's is a VM like any other."""
        vm = "/subscriptions/s/providers/Microsoft.Compute/virtualMachineScaleSets/web/virtualMachines/0"
        self.assertTrue(in_uniform_set(vm))
        self.assertTrue(in_uniform_set(vm.lower()))
        self.assertFalse(in_uniform_set(VM_ID))


class ContainersPlanTest(CloudTestCase):
    """A subscription's plan of Defender for Containers."""

    URL = "/subscriptions/sub-one/providers/Microsoft.Security/pricings/Containers?api-version=2024-01-01"
    ARGV = az("rest", "--method", "get", "--url", URL)

    def plan(self, call: Call) -> bool:
        """Read the plan of sub-one twice, through one call."""
        host, runner = self.host([call])
        cli = AzureCli(host, StartedCommands())
        found = [cli.containers_plan("sub-one") for _ in range(2)]
        self.assertEqual((found[0], len(runner.runs)), (found[1], 1))
        return found[0]

    def test_only_a_plan_that_is_on_with_no_trial_left_is_paid(self) -> None:
        """A trial has days left at first and PT0S from then on; a plan that is off has it whole."""
        plans = {("Standard", "PT0S"): True, ("Standard", "P26DT17H24M"): False, ("Free", "PT0S"): False}
        for (tier, trial), paid in plans.items():
            with self.subTest(tier, trial=trial):
                properties = {"pricingTier": tier, "subPlan": None, "freeTrialRemainingTime": trial}
                self.assertEqual(self.plan(answer(self.ARGV, {"properties": properties})), paid)

    def test_a_subscription_that_never_turned_a_plan_on_pays_none(self) -> None:
        """Defender for Cloud answers that it isn't registered, as a failure."""
        error = 'ERROR: Not Found({"error":{"code":"Subscription Not Registered","message":"Please register to it"}})'
        self.assertFalse(self.plan(failing(self.ARGV, error)))

    def test_a_plan_that_can_not_be_read_is_not_taken_as_off(self) -> None:
        """A refused read, an answer with no tier, and a plan that is on and doesn't say what is left of its trial."""
        answers = {
            "access denied": failing(self.ARGV, "ERROR: Forbidden({})"),
            "unexpected answer: Microsoft.Security/pricings.properties.pricingTier is missing": answer(
                self.ARGV, {"properties": {}}
            ),
            "unexpected answer: Microsoft.Security/pricings.properties.freeTrialRemainingTime is missing": answer(
                self.ARGV, {"properties": {"pricingTier": "Standard"}}
            ),
        }
        for reason, each in answers.items():
            with self.subTest(reason), self.assertRaisesRegex(AssessmentError, f"^{re.escape(reason)}$"):
                self.plan(each)

    def test_what_may_be_unused_is_read_as_its_rows_on_every_page(self) -> None:
        """The first page's token asks for the second."""
        pages = [
            graph_call(RESOURCES_QUERY, ["sub-one"], {"data": [{"name": "ip-one"}], "$skipToken": "more"}),
            graph_call(RESOURCES_QUERY, ["sub-one"], {"data": [{"name": "ip-two"}]}, "more"),
        ]
        host, _ = self.host(pages)
        rows = AzureCli(host, StartedCommands()).resources(["sub-one"])
        self.assertEqual([row.text("name") for row in rows], ["ip-one", "ip-two"])

    def test_the_machines_of_a_reservation_are_those_it_is_charged_for(self) -> None:
        """Azure Compute lists the VMs that are in it, and leaves the list out when there are none.

        A raise to ten machines that failed leaves it charged for the four it had.
        """
        reservation = "/subscriptions/sub-one/providers/Microsoft.Compute/capacityReservationGroups/a/b"
        url = f"{reservation}?api-version=2024-07-01&%24expand=instanceView"
        view = {"instanceView": {"utilizationInfo": {"currentCapacity": 4}}}
        for vms, number in (({"virtualMachinesAssociated": [{"id": "a"}, {"id": "b"}]}, 2), ({}, 0)):
            with self.subTest(number):
                host, _ = self.host([rest_get(url, {"sku": {"capacity": 10}, "properties": {**view, **vms}})])
                use = AzureCli(host, StartedCommands()).reserved_machines(reservation)
                self.assertEqual(use, ReservedMachines(charged=4, vms=number))

    def test_a_reservation_that_does_not_say_what_it_is_charged_for_is_not_read(self) -> None:
        """Without what it is charged for, nothing is known of it."""
        empty: Dict[str, object] = {"instanceView": {"utilizationInfo": {}}}
        for properties, missing in (
            ({}, "instanceView"),
            (empty, "instanceView.utilizationInfo.currentCapacity"),
        ):
            with self.subTest(missing):
                url = "/one?api-version=2024-07-01&%24expand=instanceView"
                host, _ = self.host([rest_get(url, {"properties": properties})])
                with self.assertRaisesRegex(UnexpectedResponse, f"properties.{missing} is missing$"):
                    AzureCli(host, StartedCommands()).reserved_machines("/one")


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
    """Azure Monitor's batch reads."""

    BATCH = MetricBatch(
        subscription="sub-one",
        region="westeurope",
        namespace="Microsoft.Compute/virtualMachines",
        resources=(VM_ID.lower(),),
        metrics=("Data Disk Read Operations/Sec", "Data Disk Write Bytes/sec"),
        aggregations=("Maximum", "Average"),
        interval="PT1H",
        dimension="LUN",
    )
    WINDOW = Window(datetime(2026, 1, 4, 9, tzinfo=timezone.utc), datetime(2026, 1, 5, 9, tzinfo=timezone.utc))

    def argv(
        self, host: str = "metrics.monitor.azure.com", dimension: str = "&filter=LUN%20eq%20%27%2A%27&top=500"
    ) -> List[str]:
        """Give the call that reads BATCH over WINDOW."""
        url = (
            f"https://westeurope.{host}/subscriptions/sub-one/metrics:getBatch?api-version=2023-10-01"
            "&metricnamespace=Microsoft.Compute%2FvirtualMachines"
            "&metricnames=Data%20Disk%20Read%20Operations%2FSec%2CData%20Disk%20Write%20Bytes%2Fsec"
            "&starttime=2026-01-04T09%3A00%3A00Z&endtime=2026-01-05T09%3A00%3A00Z&interval=PT1H"
            f"&aggregation=Maximum%2CAverage{dimension}"
        )
        body = json.dumps({"resourceids": [VM_ID.lower()]})
        return az("rest", "--method", "post", "--resource", f"https://{host}", "--url", url, "--body", body)

    def cli(self, *calls: Call, cloud: str = "AzureCloud") -> AzureCli:
        """Read calls, signed in to an Azure cloud."""
        host, _ = self.host([answer(az("cloud", "show"), {"name": cloud}), *calls])
        return AzureCli(host, StartedCommands())

    def test_each_resources_series_are_read_by_the_dimension_asked(self) -> None:
        """Each point gives what was asked of it, or None where there is no data; its resource's id is in lowercase."""
        points = [
            {"timeStamp": "2026-01-04T09:00:00Z", "maximum": 120, "average": 40.5},
            {"timeStamp": "2026-01-04T10:00:00Z", "minimum": 1, "count": 60},
        ]
        values = [{"name": {"value": "Microsoft.ResourceId"}, "value": VM_ID}, {"name": {"value": "Lun"}, "value": "3"}]
        metric = {
            "name": {"value": "Data Disk Read Operations/Sec"},
            "errorCode": "Success",
            "timeseries": [{}, {"metadatavalues": values, "data": points}],
        }
        cli = self.cli(answer(self.argv(), {"values": [{"resourceid": VM_ID.upper(), "value": [metric]}]}))
        series = (
            MetricSeries("Data Disk Read Operations/Sec", "", ()),
            MetricSeries(
                "Data Disk Read Operations/Sec",
                "3",
                (
                    MetricPoint("2026-01-04T09:00:00Z", 120.0, None, 40.5, None),
                    MetricPoint("2026-01-04T10:00:00Z", None, 1.0, None, 60.0),
                ),
            ),
        )
        self.assertEqual(cli.metric_batch(self.BATCH, self.WINDOW), {VM_ID.lower(): ResourceMetrics(series, "")})

    def test_a_metrics_failure_is_kept_by_its_code(self) -> None:
        """A metric that says Success or nothing didn't fail; the first failure's code is kept."""
        codes = ["Success", None, "InternalError", "Other"]
        metrics: List[Dict[str, object]] = [
            {"name": {"value": "Percentage CPU"}, "errorCode": code, "timeseries": []} for code in codes
        ]
        cli = self.cli(answer(self.argv(), {"values": [{"resourceid": VM_ID, "value": metrics}]}))
        found = cli.metric_batch(self.BATCH, self.WINDOW)
        self.assertEqual(found, {VM_ID.lower(): ResourceMetrics((), "InternalError")})

    def test_a_resource_whose_answer_cannot_be_read_gives_only_its_own_reason(self) -> None:
        """One metric of the first has no name; the second is read, and what says no id is nobody's."""
        good: Dict[str, object] = {"name": {"value": "Percentage CPU"}}
        values = [
            {"resourceid": VM_ID, "value": [good, {"timeseries": []}]},
            {"resourceid": "/vms/two", "value": [good]},
            {"value": [good]},
        ]
        found = self.cli(answer(self.argv(), {"values": values})).metric_batch(self.BATCH, self.WINDOW)
        reason = "its record can't be read: value[1].name is missing"
        self.assertEqual(
            {name: found[name] for name in (VM_ID.lower(), "/vms/two")},
            {VM_ID.lower(): ResourceMetrics((), reason), "/vms/two": ResourceMetrics((), "")},
        )

    def test_metrics_with_no_dimension_ask_for_none(self) -> None:
        """Nothing splits them, so no filter and no number of series is asked."""
        cli = self.cli(answer(self.argv(dimension=""), {"values": []}))
        self.assertEqual(cli.metric_batch(replace(self.BATCH, dimension=""), self.WINDOW), {})

    def test_each_azure_cloud_answers_at_its_own_address(self) -> None:
        """The US government's and China's clouds have their own; a cloud the run doesn't know is named."""
        hosts = {
            "AzureUSGovernment": "metrics.monitor.azure.us",
            "AzureChinaCloud": "metrics.monitor.azure.cn",
        }
        for cloud, host in hosts.items():
            cli = self.cli(
                answer(self.argv(host), {"values": []}), answer(self.argv(host), {"values": []}), cloud=cloud
            )
            # The cloud's name is read once.
            self.assertEqual([cli.metric_batch(self.BATCH, self.WINDOW) for _ in range(2)], [{}, {}])
        with self.assertRaisesRegex(CommandFailed, r"^Azure Monitor's address in AzureStack is not known$"):
            self.cli(cloud="AzureStack").metric_batch(self.BATCH, self.WINDOW)

    def test_a_cloud_shell_that_gives_no_token_for_azure_monitor_says_to_sign_in(self) -> None:
        """Cloud Shell's own sign-in gives tokens for the services it lists only; az login gives them for all."""
        refused = (
            "ERROR: A Cloud Shell credential problem occurred. When you report the issue with the error below, please "
            "mention the hostname 'SandboxHost-1'\nAudience https://metrics.monitor.azure.com is not a supported MSI "
            "token audience.\n"
        )
        reason = "^Cloud Shell sign-in issue; run az login, then run this again$"
        with self.assertRaisesRegex(NotSignedIn, reason):
            self.cli(failing(self.argv(), refused)).metric_batch(self.BATCH, self.WINDOW)


class CostTest(CloudTestCase):
    """Cost Management."""

    def test_each_page_of_a_bill_is_read_with_the_same_query(self) -> None:
        """A row is read by the names of its columns, and one that names no meter has none."""
        following = "https://management.azure.com" + COSTS_URL + "&$skiptoken=two"
        first = cost_page([(45.5, 720, "Reservation", "Meter-One"), (3.0, 1.5, "OnDemand", None)], following)
        second = cost_page([(1, 2.0, "", "meter-two")])
        host, runner = self.host([answer(cost_query(COSTS_URL), first), answer(cost_query(following), second)])
        self.assertEqual(
            AzureCli(host, StartedCommands()).cost_rows("sub-one", DAYS),
            [
                AzureCost("Meter-One", "Reservation", 720.0, 45.5),
                AzureCost("", "OnDemand", 1.5, 3.0),
                AzureCost("meter-two", "", 2.0, 1.0),
            ],
        )
        self.assertEqual(len(runner.argvs), 2)

    def test_a_subscription_with_no_lines_has_no_rows(self) -> None:
        """A bill with nothing of the kinds that are read."""
        host, _ = self.host([answer(cost_query(COSTS_URL), cost_page([]))])
        self.assertEqual(AzureCli(host, StartedCommands()).cost_rows("sub-one", DAYS), [])

    def test_a_bill_of_another_shape_is_unexpected(self) -> None:
        """A column that isn't there, or a figure that isn't one, is named by its place and fails the bill."""
        no_cost = {"columns": [{"name": "Cost"}, {"name": "UsageQuantity"}, {"name": "PricingModel"}]}
        for page, message in (
            ({"properties": {**no_cost, "rows": [[1.0, 2.0, "OnDemand"]]}}, r"rows\[0\]\.CostUSD is missing$"),
            (cost_page([("1.0", 2.0, "OnDemand", "m")]), r"rows\[0\]\.CostUSD is not a number$"),
            (cost_page([(1.0, 2.0, None, "m")]), r"rows\[0\]\.PricingModel is missing$"),
        ):
            host, _ = self.host([answer(cost_query(COSTS_URL), page)])
            with self.assertRaisesRegex(
                UnexpectedResponse, r"^unexpected answer: Cost Management\.properties\." + message
            ):
                AzureCli(host, StartedCommands()).cost_rows("sub-one", DAYS)

    def test_a_bill_that_shows_no_charges_says_which_setting_hides_them(self) -> None:
        """The account's, the department's or the partner's view charges are off; without a role, access is denied."""
        for code, message in (
            ("AccountCostDisabled", "view charges is off"),
            ("DepartmentCostDisabled", "view charges is off"),
            ("IndirectCostDisabled", "view charges is off"),
            ("RBACAccessDenied", "access denied"),
        ):
            stderr = f'ERROR: Forbidden({{"error":{{"code":"{code}","message":"..."}}}})'
            host, _ = self.host([failing(cost_query(COSTS_URL), stderr)])
            with self.assertRaisesRegex(AccessDenied, f"^{message}$"):
                AzureCli(host, StartedCommands()).cost_rows("sub-one", DAYS)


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

    def test_a_size_says_what_its_machines_may_be(self) -> None:
        """Encryption at host and fewer vCPUs are capabilities it lists; a DC- or EC-series size is confidential.

        It has Spot machines unless it says it has none.
        """
        capabilities = [
            {"name": "vCPUs", "value": "8"},
            {"name": "vCPUsAvailable", "value": "4"},
            {"name": "EncryptionAtHostSupported", "value": "True"},
        ]
        size = self.size(capabilities=capabilities)
        self.assertEqual((size.encryption_at_host, size.constrained, size.confidential), (True, True, False))
        whole = [{"name": "vCPUs", "value": "4"}, {"name": "vCPUsAvailable", "value": "4"}]
        size = self.size(capabilities=whole)
        self.assertEqual((size.encryption_at_host, size.constrained), (False, False))
        for value, spot in {"True": True, "False": False, "": True}.items():
            size = self.size(capabilities=[{"name": "LowPriorityCapable", "value": value}])
            self.assertEqual(size.spot, spot)
        names = {
            "Standard_DC4as_v5": True,
            "standard_ec8ads_v5": True,
            "Standard_D4s_v5": False,
            "Standard_E4s_v5": False,
        }
        found = self.sizes(*(self.sku("virtualMachines", name) for name in names))
        self.assertEqual({name: found[name.lower()].confidential for name in names}, names)

    def test_a_sizes_gpus_are_those_it_is_known_to_have_whole(self) -> None:
        """Its name says which, in any letter case, and the list of sizes how many; one without a number has none known.

        These are the sizes of Microsoft's pages. Those with a part of a GPU list one GPU too: an NV6ads A10 v5 has a
        sixth, an NC36ds RTX PRO 6000 a quarter, and the V710 sizes parts of an AMD one.
        """
        t4, a10, rtx = ("NVIDIA", "T4", 16384), ("NVIDIA", "A10", 24576), ("NVIDIA", "RTX PRO 6000", 98304)
        a100, h100 = ("NVIDIA", "A100", 81920), ("NVIDIA", "H100 NVL", 96256)
        whole = {
            "Standard_NC4as_T4_v3": (*t4, 1),
            "standard_nc64as_t4_v3": (*t4, 4),
            "Standard_NV36ads_A10_v5": (*a10, 1),
            "Standard_NV36adms_A10_v5": (*a10, 1),
            "Standard_NV72ads_A10_v5": (*a10, 2),
            "Standard_NC24ads_A100_v4": (*a100, 1),
            "Standard_NC96ads_A100_v4": (*a100, 4),
            "Standard_NC40ads_H100_v5": (*h100, 1),
            "Standard_NC80adis_H100_v5": (*h100, 2),
            "Standard_NC144ds_xl_RTXPRO6000BSE_v6": (*rtx, 1),
            "Standard_NC288lds_xl_RTXPRO6000BSE_v6": (*rtx, 2),
            "Standard_ND96asr_v4": ("NVIDIA", "A100 SXM", 40960, 8),
            "Standard_ND96amsr_A100_v4": ("NVIDIA", "A100 SXM", 81920, 8),
            "Standard_ND96isr_H100_v5": ("NVIDIA", "H100 SXM", 81920, 8),
            "Standard_ND96isr_H200_v5": ("NVIDIA", "H200 SXM", 144384, 8),
            "Standard_ND96isr_MI300X_v5": ("AMD", "MI300X", 196608, 8),
        }
        parts = (
            "Standard_NV6ads_A10_v5",
            "Standard_NV18ads_A10_v5",
            "Standard_NC36ds_xl_RTXPRO6000BSE_v6",
            "Standard_NV4ads_V710_v5",
            "Standard_NC6s_v3",
            "Standard_NC4as_T4_v3_Promo",
            "Standard_D4s_v5",
        )
        numbers = {**{name: gpus[3] for name, gpus in whole.items()}, **dict.fromkeys(parts, 1)}
        listed = {name: [{"name": "GPUs", "value": str(number)}] for name, number in numbers.items()}
        found = self.sizes(*(self.sku("virtualMachines", name, capabilities=said) for name, said in listed.items()))
        expected = {name: Gpus(*whole[name]) if name in whole else None for name in numbers}
        self.assertEqual({name: found[name.lower()].gpus for name in numbers}, expected)
        for said in ([], [{"name": "GPUs", "value": "0"}]):
            size = self.sizes(self.sku("virtualMachines", "Standard_NC4as_T4_v3", capabilities=said))
            self.assertIsNone(size["standard_nc4as_t4_v3"].gpus)

    def test_a_size_says_what_it_holds(self) -> None:
        """Each from its own capability; the cache's throughput is the lower of its reads' and its writes'."""
        said = {
            "ACUs": "195",
            "vCPUsPerCore": "2",
            "MaxNetworkInterfaces": "4",
            "CombinedTempDiskAndCachedIOPS": "19000",
            "CombinedTempDiskAndCachedReadBytesPerSecond": "250000000",
            "CombinedTempDiskAndCachedWriteBytesPerSecond": "200000000",
            "MaxResourceVolumeMB": "76800",
            "DiskControllerTypes": "SCSI,NVMe",
            "HyperVGenerations": "V1,V2",
            "EncryptionAtHostSupported": "True",
            "AcceleratedNetworkingEnabled": "True",
            "RetirementDateUtc": "05/01/2028",
        }
        read = self.size(capabilities=[{"name": name, "value": value} for name, value in said.items()])
        self.assertEqual((read.acus, read.threads_per_core, read.max_interfaces), (195, 2, 4))
        self.assertEqual((read.cached_iops, read.cached_mbps, read.temp_disk_mb), (19000, 200, 76800))
        self.assertEqual((read.controllers, read.generations), ({"SCSI", "NVMe"}, {"V1", "V2"}))
        self.assertTrue(read.encryption_at_host and read.accelerated_network and read.retires and read.trusted_launch)

    def test_a_size_that_lists_nothing(self) -> None:
        """Every size takes SCSI that names no controller, and none is known to have anything else."""
        read = self.size()
        self.assertEqual((read.acus, read.threads_per_core, read.max_interfaces), (None, None, None))
        self.assertEqual((read.cached_iops, read.cached_mbps, read.temp_disk_mb), (None, None, 0))
        self.assertEqual(read.controllers, {"SCSI"})
        self.assertFalse(read.encryption_at_host or read.accelerated_network or read.retires or read.trusted_launch)

    def test_trusted_launch_is_of_generation_2_where_it_isnt_turned_off(self) -> None:
        """A size says only that it has it not."""
        for generations, disabled, has in (("V1,V2", "False", True), ("V1,V2", "True", False), ("V1", "", False)):
            listed = {"HyperVGenerations": generations, "TrustedLaunchDisabled": disabled}
            read = self.size(capabilities=[{"name": name, "value": value} for name, value in listed.items()])
            with self.subTest(listed):
                self.assertIs(read.trusted_launch, has)

    def test_a_size_that_azure_keeps_retires_in_the_year_9999(self) -> None:
        """Any other day is one that Azure has set."""
        for day, retires in (("01/01/9999", False), ("11/15/2028", True)):
            with self.subTest(day):
                read = self.size(capabilities=[{"name": "RetirementDateUtc", "value": day}])
                self.assertIs(read.retires, retires)

    def test_a_capability_of_another_form_is_not_listed(self) -> None:
        """A capability the run reads as a number or a flag, written otherwise, reads as one the SKU doesn't list."""
        for value in ("four", "12a", "4.5", "-4", "", "\N{SUPERSCRIPT TWO}", "9" * 19, "9" * 5000):
            with self.subTest(value[:20]):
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
