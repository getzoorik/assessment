"""The clusters each cloud lists, and how each is read, decided from its settings."""

import unittest
from dataclasses import replace
from typing import Dict, Mapping, Optional, Sequence
from unittest import mock

from tests.replay.clusters import AKS
from tests.replay.fake_cloud import VirtualClock
from tests.replay.scenarios import ACCOUNT, AWS_SCOPE, AZURE_SCOPE, EU, FACTS, SUB
from tests.unit.clis import CloudTestCase, answer, az
from tests.unit.records import eks_record
from tests.unit.test_collect import INSTANCES, karpenter, managed, node, provider, snapshot
from zoorik.cloud.aws import AwsCli
from zoorik.cloud.azure import AksSku, AzureCli
from zoorik.cloud.fields import Listed, Record, Unreadable
from zoorik.cloud.keys import AWS, AZURE
from zoorik.cloud.started import StartedCommands
from zoorik.errors import AccessDenied, ApiUnreachable
from zoorik.kubectl.direct import UNREACHABLE, DirectKubeApi
from zoorik.kubectl.invoke import InvokeKubeApi
from zoorik.kubectl.objects import Node
from zoorik.kubectl.usage import SampleWindow
from zoorik.kubernetes.aws_facts import AwsFacts
from zoorik.kubernetes.azure_facts import AzureFacts
from zoorik.kubernetes.discovery import (
    NO_NAME,
    PRIVATE_ENDPOINT,
    STOPPED_REASON,
    AksDirect,
    AksInvoke,
    AksSource,
    EksDirect,
    EksSource,
    Found,
    Readers,
)
from zoorik.kubernetes.model import ClusterRead, Hold, NotAssessed


def record(name: Optional[str], location: Optional[str] = "westeurope", **changes: object) -> Dict[str, object]:
    """Make one record of az aks list, with changes."""
    return {
        "name": name,
        "resourceGroup": "group-one",
        "location": location,
        "powerState": {"code": "Running"},
        **changes,
    }


def ignore(done: int, total: int) -> None:
    """Take a read's progress, which these tests don't check."""


