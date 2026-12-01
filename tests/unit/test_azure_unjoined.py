"""AKS clusters' machines that never joined."""

import unittest
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, List, Sequence, Union
from unittest import mock

from tests.unit.records import aks_record
from tests.unit.test_collect import node
from zoorik.cloud.azure import AksCluster, AzureCli, PoolVm
from zoorik.errors import AccessDenied
from zoorik.kubectl.objects import Node
from zoorik.kubernetes.azure_unjoined import AksMachines
from zoorik.kubernetes.unjoined import PoolMachine, PoolMachines
from zoorik.pricing.machines import Capacity

RECORD = aks_record()
D4S = "Standard_D4s_v5"
VMSS = "/subscriptions/sub-one/resourceGroups/nodes-one/providers/Microsoft.Compute/virtualMachineScaleSets/aks-batch"
ID = f"{VMSS}/virtualMachines/0"
# A machine created an hour before the run, at 09:00.
VM = PoolVm(ID, D4S, "PowerState/running", "Succeeded", "2026-01-05T08:00:00.4026012Z", "", "batch")


class MachinesTest(unittest.TestCase):
    """Which VMs of a cluster's pools never joined it."""

    def setUp(self) -> None:
        """Run at 09:00 on 5 January 2026."""
        self.cli = mock.create_autospec(AzureCli, instance=True)
        self.clock = mock.Mock()
        self.clock.now.return_value = datetime(2026, 1, 5, 9, tzinfo=timezone.utc)

    def read(
        self, vms: Sequence[PoolVm], nodes: Sequence[Node] = (), record: AksCluster = RECORD
    ) -> Union[List[PoolMachine], str]:
        """Read the machines with no node among vms."""
        self.cli.pool_vms.return_value = list(vms)
        machines: PoolMachines = AksMachines(self.cli, self.clock, record)
        return machines.unjoined(nodes)

    def changed(self, **changes: Any) -> Union[List[PoolMachine], str]:
        """Read the machines with no node when the one there is has changes."""
        return self.read([replace(VM, **changes)])

    def test_a_running_machine_with_no_node_never_joined(self) -> None:
        """It is of its pool, and its id is the end of its node's provider id, in lowercase."""
        self.assertEqual(self.read([VM]), [PoolMachine(ID.lower(), "batch", D4S, Capacity.REGULAR, "")])
        self.assertEqual(self.cli.pool_vms.mock_calls, [mock.call("sub-one", "nodes-one")])

    def test_a_machine_with_a_node_joined(self) -> None:
        """Azure writes the node's provider id in lowercase, or in the id's own case."""
        for text in (ID, ID.lower()):
            self.assertEqual(self.read([VM], [node("node-1", {}, f"azure://{text}")]), [])
        other = node("node-1", {}, f"azure://{VMSS}/virtualMachines/10")
        self.assertEqual(self.read([VM], [other]), self.read([VM]))

    def test_a_machine_on_spot_costs_the_spot_price(self) -> None:
        """Azure leaves the priority of a regular machine out, or calls it Regular."""
        for priority, capacity in (("Spot", Capacity.SPOT), ("Regular", Capacity.REGULAR), ("", Capacity.REGULAR)):
            self.assertEqual(
                self.changed(priority=priority), [PoolMachine(ID.lower(), "batch", D4S, capacity, "")], priority
            )

    def test_a_machine_of_a_pool_on_spot_costs_the_spot_price(self) -> None:
        """A scale set's instance gives no priority of its own, so its pool says it."""
        record = aks_record(spot_pools=frozenset({"batch"}))
        found = self.read([VM, replace(VM, id="/vm-1", pool="apps")], (), record)
        spot, regular = PoolMachine(ID.lower(), "batch", D4S, Capacity.SPOT, ""), Capacity.REGULAR
        self.assertEqual(found, [spot, PoolMachine("/vm-1", "apps", D4S, regular, "")])

    def test_a_machine_created_less_than_an_hour_ago_may_be_joining(self) -> None:
        """At 09:00, one created at 08:01 has had 59 minutes."""
        self.assertEqual(self.changed(created="2026-01-05T08:01:00Z"), [])

    def test_a_machine_that_doesnt_run_costs_nothing(self) -> None:
        """A deallocated one has no node and no cost."""
        for power in ("PowerState/deallocated", "PowerState/deallocating", "PowerState/starting", ""):
            self.assertEqual(self.changed(power=power), [], power)

    def test_a_machine_in_the_middle_of_a_change_may_have_had_a_node(self) -> None:
        """One being deleted, or set up again, has none for a moment; one whose setup failed has none for good."""
        for state, count in (("Deleting", 0), ("Updating", 0), ("Creating", 0), ("Failed", 1), ("Canceled", 1)):
            self.assertEqual(len(self.changed(state=state)), count, state)

    def test_a_machine_of_a_pool_that_keeps_stopped_machines_may_be_starting(self) -> None:
        """Started again, it keeps the time it was created; the machines of the other pools count."""
        record = aks_record(stopping_pools=frozenset({"batch"}))
        found = self.read([VM, replace(VM, id="/vm-1", pool="apps")], (), record)
        reason = "a pool that stops its machines may be starting them"
        self.assertEqual(
            found,
            [
                PoolMachine(ID.lower(), "batch", D4S, None, reason),
                PoolMachine("/vm-1", "apps", D4S, Capacity.REGULAR, ""),
            ],
        )

    def test_a_machine_that_is_charged_for_all_the_same_isnt_there(self) -> None:
        """Its pool is on reserved capacity, or on dedicated hosts; those of the other pools count."""
        batch = frozenset({"batch"})
        for record in (aks_record(reserved_pools=batch), aks_record(host_pools=batch)):
            found = self.read([VM, replace(VM, id="/vm-1", pool="apps")], (), record)
            self.assertEqual(found, [PoolMachine("/vm-1", "apps", D4S, Capacity.REGULAR, "")])

    def test_machines_that_cant_be_read_give_the_reason(self) -> None:
        """Azure's answer is in it."""
        self.cli.pool_vms.side_effect = AccessDenied("access denied")
        found = AksMachines(self.cli, self.clock, RECORD).unjoined(())
        self.assertEqual(found, "VMs not readable: access denied")

    def test_a_cluster_whose_machines_resource_group_isnt_given_gives_the_reason(self) -> None:
        """A query for a group with no name finds nothing, which would look like every machine having joined."""
        self.assertEqual(
            self.read([VM], (), aks_record(node_group="")),
            "VMs not readable: the cluster's record gives no node resource group",
        )
        self.assertEqual(self.cli.pool_vms.mock_calls, [])
