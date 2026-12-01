"""Machines that never joined their cluster, and clusters with no apps."""

import unittest
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Union
from unittest import mock

from tests.unit.fleet import api_pod
from tests.unit.test_collect import node, snapshot
from zoorik.cloud.keys import AWS, AZURE
from zoorik.environment import Labels
from zoorik.errors import PriceListUnreachable, PriceNotFound
from zoorik.kubectl.api import Scaling, Schedules, Snapshot, Storage
from zoorik.kubectl.objects import Autoscaler, CronJob, Owned, OwnerRef, PersistentVolumeClaim
from zoorik.kubernetes.facts import Facts, Fee, Off
from zoorik.kubernetes.model import ClusterId
from zoorik.kubernetes.unjoined import (
    PoolMachine,
    PoolMachines,
    Unused,
    cluster_with_no_apps,
    had_time,
    machines_with_no_node,
    no_apps,
    unused,
    without_node,
)
from zoorik.pricing.machines import Capacity, MachinePrices, System
from zoorik.savings import Item, Kind, Place, Saving

AKS = ClusterId(AZURE, "sub-one", "westeurope", "cluster-one")
EKS = ClusterId(AWS, "111122223333", "eu-west-1", "cluster-two")
AKS_PLACE = Place(AZURE, "sub-one", "westeurope", "cluster-one")
EKS_PLACE = Place(AWS, "111122223333", "eu-west-1")
D4S = "Standard_D4s_v5"
EXTENDED = Fee("1.33 is in extended support", 0.5)


def facts(hourly: Union[float, str] = 0.0, support: Union[Fee, str, None] = None, settled: bool = True) -> Facts:
    """Make a cluster's facts: what it pays an hour for itself, its version's support, and whether no change runs."""
    return Facts(Labels((), False), None, support, hourly, settled, None, Off.APPS)


def lost(number: int, pool: str = "batch", capacity: Optional[Capacity] = Capacity.REGULAR) -> PoolMachine:
    """Make a machine with no node, of a pool."""
    return PoolMachine(f"/vm-{number}", pool, D4S, capacity, "" if capacity else "the groups can't be read")


class MachinesTest(unittest.TestCase):
    """A cluster's machines with no node."""

    def setUp(self) -> None:
        """Price a D4s v5 at 0.192 an hour, and at 0.04 on spot, for a cluster with one node."""
        self.machines = mock.create_autospec(PoolMachines, instance=True)
        self.prices = mock.create_autospec(MachinePrices, instance=True)
        self.prices.hourly.side_effect = lambda *key: 0.04 if Capacity.SPOT in key else 0.192
        self.nodes = [node("node-1", {}, "azure:///sub-one/vm-9")]

    def count(self, found: Union[List[PoolMachine], str], settled: bool = True) -> Unused:
        """Count the AKS cluster's machines that were found to have no node."""
        self.machines.unjoined.return_value = found
        return machines_with_no_node(AKS, self.nodes, facts(settled=settled), self.machines, self.prices)

    def test_a_machine_with_no_node_costs_its_list_price(self) -> None:
        """A D4s v5: 0.192 x 730 = 140.16."""
        result = self.count([lost(1)])
        self.assertEqual(result, Unused((Item(Kind.POOL, "batch", AKS_PLACE, "1 machine with no node", 140.16),), ()))
        self.assertEqual(self.machines.unjoined.mock_calls, [mock.call(self.nodes)])
        self.assertEqual(self.prices.hourly.mock_calls, [mock.call("westeurope", D4S, Capacity.REGULAR, System.LINUX)])

    def test_the_machines_of_a_pool_are_counted_together(self) -> None:
        """Two of batch: 2 x 140.16 = 280.32. One of jobs, on spot: 0.04 x 730 = 29.20."""
        items = self.count([lost(1), lost(2, "jobs", Capacity.SPOT), lost(3)]).items
        self.assertEqual(
            [(item.name, item.change, round(item.dollars, 2)) for item in items],
            [("batch", "2 machines with no node", 280.32), ("jobs", "1 machine with no node", 29.2)],
        )

    def test_a_machine_that_cant_be_priced_is_named(self) -> None:
        """The others of its pool count: no price for a type, a list that can't be read, or one that can't be told."""
        self.prices.hourly.side_effect = [
            PriceNotFound("no list price for Standard_D4s_v5 in westeurope"),
            PriceListUnreachable("no answer in time"),
            0.192,
        ]
        result = self.count([lost(1), lost(2), lost(3), lost(4, "batch", None)])
        self.assertEqual(
            [(item.change, item.dollars) for item in result.items], [("1 machine with no node", 0.192 * 730)]
        )
        self.assertEqual(
            result.unread,
            (
                "machines with no node: no list price for Standard_D4s_v5 in westeurope",
                "machines with no node: machine prices not readable for westeurope: no answer in time",
                "machines with no node: the groups can't be read",
            ),
        )

    def test_no_machine_is_counted_while_a_change_runs(self) -> None:
        """A machine may be joining, or its node may be gone for a moment; nothing is read."""
        result = self.count([lost(1)], settled=False)
        self.assertEqual(result, Unused((), ("machines with no node: a change is running on the cluster",)))
        self.machines.unjoined.assert_not_called()

    def test_no_machine_is_counted_beside_a_node_that_doesnt_say_which_machine_it_is(self) -> None:
        """Its machine would count as one with no node; nothing is read."""
        for provider_id in (None, ""):
            self.nodes = [node("node-1", {}, "azure:///sub-one/vm-9"), node("node-2", {}, provider_id)]
            reason = "machines with no node: a node doesn't say which machine it is"
            self.assertEqual(self.count([lost(1)]), Unused((), (reason,)))
        self.machines.unjoined.assert_not_called()

    def test_a_node_that_is_on_no_machine_of_the_clusters_doesnt_stop_the_count(self) -> None:
        """A virtual node and a Fargate node run no machine of the cluster's, so they needn't say which."""
        for label, value in (("type", "virtual-kubelet"), ("eks.amazonaws.com/compute-type", "fargate")):
            self.nodes = [node("node-1", {}, "azure:///sub-one/vm-9"), node("node-2", {label: value})]
            self.assertEqual([item.name for item in self.count([lost(1)]).items], ["batch"])

    def test_machines_that_cant_be_read_are_named(self) -> None:
        """The cloud's own words say why."""
        result = self.count("VMs not readable: access denied")
        self.assertEqual(result, Unused((), ("machines with no node: VMs not readable: access denied",)))


