"""EKS clusters' machines that never joined."""

import unittest
from dataclasses import replace
from datetime import datetime, timezone
from typing import Dict, List, Sequence, Union
from unittest import mock

from tests.unit.ec2 import NO_FACTS
from tests.unit.records import eks_record
from tests.unit.test_collect import node
from zoorik.cloud.aws import AwsCli, Ec2Instance
from zoorik.errors import AccessDenied
from zoorik.kubectl.objects import Node
from zoorik.kubernetes.aws_unjoined import EksMachines
from zoorik.kubernetes.unjoined import PoolMachine, PoolMachines
from zoorik.pricing.machines import Capacity

OWNED = {"kubernetes.io/cluster/cluster-one": "owned"}
GROUP = {"aws:autoscaling:groupName": "asg-one"}


def instance(name: str, tags: Dict[str, str], launched: str = "2026-01-05T08:00:00+00:00") -> Ec2Instance:
    """Make an instance that started an hour before the run, at 09:00."""
    facts = replace(NO_FACTS, launched=launched)
    return Ec2Instance(name, "m5.xlarge", "running", None, tags, None, "/dev/xvda", (), 1, facts)


# One for a NodePool of cluster-one, and one of a managed node group's Auto Scaling group.
PROVISIONED = instance("i-01", {**OWNED, "karpenter.sh/nodepool": "default"})
GROUPED = instance("i-02", {**OWNED, **GROUP, "eks:nodegroup-name": "apps", "eks:cluster-name": "cluster-one"})
DEFAULT = PoolMachine("/i-01", "default", "m5.xlarge", Capacity.REGULAR, "")
APPS = PoolMachine("/i-02", "apps", "m5.xlarge", Capacity.REGULAR, "")


