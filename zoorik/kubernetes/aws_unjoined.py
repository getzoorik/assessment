"""EKS clusters' machines that never joined: instances started for one cluster, and tagged so, with no node."""

from dataclasses import replace
from typing import FrozenSet, List, Mapping, Sequence, Set, Union

from zoorik.cloud.aws import POOL_TAGS, AwsCli, EksCluster, PoolInstance
from zoorik.errors import AssessmentError
from zoorik.kubectl.objects import Node
from zoorik.kubernetes.collect import GROUP_TAG, LIFECYCLES, priced_or_why
from zoorik.kubernetes.unjoined import PoolMachine, had_time, without_node
from zoorik.system.clock import Clock

# An instance is a cluster's own by a tag that ends in the cluster's name, or by one of EKS's that holds the name.
CLUSTER_TAG = "kubernetes.io/cluster/"
OWNED = "owned"
NAME_TAGS = ("eks:cluster-name", "eks:eks-cluster-name", "aws:eks:cluster-name")


def clusters(tags: Mapping[str, str]) -> Set[str]:
    """Name the clusters an instance's tags say it is the own of."""
    owned = {key[len(CLUSTER_TAG) :] for key, value in tags.items() if key.startswith(CLUSTER_TAG) and value == OWNED}
    return owned | {tags[key] for key in NAME_TAGS if key in tags}


def pool_machine(instance: PoolInstance) -> PoolMachine:
    """Give an instance as a machine of the pool, node group or Auto Scaling group that started it."""
    pool = next(instance.tags[key] for key in POOL_TAGS if key in instance.tags)
    capacity = LIFECYCLES.get(instance.lifecycle)
    note = priced_or_why(instance.lifecycle, capacity)
    return PoolMachine(f"/{instance.id}", pool, instance.instance_type, capacity, note)


class EksMachines:
    """The machines of one EKS cluster's node groups, node pools and Auto Scaling groups."""

    def __init__(self, cli: AwsCli, clock: Clock, record: EksCluster) -> None:
        """Read record's machines through cli; clock tells how long each has run."""
        self._cli = cli
        self._clock = clock
        self._record = record

    def unjoined(self, nodes: Sequence[Node]) -> Union[List[PoolMachine], str]:
        """Read those of this cluster alone that have none of nodes an hour or more after they started.

        An Auto Scaling group's count only while in service: one in its warm pool has no node yet.
        """
        region, now = self._record.region, self._clock.now()
        try:
            instances = self._cli.pool_instances(region)
        except AssessmentError as error:
            return f"EC2 instances not readable for {region}: {error}"
        own = [each for each in instances if clusters(each.tags) == {self._record.name}]
        found = without_node([pool_machine(each) for each in own if had_time(each.launched, now)], nodes)
        grouped = {f"/{each.id}" for each in own if GROUP_TAG in each.tags}
        apart = [machine for machine in found if machine.id not in grouped]
        members = [machine for machine in found if machine.id in grouped]
        if not members:
            return apart
        in_service = self._in_service()
        if isinstance(in_service, str):
            return [*apart, *(replace(machine, capacity=None, note=in_service) for machine in members)]
        return [*apart, *(machine for machine in members if machine.id in in_service)]

    def _in_service(self) -> Union[FrozenSet[str], str]:
        """Name the machines that the region's Auto Scaling groups have in service, or say why they can't be read."""
        region = self._record.region
        try:
            return frozenset(f"/{instance}" for instance in self._cli.in_service(region))
        except AssessmentError as error:
            return f"Auto Scaling groups not readable for {region}: {error}"