class AksSourceTest(CloudTestCase):
    """AksSource."""

    def found(self, records: Sequence[Dict[str, object]]) -> Found:
        """List the clusters of the one subscription from records."""
        host, _ = self.host([answer(az("aks", "list", "--subscription", SUB), list(records))])
        azure = AzureCli(host, StartedCommands())
        readers = Readers(lambda config: DirectKubeApi(host, config), lambda cluster: InvokeKubeApi(azure, cluster))
        return AksSource(azure, AZURE_SCOPE, readers, self.facts, VirtualClock(FACTS.started)).clusters(ignore)

    def setUp(self) -> None:
        """Give each record's name as its facts."""
        super().setUp()
        self.facts = mock.create_autospec(AzureFacts, instance=True)
        self.facts.facts.side_effect = lambda each: each.name

    def test_a_cluster_is_known_by_its_record_whether_it_is_read_or_not(self) -> None:
        """One that is read, one that is stopped and one whose command invoke is off; not one with no record."""
        hidden = {"enablePrivateCluster": True, "disableRunCommand": True}
        found = self.found(
            [
                record("cluster-public"),
                record("cluster-stopped", powerState={"code": "Stopped"}),
                record("cluster-hidden", apiServerAccessProfile=hidden),
                record("cluster-odd", None),
            ]
        )
        self.assertEqual(len(found.targets), 1)
        names = ["cluster-hidden", "cluster-public", "cluster-stopped"]
        self.assertEqual([each.cluster.name for each in found.known], names)
        self.assertEqual([each.facts() for each in found.known], names)

    def test_only_a_stopped_cluster_is_left_unread_for_its_power(self) -> None:
        """A cluster whose power Azure doesn't report, or reports as anything but Stopped, is read as a running one."""
        found = self.found(
            [
                record("cluster-running"),
                record("cluster-silent", powerState=None),
                record("cluster-starting", powerState={"code": "Starting"}),
                record("cluster-stopped", powerState={"code": "Stopped"}),
            ]
        )
        self.assertTrue(all(isinstance(target, AksDirect) for target in found.targets))
        self.assertEqual(
            [target.cluster.name for target in found.targets],
            ["cluster-running", "cluster-silent", "cluster-starting"],
        )
        self.assertEqual(
            found.not_assessed, (NotAssessed(AZURE, SUB, "westeurope", "cluster-stopped", STOPPED_REASON, runs=False),)
        )

    def test_each_vcpu_of_a_cluster_of_aks_automatic_has_a_fee(self) -> None:
        """Whether kubectl reads the cluster or command invoke does; those of another cluster have none."""
        api = mock.create_autospec(DirectKubeApi, instance=True)
        api.read.return_value = snapshot([])
        readers = Readers(direct=lambda config: api, invoke=lambda cluster: api)
        cli = mock.create_autospec(AzureCli, instance=True)
        cli.write_kubeconfig.return_value = "kubeconfig"
        for automatic in (True, False):
            aks = replace(AKS, sku=AksSku("Automatic" if automatic else "Base", "Standard"))
            for target in (AksDirect(cli, aks, readers), AksInvoke(aks, lambda cluster: api)):
                with self.subTest(automatic, target=type(target)):
                    self.assertEqual(target.read(SampleWindow(0)).vcpu_fee, automatic)

    def test_why_a_cluster_takes_no_arm_machines_is_read_with_it(self) -> None:
        """Whether kubectl reads the cluster or command invoke does, as its Windows licence is."""
        api = mock.create_autospec(DirectKubeApi, instance=True)
        api.read.return_value = snapshot([])
        readers = Readers(direct=lambda config: api, invoke=lambda cluster: api)
        cli = mock.create_autospec(AzureCli, instance=True)
        cli.write_kubeconfig.return_value = "kubeconfig"
        for version, no_arm in (("1.29.0", "ARM machines need Kubernetes 1.30 with Defender"), ("1.30.0", "")):
            aks = replace(AKS, defender=True, version=version, licence="Windows_Server")
            for target in (AksDirect(cli, aks, readers), AksInvoke(aks, lambda cluster: api)):
                with self.subTest(version, target=type(target)):
                    found = target.read(SampleWindow(0))
                    self.assertEqual((found.no_arm, found.licence, found.vcpu_fee), (no_arm, "Windows_Server", False))

    def test_what_keeps_a_pools_machines_charged_for(self) -> None:
        """Whether kubectl reads the cluster or command invoke does; a pool on both is on its hosts."""
        api = mock.create_autospec(DirectKubeApi, instance=True)
        api.read.return_value = snapshot([])
        readers = Readers(direct=lambda config: api, invoke=lambda cluster: api)
        cli = mock.create_autospec(AzureCli, instance=True)
        cli.write_kubeconfig.return_value = "kubeconfig"
        aks = replace(AKS, reserved_pools=frozenset({"one", "both"}), host_pools=frozenset({"two", "both"}))
        expected = {
            "node pool one": Hold.RESERVATION,
            "node pool two": Hold.HOST,
            "node pool both": Hold.HOST,
        }
        for target in (AksDirect(cli, aks, readers), AksInvoke(aks, lambda cluster: api)):
            with self.subTest(target=type(target)):
                self.assertEqual(target.read(SampleWindow(0)).holds, expected)

    def test_a_record_that_cant_be_read_names_only_its_cluster(self) -> None:
        """The other cluster is read; each unreadable one is named by the region and name its record gives."""
        found = self.found(
            [
                record("cluster-odd", None),
                record("cluster-public"),
                record(None, "West Europe"),
                record("cluster-profile", aadProfile=True),
            ]
        )
        self.assertEqual([target.cluster.name for target in found.targets], ["cluster-public"])
        unread = "its record can't be read: "
        self.assertEqual(
            found.not_assessed,
            (
                NotAssessed(AZURE, SUB, "", "cluster-odd", f"{unread}location is missing"),
                NotAssessed(AZURE, SUB, "westeurope", NO_NAME, f"{unread}name is missing"),
                NotAssessed(AZURE, SUB, "westeurope", "cluster-profile", f"{unread}aadProfile is not an object"),
            ),
        )

    def test_a_subscription_is_empty_when_it_lists_no_record_at_all(self) -> None:
        """A subscription that lists only a record that can't be read has a cluster; one that lists none has not."""
        self.assertEqual([self.found(records).empty for records in ([], [record("cluster-odd", None)])], [1, 0])


