"""The VMs and instances with data disks: Azure's through Resource Graph, AWS's region by region."""

from typing import List, Sequence, Tuple

from tests.replay.disks import (
    D8S,
    SKUS_ARGS,
    SSM_ONLINE_ARGS,
    attached,
    azure_inventory,
    disk_row,
    graph_args,
    region_reads,
    root_volume,
    skus,
    ssm_online,
    types_call,
    vm_row,
    volume,
)
from tests.replay.recording import Call
from tests.replay.scenarios import (
    ACCOUNT,
    AWS_SCOPE,
    AZURE_SCOPE,
    EU,
    SUB,
    Json,
    aws_failure,
    az_call,
    az_failure,
    cluster_list,
    instance,
    instances_args,
)
from tests.unit.clis import CloudTestCase, WatchingRunner
from zoorik.cloud import azure as azure_cloud
from zoorik.cloud.aws import AwsCli
from zoorik.cloud.azure import NO_GRAPH, NO_SIZE, AzureCli
from zoorik.cloud.keys import AWS, AZURE
from zoorik.cloud.started import StartedCommands
from zoorik.disks.assessment import screen
from zoorik.disks.aws_inventory import NO_SSM, NO_VOLUME, AwsInventory
from zoorik.disks.azure_inventory import NO_NAME, NO_RECORD, UNMANAGED, AzureInventory
from zoorik.disks.model import Inventory, NotAssessed, ScopeRead, Unread

LEFT_TO_UNKNOWN = "run by another Azure service (unknown): it is left to that service"
AKS = "Microsoft.ContainerService/managedClusters"
REFUSED_AZURE = "ERROR: (AuthorizationFailed) The client does not have authorization to perform this action.\n"
REFUSED_AWS = "An error occurred (UnauthorizedOperation) when calling the operation: not authorized.\n"


def ignore(done: int, total: int) -> None:
    """Take a read's progress, which these tests don't check."""


