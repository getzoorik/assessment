"""AKS clusters' machines that never joined: VMs of a cluster's pools, in its node resource group, with no node."""

from typing import List, Sequence, Union

from zoorik.cloud.azure import ENDED, RUNNING, SPOT, AksCluster, AzureCli, PoolVm
from zoorik.errors import AssessmentError
from zoorik.kubectl.objects import Node
from zoorik.kubernetes.unjoined import PoolMachine, had_time, without_node
from zoorik.pricing.machines import Capacity
from zoorik.system.clock import Clock

# A stopped machine that starts again keeps the time it was created, so it can't be told from one that never joined.
MAY_BE_STARTING = "a pool that stops its machines may be starting them"
NO_NODE_GROUP = "VMs not readable: the cluster's record gives no node resource group"


def pool_machine(vm: PoolVm, record: AksCluster) -> PoolMachine:
    """Give a VM of a cluster's pools; one of a pool that keeps stopped machines can't be counted."""
    if vm.pool in record.stopping_pools:
        return PoolMachine(vm.id.lower(), vm.pool, vm.size, None, MAY_BE_STARTING)
    spot = vm.priority == SPOT or vm.pool in record.spot_pools
    capacity = Capacity.SPOT if spot else Capacity.REGULAR
    return PoolMachine(vm.id.lower(), vm.pool, vm.size, capacity, "")


class AksMachines:
    """The machines of one AKS cluster's pools."""

    def __init__(self, cli: AzureCli, clock: Clock, record: AksCluster) -> None:
        """Read record's machines through cli; clock tells how long each has run."""
        self._cli = cli
        self._clock = clock
        self._record = record

    def unjoined(self, nodes: Sequence[Node]) -> Union[List[PoolMachine], str]:
        """Read those that run, whose last change has ended, and that have none of nodes after an hour or more.

        One of a pool on reserved capacity or dedicated hosts is charged for without running, so it isn't there.
        """
        record, now = self._record, self._clock.now()
        if not record.node_group:
            return NO_NODE_GROUP
        try:
            vms = self._cli.pool_vms(record.subscription, record.node_group)
        except AssessmentError as error:
            return f"VMs not readable: {error}"
        up = [vm for vm in vms if vm.power == RUNNING and vm.state in ENDED and had_time(vm.created, now)]
        held = record.reserved_pools | record.host_pools
        return without_node([pool_machine(vm, record) for vm in up if vm.pool not in held], nodes)