class EksDirectTest(unittest.TestCase):
    """EksDirect."""

    def setUp(self) -> None:
        """Answer the region's instances with INSTANCES, beside one whose record can't be read."""
        self.cli = mock.create_autospec(AwsCli, instance=True)
        unreadable = Unreadable(Record({"InstanceId": "i-09"}, "Instances[0]"), "its record can't be read")
        self.cli.instances.return_value = Listed(INSTANCES, (unreadable,))

    def target(self, api: DirectKubeApi, public: Optional[bool] = True) -> EksDirect:
        """Make a cluster read through api, whose endpoint is public, private only, or not said."""
        readers = Readers(direct=lambda config: api, invoke=mock.Mock())
        return EksDirect(self.cli, ACCOUNT, eks_record(public_endpoint=public), readers)

    def read(self, *nodes: Node) -> ClusterRead:
        """Read a cluster of nodes."""
        api = mock.create_autospec(DirectKubeApi, instance=True)
        api.read.return_value = snapshot(nodes)
        return self.target(api).read(SampleWindow(0))

    def test_only_an_endpoint_said_to_be_private_is_named_so(self) -> None:
        """An API server that doesn't answer is named by its failure when the endpoint is public, or not said to be."""
        reasons = {True: UNREACHABLE, None: UNREACHABLE, False: PRIVATE_ENDPOINT}
        for public, reason in reasons.items():
            with self.subTest(public):
                api = mock.create_autospec(DirectKubeApi, instance=True)
                api.read.side_effect = ApiUnreachable(UNREACHABLE)
                with self.assertRaises(ApiUnreachable) as raised:
                    self.target(api, public).read(SampleWindow(0))
                self.assertEqual(str(raised.exception), reason)

    def test_the_instances_are_read_only_for_a_node_whose_labels_leave_out_its_pool_or_how_it_is_bought(self) -> None:
        """A managed node group's labels and Karpenter's say both, and a Fargate node has no instance."""
        marked = (
            node("od-0", managed("ng-od", "ON_DEMAND")),
            node("karp-0", karpenter("default", "spot")),
            node("fargate-ip-10-0-0-1", {"eks.amazonaws.com/compute-type": "fargate"}),
        )
        self.assertEqual(self.read(*marked).instances, {})
        self.cli.instances.assert_not_called()
        unmarked: Mapping[str, Dict[str, str]] = {
            "no pool": {},
            "a node group, not how it is bought": managed("ng-hand", None),
            "a NodePool, not how it is bought": karpenter("default", None),
        }
        for name, labels in unmarked.items():
            with self.subTest(name):
                read = self.read(*marked, node("odd-0", labels, provider(1)))
                self.assertEqual(read.instances, {each.id: each for each in INSTANCES})

    def test_a_cluster_whose_instances_cant_be_read_is_still_read(self) -> None:
        """It has the reason in place of its region's instances."""
        self.cli.instances.side_effect = AccessDenied("access denied")
        read = self.read(node("self-1", {}, provider(1)))
        self.assertEqual(read.instances, "could not read its EC2 instance: access denied")
        self.assertEqual([each.name for each in read.snapshot.nodes], ["self-1"])


class EksSourceTest(unittest.TestCase):
    """EksSource."""

    def test_a_cluster_is_read_while_it_is_active_or_being_updated(self) -> None:
        """Its API server answers in both; a cluster of any other status is named with it."""
        statuses = ("ACTIVE", "CREATING", "DELETING", "FAILED", "PENDING", "UPDATING")
        cli = mock.create_autospec(AwsCli, instance=True)
        cli.cluster_names.return_value = statuses
        cli.cluster.side_effect = lambda region, name: eks_record(region=region, name=name, status=name)
        facts = mock.create_autospec(AwsFacts, instance=True)
        facts.facts.side_effect = lambda each: each.status
        found = EksSource(cli, AWS_SCOPE, mock.Mock(), facts, VirtualClock(FACTS.started)).clusters(ignore)
        self.assertEqual([target.cluster.name for target in found.targets], ["ACTIVE", "UPDATING"])
        self.assertEqual(
            found.not_assessed,
            tuple(
                NotAssessed(AWS, ACCOUNT, EU, status, f"the cluster's status is {status}", runs=False)
                for status in ("CREATING", "DELETING", "FAILED", "PENDING")
            ),
        )
        self.assertEqual(tuple(each.cluster.name for each in found.known), statuses)
        self.assertEqual(tuple(each.facts() for each in found.known), statuses)

    def test_a_cluster_whose_record_cant_be_read_isnt_known(self) -> None:
        """It is named with the reason, and the other is read."""
        cli = mock.create_autospec(AwsCli, instance=True)
        cli.cluster_names.return_value = ["cluster-one", "cluster-two"]
        cli.cluster.side_effect = [AccessDenied("access denied"), eks_record(name="cluster-two")]
        facts = mock.create_autospec(AwsFacts, instance=True)
        found = EksSource(cli, AWS_SCOPE, mock.Mock(), facts, VirtualClock(FACTS.started)).clusters(ignore)
        reason = "could not read the cluster: access denied"
        self.assertEqual(found.not_assessed, (NotAssessed(AWS, ACCOUNT, EU, "cluster-one", reason),))
        self.assertEqual([each.cluster.name for each in found.known], ["cluster-two"])