class AzureInventoryTest(CloudTestCase):
    """AzureInventory."""

    def read(self, calls: Sequence[Call]) -> Tuple[Inventory, WatchingRunner]:
        """Read the subscription's VMs from calls."""
        host, runner = self.host(calls)
        return AzureInventory(AzureCli(host, StartedCommands()), AZURE_SCOPE).read(ignore), runner

    def test_a_subscription_resource_graph_cannot_read_is_named_and_read_no_further(self) -> None:
        """A subscription missing from Resource Graph's answer has no Reader access there."""
        refused = az_call(graph_args(azure_cloud.SUBSCRIPTIONS_QUERY), {"data": []})
        inventory, runner = self.read([refused])
        self.assertEqual(inventory.unread, (Unread(AZURE, "subscription-one", NO_GRAPH),))
        self.assertEqual((inventory.vms, inventory.read, len(runner.runs)), ((), (), 1))

    def test_a_failed_query_names_the_subscriptions_it_covers(self) -> None:
        """The disk query fails, so the subscription is named with the reason."""
        calls = [*azure_inventory([], [])[:1], az_failure(graph_args(azure_cloud.DISK_QUERY), REFUSED_AZURE)]
        inventory, _ = self.read(calls)
        self.assertEqual(inventory.unread, (Unread(AZURE, "subscription-one", "Resource Graph: access denied"),))

    def test_a_disk_takes_its_size_only_from_its_own_record(self) -> None:
        """A managed disk's own record gives its size; a VHD's comes from the VM; a missing record or size is named."""
        vhd: Json = {
            "lun": 1,
            "name": "vhd-one",
            "vhd": {"uri": "https://store.example.test/one.vhd"},
            "diskSizeGB": 128,
        }
        data = [attached(0, "data-one", 512), vhd, attached(2, "data-two", 512), attached(3, "data-gone", 512)]
        disks = [disk_row("data-one", 1024, "P30"), {**disk_row("data-two", 512, "P20"), "sizeGb": None}]
        calls = [*azure_inventory([vm_row("vm-one", data), vm_row("vm-empty", [])], disks), skus()]
        inventory, _ = self.read(calls)
        self.assertEqual(inventory.read, (ScopeRead("subscription-one", 2, 2),))
        (vm,) = inventory.vms
        self.assertEqual(
            [(disk.lun, disk.size_gb, disk.note) for disk in vm.data],
            [
                (0, 1024, ""),
                (1, 128, UNMANAGED),
                (2, None, NO_SIZE),
                (3, None, NO_RECORD),
            ],
        )

    def test_a_vm_whose_record_cannot_be_read_is_named(self) -> None:
        """One has no name, another a data disk without its LUN; both are counted, and the VM beside them is read.

        A row of a subscription the run doesn't read, and a row of a cluster's node, are not named.
        """
        no_lun = vm_row("vm-two", [{"managedDisk": {"id": "data-two"}}], location="West Europe")
        rows = [
            vm_row("vm-one", [attached(0, "data-one", 512)]),
            no_lun,
            {**vm_row("vm-three", []), "name": None},
            {**no_lun, "name": "vm-elsewhere", "subscriptionId": "sub-elsewhere"},
            {**no_lun, "name": "vm-node", "resourceGroup": "Group-Nodes"},
        ]
        nodes: Json = {
            "subscriptionId": SUB,
            "name": "group-nodes",
            "managedBy": f"/subscriptions/{SUB}/resourcegroups/group-one/providers/{AKS}/cluster-one",
        }
        inventory, _ = self.read([*azure_inventory(rows, [disk_row("data-one", 512, "P20")], [nodes]), skus()])
        self.assertEqual([vm.name for vm in inventory.vms], ["vm-one"])
        unread = "its record can't be read: "
        named = (
            NotAssessed(AZURE, SUB, "westeurope", "vm-two", f"{unread}dataDisks[0].lun is missing"),
            NotAssessed(AZURE, SUB, "westeurope", NO_NAME, f"{unread}name is missing"),
        )
        self.assertEqual(inventory.not_assessed, named)
        # vm-one, vm-two, vm-three and vm-node: the node's row is the subscription's too.
        self.assertEqual(inventory.read, (ScopeRead("subscription-one", 4, 1),))

    def test_it_is_named_beside_the_others_when_the_managed_groups_cannot_be_read(self) -> None:
        """Neither VM can be told apart from a cluster's node; the one whose record can't be read keeps its reason."""
        rows = [vm_row("vm-one", [attached(0, "data-one", 512)]), vm_row("vm-two", [{"managedDisk": None}])]
        calls = [
            *azure_inventory(rows, [])[:3],
            az_failure(graph_args(azure_cloud.MANAGED_GROUPS_QUERY), REFUSED_AZURE),
        ]
        inventory, _ = self.read(calls)
        reasons = {vm.name: vm.reason for vm in inventory.not_assessed}
        self.assertEqual(
            reasons,
            {
                "vm-one": "could not tell which VMs are cluster nodes: access denied",
                "vm-two": "its record can't be read: dataDisks[0].lun is missing",
            },
        )

    def test_a_disk_whose_record_cannot_be_read_has_none(self) -> None:
        """Its VM's disk says so, as for a managed disk whose id the VM leaves out; the disk beside it is read."""
        no_id: Json = {"lun": 2, "managedDisk": {"storageAccountType": "Premium_LRS"}, "diskSizeGB": 512}
        data = [attached(0, "data-one", 512), attached(1, "data-two", 512), no_id]
        disks = [disk_row("data-one", 512, "P20"), {**disk_row("data-two", 512, "P20"), "sizeGb": "512 GB"}]
        inventory, _ = self.read([*azure_inventory([vm_row("vm-one", data)], disks), skus()])
        (vm,) = inventory.vms
        self.assertEqual([disk.note for disk in vm.data], ["", NO_RECORD, NO_RECORD])
        self.assertEqual(inventory.read, (ScopeRead("subscription-one", 1, 2),))

    def test_a_vm_whose_power_azure_does_not_report_is_taken_as_running(self) -> None:
        """Resource Graph gives no state, or one it doesn't know; a deallocated VM isn't running."""
        powers = ("PowerState/running", "", "PowerState/unknown", "PowerState/deallocated")
        rows = [vm_row(f"vm-{power}", [attached(0, "data-one", 512)], power=power) for power in powers]
        inventory, _ = self.read([*azure_inventory(rows, [disk_row("data-one", 512, "P20")]), skus()])
        self.assertEqual([vm.running for vm in inventory.vms], [True, True, True, False])

    def test_a_managed_by_that_names_no_resource_type_leaves_out_only_its_groups_vms(self) -> None:
        """They are left to a service that isn't known; a cluster's node is told apart whatever the case of its type."""
        data = [attached(0, "data-one", 512)]
        rows = [
            vm_row("vm-one", data),
            vm_row("vm-two", data, resourceGroup="group-two"),
            vm_row("vm-node", data, resourceGroup="group-nodes"),
        ]
        groups: List[Json] = [
            {"subscriptionId": SUB, "name": "group-two", "managedBy": "not-a-resource-id"},
            {"subscriptionId": SUB, "name": "group-nodes", "managedBy": f"/PROVIDERS/{AKS.upper()}/cluster-one"},
        ]
        inventory, _ = self.read([*azure_inventory(rows, [disk_row("data-one", 512, "P20")], groups), skus()])
        self.assertEqual({vm.name: screen(vm) for vm in inventory.vms}, {"vm-one": (), "vm-two": (LEFT_TO_UNKNOWN,)})
        self.assertEqual(inventory.not_assessed, ())

    def test_limits_that_cannot_be_read_are_named(self) -> None:
        """A size the region doesn't list, or lists without a readable slot count, no size, and SKUs that fail."""
        vms = [
            vm_row("vm-one", [attached(0, "data-one", 512)]),
            vm_row("vm-big", [attached(0, "data-two", 512)], size="Standard_E4s_v5"),
            vm_row("vm-new", [attached(0, "data-three", 512)], size=""),
        ]
        malformed = {**D8S, "capabilities": [{"name": "MaxDataDiskCount", "value": "sixteen"}]}
        cases: List[Tuple[Call, List[str]]] = [
            (skus(), ["", "Standard_E4s_v5 not listed in westeurope", "size not reported"]),
            (skus(malformed), ["Standard_D8s_v5 not listed in westeurope"]),
            (az_failure(SKUS_ARGS, REFUSED_AZURE), ["access denied", "access denied"]),
        ]
        for answer, notes in cases:
            with self.subTest(notes):
                inventory, _ = self.read([*azure_inventory(vms[: len(notes)], []), answer])
                self.assertEqual([vm.facts_note for vm in inventory.vms], notes)