class MatchingTest(unittest.TestCase):
    """Which machine is which node's, and which has had the time to have one."""

    def test_a_machine_has_the_node_whose_provider_id_ends_with_its_id(self) -> None:
        """Case doesn't matter, and neither 0 nor 1 is 10."""
        nodes = [node("node-1", {}, "azure:///Sub-One/VMSS/virtualMachines/10"), node("node-2", {})]
        ids = [f"/sub-one/vmss/virtualmachines/{number}" for number in (0, 1, 10)]
        machines = [PoolMachine(each, "batch", D4S, Capacity.REGULAR, "") for each in ids]
        self.assertEqual(without_node(machines, nodes), machines[:2])

    def test_a_machine_has_an_hour_to_join(self) -> None:
        """At 09:00 one started at 08:00 has had it, one started a second later hasn't, however its time is written."""
        now = datetime(2026, 1, 5, 9, tzinfo=timezone.utc)
        for started, expected in (
            ("2026-01-05T08:00:00Z", True),
            ("2026-01-05T08:00:00.4026012Z", True),
            ("2026-01-05T08:00:00+00:00", True),
            ("2026-01-05T08:00:01Z", False),
            ("2026-01-05T08:00:01.000Z", False),
            ("2025-12-31T23:59:59+00:00", True),
            ("", False),
        ):
            with self.subTest(started):
                self.assertIs(had_time(started, now), expected)


class NoAppsTest(unittest.TestCase):
    """Whether a cluster has no apps."""

    def test_the_platforms_pods_and_those_of_machines_are_no_apps(self) -> None:
        """CoreDNS, a DaemonSet of the customer's and a static pod run on a cluster with nothing to run."""
        pods = [
            api_pod("coredns", namespace="kube-system"),
            api_pod("agent", controller=("DaemonSet", "agent")),
            api_pod("proxy", controller=("Node", "node-1")),
        ]
        self.assertIs(no_apps(snapshot([node("node-1", {})], pods)), True)

    def test_any_other_pod_is_an_app(self) -> None:
        """A Deployment's pod, one waiting for a machine included, and one of no controller."""
        for pod in (api_pod("web"), api_pod("lone", controller=None)):
            self.assertIs(no_apps(snapshot([], [pod])), False)

    def test_what_an_app_leaves_while_it_runs_no_pod_is_an_app(self) -> None:
        """A Deployment at 0 copies keeps its ReplicaSet; a claim, an autoscaler and a CronJob that keeps no Job too."""
        for namespace, expected in (("shop", False), ("kube-system", True)):
            autoscaler = Autoscaler(namespace, "Deployment", "web", 2, "", False, False, (), (), True)
            left: List[Any] = [
                {"owners": (Owned("ReplicaSet", namespace, "web-1", OwnerRef("Deployment", "web")),)},
                {"owners": (Owned("Job", namespace, "nightly-1", OwnerRef("CronJob", "nightly")),)},
                {"storage": Storage((PersistentVolumeClaim(namespace, "data", None),), (), (), None)},
                {"scaling": Scaling((autoscaler,), None)},
                {"schedules": Schedules((CronJob(namespace, "nightly", "0 2 * * *", True),), None, ())},
            ]
            for kinds in left:
                with self.subTest(namespace, **kinds):
                    self.assertIs(no_apps(snapshot([], **kinds)), expected)

    def test_the_platforms_namespaces_are_told_by_their_whole_name(self) -> None:
        """payment-system is a customer's; each add-on of the clouds has a namespace of its own."""
        for namespace, expected in (
            ("kube-system", True),
            ("kube-public", True),
            ("kube-node-lease", True),
            ("gatekeeper-system", True),
            ("calico-system", True),
            ("calico-apiserver", True),
            ("tigera-operator", True),
            ("app-routing-system", True),
            ("aks-command", True),
            ("aks-istio-system", True),
            ("aks-istio-ingress", True),
            ("aks-istio-egress", True),
            ("amazon-guardduty", True),
            ("amazon-cloudwatch", True),
            ("payment-system", False),
            ("istio-system", False),
            ("default", False),
        ):
            with self.subTest(namespace):
                self.assertIs(no_apps(snapshot([], [api_pod("one", namespace=namespace)])), expected)

    def test_a_cluster_whose_claims_autoscalers_or_cronjobs_arent_read_isnt_known(self) -> None:
        """They may be an app's; a cluster with a pod of an app has one whatever isn't read."""
        unread = Storage((), (), (), "cannot list persistentvolumeclaims")
        scaling = Scaling((), "cannot list horizontalpodautoscalers")
        self.assertEqual(no_apps(snapshot([], storage=unread)), "cannot list persistentvolumeclaims")
        schedules = Schedules((), "cannot list cronjobs.batch", ())
        self.assertEqual(no_apps(snapshot([], scaling=scaling)), "cannot list horizontalpodautoscalers")
        self.assertEqual(no_apps(snapshot([], schedules=schedules)), "cannot list cronjobs.batch")
        kinds: Dict[str, Any] = {"storage": unread, "scaling": scaling, "schedules": schedules}
        self.assertIs(no_apps(snapshot([], [api_pod("web")], **kinds)), False)