class MachinesTest(unittest.TestCase):
    """Which instances of a cluster never joined it."""

    def setUp(self) -> None:
        """Run at 09:00 on 5 January 2026, with the Auto Scaling group's instance in service."""
        self.cli = mock.create_autospec(AwsCli, instance=True)
        self.cli.in_service.return_value = frozenset({"i-02"})
        self.clock = mock.Mock()
        self.clock.now.return_value = datetime(2026, 1, 5, 9, tzinfo=timezone.utc)

    def read(self, instances: Sequence[Ec2Instance], nodes: Sequence[Node] = ()) -> Union[List[PoolMachine], str]:
        """Read cluster-one's machines with no node among instances."""
        self.cli.pool_instances.return_value = list(instances)
        machines: PoolMachines = EksMachines(self.cli, self.clock, eks_record())
        return machines.unjoined(nodes)

    def tagged(self, tags: Dict[str, str]) -> Union[List[PoolMachine], str]:
        """Read the machines with no node when the one there is has tags."""
        return self.read([replace(PROVISIONED, tags=tags)])

    def test_a_running_instance_with_no_node_never_joined(self) -> None:
        """One of Karpenter's and one of a node group's, each of its pool."""
        self.assertEqual(self.read([PROVISIONED, GROUPED]), [DEFAULT, APPS])
        self.assertEqual(self.cli.pool_instances.mock_calls, [mock.call("eu-west-1")])
        self.assertEqual(self.cli.in_service.mock_calls, [mock.call("eu-west-1")])

    def test_an_instance_with_a_node_joined(self) -> None:
        """The node's provider id ends with its id; with none left of a group, no group is asked for."""
        nodes = [node("node-1", {}, "aws:///eu-west-1a/i-02"), node("node-2", {}, "aws:///eu-west-1a/xi-01")]
        self.assertEqual(self.read([PROVISIONED, GROUPED], nodes), [DEFAULT])
        self.assertEqual(self.cli.in_service.mock_calls, [])

    def test_an_instance_is_of_the_cluster_its_tags_name(self) -> None:
        """EKS and Karpenter write the cluster's name in one of these; one that shares a network owns nothing."""
        pool = {"karpenter.sh/nodepool": "default"}
        for tags, found in (
            ({"eks:cluster-name": "cluster-one"}, [DEFAULT]),
            ({"eks:eks-cluster-name": "cluster-one"}, [DEFAULT]),
            ({"aws:eks:cluster-name": "cluster-one"}, [DEFAULT]),
            ({"kubernetes.io/cluster/cluster-one": "shared"}, []),
            ({"kubernetes.io/cluster/cluster-one-b": "owned"}, []),
            ({"eks:cluster-name": "cluster-two"}, []),
            ({**OWNED, "eks:eks-cluster-name": "cluster-two"}, []),
            ({**OWNED, "kubernetes.io/cluster/cluster-two": "owned"}, []),
            ({}, []),
        ):
            with self.subTest(**tags):
                self.assertEqual(self.tagged({**pool, **tags}), found)

    def test_an_instance_of_an_auto_scaling_group_alone_is_in_its_pool(self) -> None:
        """A self-managed group has no other name."""
        self.assertEqual(
            self.read([replace(GROUPED, tags={**OWNED, **GROUP})]),
            [PoolMachine("/i-02", "asg-one", "m5.xlarge", Capacity.REGULAR, "")],
        )

    def test_an_instance_of_eks_auto_mode_is_in_its_node_pool(self) -> None:
        """These are the tags EKS Auto Mode gives an instance; it has no Karpenter tag."""
        tags = {
            "eks:eks-cluster-name": "cluster-one",
            "eks:kubernetes-node-class-name": "default",
            "eks:kubernetes-node-pool-name": "general-purpose",
        }
        self.assertEqual(
            self.tagged(tags), [PoolMachine("/i-01", "general-purpose", "m5.xlarge", Capacity.REGULAR, "")]
        )

    def test_an_instance_is_counted_as_it_is_bought(self) -> None:
        """On spot at the spot price; a Capacity Block has no price per hour."""
        spot, block = (replace(PROVISIONED, lifecycle=each) for each in ("spot", "capacity-block"))
        self.assertEqual(self.read([spot]), [replace(DEFAULT, capacity=Capacity.SPOT)])
        note = "capacity-block capacity is not priced"
        self.assertEqual(self.read([block]), [replace(DEFAULT, capacity=None, note=note)])

    def test_an_instance_that_is_charged_for_all_the_same_isnt_there(self) -> None:
        """One on reserved capacity or a dedicated host; on dedicated hardware alone it is charged for while it runs."""
        for tenancy, reservation, there in (
            ("default", "cr-01", False),
            ("host", "", False),
            ("dedicated", "cr-01", False),
            ("dedicated", "", True),
        ):
            with self.subTest(tenancy, reservation=reservation):
                facts = replace(PROVISIONED.facts, tenancy=tenancy, reservation=reservation)
                found = self.read([replace(PROVISIONED, facts=facts), GROUPED])
                self.assertEqual(found, [DEFAULT, APPS] if there else [APPS])

    def test_an_instance_started_less_than_an_hour_ago_may_be_joining(self) -> None:
        """At 09:00, one started at 08:01 has had 59 minutes."""
        late = instance("i-01", {**OWNED, "karpenter.sh/nodepool": "default"}, launched="2026-01-05T08:01:00+00:00")
        self.assertEqual(self.read([late]), [])

    def test_an_instance_that_isnt_in_service_has_no_node_yet_or_no_more(self) -> None:
        """One in its group's warm pool; Karpenter's are in no group."""
        self.cli.in_service.return_value = frozenset({"i-99"})
        self.assertEqual(self.read([PROVISIONED, GROUPED]), [DEFAULT])

    def test_instances_whose_groups_cant_be_read_are_named(self) -> None:
        """Those of no group count."""
        self.cli.in_service.side_effect = AccessDenied("access denied")
        note = "Auto Scaling groups not readable for eu-west-1: access denied"
        self.assertEqual(self.read([GROUPED, PROVISIONED]), [DEFAULT, replace(APPS, capacity=None, note=note)])

    def test_instances_that_cant_be_read_give_the_reason(self) -> None:
        """AWS's answer is in it."""
        self.cli.pool_instances.side_effect = AccessDenied("access denied")
        found = EksMachines(self.cli, self.clock, eks_record()).unjoined(())
        self.assertEqual(found, "EC2 instances not readable for eu-west-1: access denied")