class AwsInventoryTest(CloudTestCase):
    """AwsInventory."""

    def read(self, calls: Sequence[Call]) -> Tuple[Inventory, WatchingRunner]:
        """Read the region's instances from calls."""
        host, runner = self.host(calls)
        return AwsInventory(AwsCli(host, StartedCommands()), AWS_SCOPE).read(ignore), runner

    def test_an_instance_with_only_its_root_volume_is_counted_not_listed(self) -> None:
        """No data volume: nothing more is read for it."""
        inventory, runner = self.read(region_reads(EU, [instance(1, "m6i.2xlarge", [])], [root_volume(1)]))
        self.assertEqual((inventory.vms, inventory.read, len(runner.runs)), ((), (ScopeRead(EU, 1, 1),), 2))

    def test_data_volumes_are_numbered_in_device_name_order(self) -> None:
        """A volume the region's list doesn't hold is named."""
        item = instance(1, "m6i.2xlarge", [("/dev/sdg", "vol-02"), ("/dev/sdf", "vol-01"), ("/dev/sdh", "vol-03")])
        volumes = [volume("vol-01", "gp2", 500, 1500), volume("vol-02", "gp3", 100, 3000, 125)]
        inventory, _ = self.read([*region_reads(EU, [item], volumes), types_call(), ssm_online(["i-01"])])
        (vm,) = inventory.vms
        self.assertEqual(
            [(disk.lun, disk.device, disk.size_gb, disk.note) for disk in vm.data],
            [(0, "/dev/sdf", 500, ""), (1, "/dev/sdg", 100, ""), (2, "/dev/sdh", None, NO_VOLUME)],
        )
        self.assertEqual((vm.name, vm.os_type, vm.power, vm.channel), ("i-01", "Linux", "Running", None))

    def test_limits_and_systems_manager_that_cannot_be_read_are_named(self) -> None:
        """The instance types and Systems Manager each fail: every instance says why."""
        item = instance(1, "m6i.2xlarge", [("/dev/sdf", "vol-01")])
        calls = [
            *region_reads(EU, [item], [volume("vol-01", "gp2", 500, 1500)]),
            aws_failure(["ec2", "describe-instance-types", "--region", EU], REFUSED_AWS),
            aws_failure(SSM_ONLINE_ARGS, REFUSED_AWS),
        ]
        (vm,) = self.read(calls)[0].vms
        self.assertEqual((vm.limits, vm.facts_note), (None, "instance type limits not readable: access denied"))
        self.assertEqual(vm.channel, "Systems Manager not readable: access denied")

    def test_a_type_the_region_doesnt_list_and_an_instance_systems_manager_doesnt_reach_are_named(self) -> None:
        """The type is not listed; the instance's agent is not online."""
        item = instance(1, "c7g.large", [("/dev/sdf", "vol-01")])
        calls = [*region_reads(EU, [item], [volume("vol-01", "gp2", 500, 1500)]), types_call(), ssm_online([])]
        (vm,) = self.read(calls)[0].vms
        self.assertEqual((vm.facts_note, vm.channel), ("c7g.large not listed in eu-west-1", NO_SSM))

    def test_an_instance_whose_record_cannot_be_read_is_named(self) -> None:
        """One has no network interfaces, another no id; both are counted, and the instance beside them is read."""
        unread = [
            {**instance(2, "m6i.2xlarge", [("/dev/sdf", "vol-02")]), "NetworkInterfaces": None},
            {**instance(3, "m6i.2xlarge", []), "InstanceId": None},
        ]
        items = [instance(1, "m6i.2xlarge", [("/dev/sdf", "vol-01")]), *unread]
        volumes = [volume("vol-01", "gp2", 500, 1500)]
        inventory, _ = self.read([*region_reads(EU, items, volumes), types_call(), ssm_online(["i-01"])])
        self.assertEqual([vm.name for vm in inventory.vms], ["i-01"])
        named = (
            NotAssessed(AWS, ACCOUNT, EU, "i-02", "its record can't be read: NetworkInterfaces is missing"),
            NotAssessed(AWS, ACCOUNT, EU, "an instance with no id", "its record can't be read: InstanceId is missing"),
        )
        self.assertEqual(inventory.not_assessed, named)
        self.assertEqual(inventory.read, (ScopeRead(EU, 3, 1),))

    def test_an_instance_that_doesnt_name_its_root_volume_is_named(self) -> None:
        """Its root volume can't be told from a data volume. One without volumes isn't named, nor is an EKS node."""
        data = [("/dev/sdf", "vol-01")]
        items = [
            instance(1, "m6i.2xlarge", data, {"Name": "db"}),
            {**instance(2, "m6i.2xlarge", []), "BlockDeviceMappings": []},
            instance(3, "m6i.2xlarge", data, {"eks:cluster-name": "cluster-one"}),
        ]
        rootless = [{key: value for key, value in item.items() if key != "RootDeviceName"} for item in items]
        inventory, runner = self.read(region_reads(EU, rootless, []))
        named = NotAssessed(AWS, ACCOUNT, EU, "db", "its root volume is not named")
        self.assertEqual(inventory.not_assessed, (named,))
        self.assertEqual((inventory.vms, inventory.read, len(runner.runs)), ((), (ScopeRead(EU, 3, 0),), 2))

    def test_an_instance_at_other_prices_than_its_regions_is_named(self) -> None:
        """In a Local Zone, in a Wavelength Zone and on an Outpost. Those in the region's zones stay, or in none.

        An EKS node among them is the Kubernetes part's.
        """
        data = [("/dev/sdf", "vol-01")]
        outpost = {"OutpostArn": "arn:aws:outposts:eu-west-1:123456789012:outpost/op-01"}
        items = [
            {**instance(1, "m6i.2xlarge", data), "Placement": {"AvailabilityZone": "eu-west-1c"}},
            {**instance(2, "m6i.2xlarge", data), "Placement": {"AvailabilityZone": "eu-west-1-lon-1a"}},
            {**instance(3, "m6i.2xlarge", data), "Placement": {"AvailabilityZone": "eu-west-1-wl1-dub-wlz-1"}},
            {**instance(4, "m6i.2xlarge", data), "Placement": {"AvailabilityZone": "eu-west-1a"}, **outpost},
            instance(5, "m6i.2xlarge", data),
            {**instance(6, "m6i.2xlarge", data, {"eks:cluster-name": "cluster-one"}), **outpost},
        ]
        calls = [*region_reads(EU, items, []), types_call(), ssm_online([])]
        inventory, _ = self.read(calls)
        self.assertEqual([vm.name for vm in inventory.vms], ["i-01", "i-05"])
        reason = "in a Local or Wavelength Zone or on an Outpost, at other prices than the region's"
        named = tuple(NotAssessed(AWS, ACCOUNT, EU, f"i-0{number}", reason) for number in (2, 3, 4))
        self.assertEqual(inventory.not_assessed, named)

    def test_an_instance_that_a_service_runs_is_named(self) -> None:
        """EMR and Batch tag theirs, and EC2 says which another service manages; a cluster's own tags say none of that.

        A volume that a service manages is read, and says so.
        """
        items = [
            instance(1, "m6i.2xlarge", [("/dev/sdf", "vol-01"), ("/dev/sdg", "vol-02")], {"team": "data"}),
            instance(2, "m6i.2xlarge", [("/dev/sdf", "vol-03")], {"aws:elasticmapreduce:job-flow-id": "j-01"}),
            instance(3, "m6i.2xlarge", [("/dev/sdf", "vol-04")], {"AWSBatchServiceTag": "batch"}),
            {**instance(4, "m6i.2xlarge", [("/dev/sdf", "vol-05")]), "Operator": {"Managed": True}},
        ]
        managed = {**volume("vol-02", "gp3", 100, 3000, 125), "Operator": {"Managed": True}}
        calls = [
            *region_reads(EU, items, [volume("vol-01", "gp2", 500, 1500), managed]),
            types_call(),
            ssm_online(["i-01"]),
        ]
        inventory, _ = self.read(calls)
        (vm,) = inventory.vms
        kept = [("vol-01", ""), ("vol-02", "another AWS service manages its disk")]
        self.assertEqual([("" if data.disk is None else data.disk.id, data.note) for data in vm.data], kept)
        reason = "run by another AWS service: it is left to that service"
        named = tuple(NotAssessed(AWS, ACCOUNT, EU, f"i-0{number}", reason) for number in (2, 3, 4))
        self.assertEqual(inventory.not_assessed, named)

    def test_a_volume_whose_record_cannot_be_read_has_none(self) -> None:
        """Its instance's disk says so, and it is counted; the volume beside it is read."""
        item = instance(1, "m6i.2xlarge", [("/dev/sdf", "vol-01"), ("/dev/sdg", "vol-02")])
        volumes = [volume("vol-01", "gp2", 500, 1500), {**volume("vol-02", "io2", 500, 1500), "Size": "500 GiB"}]
        inventory, _ = self.read([*region_reads(EU, [item], volumes), types_call(), ssm_online(["i-01"])])
        (vm,) = inventory.vms
        self.assertEqual([disk.note for disk in vm.data], ["", "volume details not readable"])
        self.assertEqual(inventory.read, (ScopeRead(EU, 1, 2),))

    def test_windows_instances_ask_nothing_of_systems_manager(self) -> None:
        """Only a Linux instance is read inside, so a region of Windows instances reads no agent list."""
        item = {**instance(1, "m6i.2xlarge", [("/dev/sdf", "vol-01")]), "Platform": "windows"}
        inventory, runner = self.read([*region_reads(EU, [item], [volume("vol-01", "gp2", 500, 1500)]), types_call()])
        self.assertEqual(([vm.os_type for vm in inventory.vms], len(runner.runs)), (["Windows"], 3))

    def test_a_region_that_fails_is_named(self) -> None:
        """The region's instances can't be read."""
        inventory, _ = self.read([aws_failure(instances_args(EU), REFUSED_AWS)])
        self.assertEqual(inventory.unread, (Unread(AWS, EU, "access denied"),))

    def test_the_eks_cluster_list_is_read_once_for_a_region(self) -> None:
        """Two instances tagged as nodes of clusters EKS doesn't list: both kept, from the one list answer there is."""
        tags = [{"kubernetes.io/cluster/own-one": "owned"}, {"kubernetes.io/cluster/own-two": "shared"}]
        items = [
            instance(number, "m6i.2xlarge", [("/dev/sdf", f"vol-0{number}")], tags[number - 1]) for number in (1, 2)
        ]
        volumes = [volume("vol-01", "gp2", 500, 1500), volume("vol-02", "gp2", 500, 1500)]
        calls = [*region_reads(EU, items, volumes), cluster_list(["cluster-one"]), types_call(), ssm_online(["i-01"])]
        inventory, _ = self.read(calls)
        self.assertEqual([(vm.name, vm.channel) for vm in inventory.vms], [("i-01", None), ("i-02", NO_SSM)])