class ClusterTest(unittest.TestCase):
    """What a cluster with no apps costs."""

    def count(self, read: Facts, month: float = 146.0, source: Optional[Snapshot] = None) -> Unused:
        """Count the EKS cluster, whose machines would cost 146 a month: 0.20 x 730."""
        return cluster_with_no_apps(EKS, snapshot([]) if source is None else source, read, month)

    def test_it_costs_its_machines_and_what_it_pays_for_itself(self) -> None:
        """One machine on 1.33 in extended support: 146 + (0.10 + 0.50) x 730 = 146 + 438 = 584."""
        (item,) = self.count(facts(0.6, EXTENDED)).items
        self.assertEqual((item.kind, item.name, item.place), (Kind.CLUSTER, "cluster-two", EKS_PLACE))
        self.assertEqual((item.change, round(item.dollars, 2)), ("no apps", 584.0))

    def test_a_free_cluster_costs_its_machines(self) -> None:
        """146 + 0 = 146."""
        self.assertEqual([item.dollars for item in self.count(facts()).items], [146.0])

    def test_a_cluster_with_no_machine_costs_what_it_pays_for_itself(self) -> None:
        """0 + 0.10 x 730 = 73."""
        self.assertEqual([item.dollars for item in self.count(facts(0.1), 0.0).items], [73.0])

    def test_a_fee_that_isnt_known_is_named_and_the_rest_counts(self) -> None:
        """Without its price list, only the machines; without its version's support, all but that: 146 + 73 = 219."""
        price = "cluster fees not readable for eu-west-1: access denied"
        self.assertEqual(
            self.count(facts(price)), Unused(self.count(facts()).items, (f"clusters with no apps: {price}",))
        )
        versions = "Kubernetes versions not readable for eu-west-1: access denied"
        result = self.count(facts(0.1, versions))
        self.assertEqual([item.dollars for item in result.items], [219.0])
        self.assertEqual(result.unread, (f"clusters with no apps: {versions}",))

    def test_a_cluster_with_apps_costs_nothing_here(self) -> None:
        """Nothing of it is named either, even a fee that isn't known."""
        source = snapshot([], [api_pod("web")])
        self.assertEqual(self.count(facts("no list price"), source=source), Unused((), ()))

    def test_a_cluster_that_may_have_apps_is_named(self) -> None:
        """Its claims couldn't be listed."""
        source = snapshot([], storage=Storage((), (), (), "cannot list persistentvolumeclaims"))
        reason = "clusters with no apps: cannot list persistentvolumeclaims"
        self.assertEqual(self.count(facts(0.1), source=source), Unused((), (reason,)))


class RowTest(unittest.TestCase):
    """Row 31."""

    def test_the_row_adds_up_every_clusters_and_names_each_reason_once(self) -> None:
        """140.16 + 584 = 724.16, the largest first."""
        pool = Item(Kind.POOL, "batch", AKS_PLACE, "1 machine with no node", 140.16)
        cluster = Item(Kind.CLUSTER, "cluster-two", EKS_PLACE, "no apps", 584.0)
        changing = "machines with no node: a change is running on the cluster"
        missing = "clusters with no apps: cannot list persistentvolumeclaims"
        saving = unused(
            [
                Unused((pool,), ()),
                Unused((), (changing,)),
                Unused((cluster,), (missing,)),
                Unused((), (changing,)),
            ]
        )
        self.assertEqual(
            saving,
            Saving(
                "Machines that never joined, clusters with no apps",
                "nobody plans to use these clusters",
                "Delete them.",
                (cluster, pool),
                (changing, missing),
            ),
        )
        self.assertEqual(saving.month, 724)
