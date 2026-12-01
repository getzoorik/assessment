"""AWS's disks and VMs for the account part, on made-up answers of EC2, EKS and EC2 Auto Scaling."""

from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Sequence

from tests.replay.disks import NITRO_TYPE, XEN_TYPE, volume
from tests.replay.recording import Call
from tests.replay.scenarios import ACCOUNT, EU, US, Json, aws_call, aws_failure, instance, instances_args
from tests.unit.clis import CloudTestCase, WatchingRunner
from zoorik.account.aws_inventory import AwsAccount
from zoorik.account.model import (
    AccountDisk,
    AccountEstate,
    DiskState,
    DiskTrait,
    Feature,
    Held,
    Machine,
    MachineDisk,
    Power,
    Stays,
)
from zoorik.cloud.aws import AwsCli, AwsScope
from zoorik.cloud.keys import AWS
from zoorik.cloud.started import StartedCommands
from zoorik.metrics.model import OS_DISK, MetricKey, metric_window
from zoorik.pricing.disks import DiskSpec
from zoorik.pricing.machines import Capacity
from zoorik.savings import Place

HERE = Place(AWS, ACCOUNT, EU)
REFUSED = "An error occurred (UnauthorizedOperation) when calling the operation: not authorized.\n"
# The metric window starts at 2025-12-22T09:00:00Z.
BEFORE = "2025-12-22T08:59:59+00:00"
WITHIN = "2025-12-22T09:00:00+00:00"
NITRO = "m6i.2xlarge"
STORE = "m6id.2xlarge"
XEN = "m4.xlarge"
STORED: Json = {"Disks": [{"Count": 1}], "NvmeSupport": "required"}
STORE_TYPE: Json = {**NITRO_TYPE, "InstanceType": STORE, "InstanceStorageInfo": STORED}
GROUP_TAG = "aws:autoscaling:groupName"
NODE: Mapping[str, str] = {"eks:cluster-name": "cluster-one"}
# The tag of a node that EKS doesn't tag itself; only the cluster list says whether its cluster is EKS's.
SELF_MANAGED: Mapping[str, str] = {"kubernetes.io/cluster/cluster-one": "owned"}
ARGS: Dict[str, List[str]] = {
    "instances": instances_args(EU),
    "volumes": ["ec2", "describe-volumes", "--region", EU],
    "types": ["ec2", "describe-instance-types", "--region", EU],
    "clusters": ["eks", "list-clusters", "--region", EU],
    "groups": ["autoscaling", "describe-auto-scaling-groups", "--region", EU],
}


def ignore(done: int, total: int) -> None:
    """Take a read's progress, which these tests don't check."""


def vm(number: int = 1, kind: str = NITRO, tags: Optional[Mapping[str, str]] = None, **changed: object) -> Json:
    """Make an instance with one data volume, started before the window, with changes."""
    made = instance(number, kind, [("/dev/sdf", f"vol-data-0{number}")], tags)
    return {**made, "LaunchTime": BEFORE, **changed}


def mapping(device: str, volume_id: str, attached: str) -> Json:
    """Make one of an instance's volumes, attached at a time."""
    return {"DeviceName": device, "Ebs": {"VolumeId": volume_id, "AttachTime": attached}}


def data(volume_id: str = "vol-data-01", *holders: Json, **changed: object) -> Json:
    """Make a gp3 volume of 500 GiB made before the window, held by holders, with changes."""
    made = volume(volume_id, "gp3", 500, 3000, 125)
    return {**made, "CreateTime": BEFORE, "Attachments": list(holders), **changed}


def on(number: int = 1, *, own: bool = False) -> Json:
    """Make a volume's attachment to an instance."""
    return {"InstanceId": f"i-0{number}", "DeleteOnTermination": own}


def group(name: str, least: int = 2, most: int = 2, **changed: object) -> Json:
    """Make an Auto Scaling group, with changes."""
    return {"AutoScalingGroupName": name, "MinSize": least, "MaxSize": most, **changed}


@dataclass
class Account:
    """A made-up region: its instances, volumes, groups and EKS clusters, and the reads that fail."""

    instances: Sequence[Json] = ()
    volumes: Sequence[Json] = ()
    groups: Sequence[Json] = ()
    clusters: Sequence[str] = ()
    failing: Sequence[str] = field(default_factory=list)

    @property
    def calls(self) -> List[Call]:
        """Give the answers to every call."""
        answers: Mapping[str, Json] = {
            "instances": {"Reservations": [{"Instances": list(self.instances)}]},
            "volumes": {"Volumes": list(self.volumes)},
            "types": {"InstanceTypes": [NITRO_TYPE, STORE_TYPE, XEN_TYPE]},
            "clusters": {"clusters": list(self.clusters)},
            "groups": {"AutoScalingGroups": list(self.groups)},
        }
        return [
            aws_failure(args, REFUSED) if name in self.failing else aws_call(args, answers[name])
            for name, args in ARGS.items()
        ]


class AccountCase(CloudTestCase):
    """A test that reads a made-up account."""

    runner: WatchingRunner

    def estate(self, account: Account) -> AccountEstate:
        """Read the region's disks and VMs."""
        return self.read(account.calls, EU)

    def read(self, calls: Sequence[Call], *regions: str) -> AccountEstate:
        """Read the disks and VMs of regions from made-up calls."""
        host, self.runner = self.host(calls)
        scope = AwsScope(ACCOUNT, regions)
        return AwsAccount(AwsCli(host, StartedCommands()), scope).read(metric_window(self.clock), ignore)

    def disk(
        self, row: Json, *instances: Json, failing: Sequence[str] = (), clusters: Sequence[str] = ()
    ) -> AccountDisk:
        """Read one volume beside instances."""
        (found,) = self.estate(Account(instances, [row], clusters=clusters, failing=failing)).disks
        return found

    def machines(self, *rows: Json, groups: Sequence[Json] = (), failing: Sequence[str] = ()) -> Dict[str, Machine]:
        """Read instances by their ids."""
        estate = self.estate(Account(rows, groups=groups, failing=failing))
        return {machine.id: machine for machine in estate.machines}

    def machine(self, row: Json, groups: Sequence[Json] = (), failing: Sequence[str] = ()) -> Machine:
        """Read one instance."""
        (found,) = self.machines(row, groups=groups, failing=failing).values()
        return found

    @property
    def asked(self) -> List[str]:
        """Give the calls that were made, by their names."""
        return [f"{argv[1]} {argv[2]}" for argv in self.runner.argvs]


class DisksTest(AccountCase):
    """The account's volumes."""

    def test_a_volume_on_a_vm_has_all_of_it(self) -> None:
        """Its price facts, the instance whose metrics hold its activity, and what says which types it may become."""
        found = self.disk(data("vol-data-01", on(), Tags=[{"Key": "Name", "Value": "orders"}]), vm())
        expected = AccountDisk(
            id="vol-data-01",
            name="orders",
            place=HERE,
            spec=DiskSpec("gp3", 500, "", 3000, 125),
            state=DiskState.ATTACHED,
            vm=MetricKey("i-01", ACCOUNT, EU),
            lun=0,
            cached=False,
            new=False,
            held=None,
            claim="",
            has=frozenset((DiskTrait.DATA, DiskTrait.NITRO)),
        )
        self.assertEqual(found, expected)

    def test_a_volume_with_no_name_is_named_by_its_id(self) -> None:
        """It has no tags, or an empty Name."""
        for tags in (None, [], [{"Key": "Name", "Value": ""}]):
            with self.subTest(tags):
                self.assertEqual(self.disk(data(Tags=tags)).name, "vol-data-01")

    def test_the_state_says_whether_anything_holds_it(self) -> None:
        """A volume that is being made, deleted or is in error isn't sure to be either."""
        for said, state in (
            ("available", DiskState.FREE),
            ("in-use", DiskState.ATTACHED),
            ("creating", DiskState.BUSY),
            ("deleting", DiskState.BUSY),
            ("error", DiskState.BUSY),
            ("", DiskState.BUSY),
        ):
            with self.subTest(said):
                self.assertIs(self.disk(data(State=said)).state, state)

    def test_a_volume_made_in_the_window_is_new(self) -> None:
        """The window starts at 9:00:00 on 22 Dec, to the second. One that doesn't say when it was made is new."""
        for made, new in ((BEFORE, False), (WITHIN, True), ("", True)):
            with self.subTest(made):
                self.assertIs(self.disk(data(CreateTime=made)).new, new)

    def test_a_root_volume_holds_the_system(self) -> None:
        """Its instance names it; where that isn't known, no volume is sure to hold data only."""
        root = data("vol-root-01", on())
        found = self.disk(root, vm())
        self.assertEqual((found.lun, found.has), (OS_DISK, frozenset([DiskTrait.NITRO])))
        unknown = self.disk(data("vol-data-01", on()), vm(RootDeviceName=None))
        self.assertEqual((unknown.lun, unknown.has), (0, frozenset([DiskTrait.NITRO])))

    def test_a_volume_on_an_instance_that_isnt_nitro_has_no_such_trait(self) -> None:
        """Nor has one on an instance whose type the region doesn't list, or whose types can't be read."""
        row = data("vol-data-01", on())
        plain = frozenset([DiskTrait.DATA])
        self.assertEqual(self.disk(row, vm(kind=XEN)).has, plain)
        self.assertEqual(self.disk(row, vm(kind="z9.large")).has, plain)
        self.assertEqual(self.disk(row, vm(), failing=["types"]).has, plain)

    def test_a_volume_that_nothing_holds_has_no_instance(self) -> None:
        """Nothing says what it holds, and no metrics are of an instance's."""
        found = self.disk(data(State="available"), vm())
        self.assertEqual((found.vm, found.lun), (None, OS_DISK))
        self.assertEqual((found.has, found.held), (frozenset(), None))

    def test_a_volume_that_more_than_one_instance_may_hold_is_not_measured(self) -> None:
        """Whether it is on one of them or on two: each has only a part of its activity."""
        both = {DiskTrait.DATA, DiskTrait.NITRO}
        for holders, shared, has in (
            ([on()], True, {*both, DiskTrait.SHARED}),
            ([on(1), on(2)], True, {*both, DiskTrait.SHARED}),
            ([on(1), on(2)], False, both),
        ):
            found = self.disk(data("vol-data-01", *holders, MultiAttachEnabled=shared), vm(), vm(2))
            with self.subTest(len(holders), shared=shared):
                self.assertEqual((found.vm, found.has), (None, has))

    def test_what_one_of_its_instances_hasnt_a_volume_hasnt(self) -> None:
        """It is the root volume of the second, which isn't Nitro."""
        second = vm(2, XEN, BlockDeviceMappings=[mapping("/dev/xvda", "vol-data-01", BEFORE)])
        found = self.disk(data("vol-data-01", on(1), on(2), MultiAttachEnabled=True), vm(), second)
        self.assertEqual(found.has, {DiskTrait.SHARED})

    def test_a_volume_whose_instance_has_no_record_is_not_measured(self) -> None:
        """Its instance is being ended, or its record can't be read."""
        found = self.disk(data("vol-data-01", on(9)), vm())
        self.assertEqual((found.vm, found.has, found.held), (None, frozenset(), None))

    def test_a_volume_claim_is_named(self) -> None:
        """By both of the tags its cluster gives it."""
        namespace, name = "kubernetes.io/created-for/pvc/namespace", "kubernetes.io/created-for/pvc/name"
        for tags, claim in (
            ({namespace: "shop", name: "orders-db"}, "shop/orders-db"),
            ({namespace: "shop"}, ""),
            ({name: "orders-db"}, ""),
        ):
            with self.subTest(tags):
                found = self.disk(data(Tags=[{"Key": key, "Value": value} for key, value in tags.items()]))
                self.assertEqual(found.claim, claim)


class GoesTest(AccountCase):
    """The volumes that go when the instance that holds them does."""

    def test_it_goes_where_ec2_deletes_it_with_the_instance(self) -> None:
        """A volume that nothing holds goes with nothing."""
        for holders, goes in (([on(own=True)], True), ([on()], False), ([], False)):
            with self.subTest(holders):
                self.assertIs(self.disk(data("vol-data-01", *holders), vm()).goes, goes)

    def test_it_goes_with_a_clusters_machine_that_no_tag_tells(self) -> None:
        """Of the node's two volumes, the claim's stays, as does another instance's, and what nothing holds."""
        rows = [
            data("vol-own", on(own=True)),
            data("vol-claim", on()),
            data("vol-other", on(2, own=True)),
            data("vol-free", State="available"),
        ]
        estate = self.estate(Account([vm(), vm(2)], rows)).without({"i-01"})
        self.assertEqual([disk.id for disk in estate.disks], ["vol-claim", "vol-other", "vol-free"])
        self.assertEqual([machine.id for machine in estate.machines], ["i-02"])


class HeldDisksTest(AccountCase):
    """The volumes that aren't the customer's to change."""

    def test_a_volume_that_comes_and_goes_with_an_eks_node_is_the_machines(self) -> None:
        """A cluster's volume, which stays when its node goes, is the customer's."""
        for own, held in ((True, Held.MACHINE), (False, None)):
            with self.subTest(own=own):
                self.assertIs(self.disk(data("vol-data-01", on(own=own)), vm(tags=NODE)).held, held)

    def test_a_volume_that_comes_and_goes_with_a_vm_is_the_customers(self) -> None:
        """The customer changes it on the VM, or in what the VM is made from."""
        for tags in ({}, {GROUP_TAG: "web"}, SELF_MANAGED):
            with self.subTest(tags):
                found = self.disk(data("vol-data-01", on(own=True)), vm(tags=tags), clusters=["cluster-two"])
                self.assertIsNone(found.held)

    def test_a_volume_that_another_service_manages_is_held(self) -> None:
        """AWS says so of the volume, or of what it is attached to, or of the instance it comes and goes with."""
        fargate: Json = {"InstanceOwningService": "ecs.amazonaws.com", "DeleteOnTermination": True}
        for row, machine in (
            (data("vol-data-01", State="available", Operator={"Managed": True}), vm()),
            (data("vol-data-01", fargate), vm()),
            (data("vol-data-01", on(own=True)), vm(Operator={"Managed": True})),
            (data("vol-data-01", on(own=True)), vm(tags={"aws:elasticmapreduce:job-flow-id": "j-01"})),
            (data("vol-data-01", on(own=True)), vm(tags={"AWSBatchServiceTag": "batch"})),
        ):
            with self.subTest(row=row, machine=machine):
                self.assertIs(self.disk(row, machine).held, Held.SERVICE)
        self.assertIsNone(self.disk(data("vol-data-01", on()), vm(Operator={"Managed": True})).held)

    def test_where_the_holder_isnt_known_a_volume_that_goes_with_it_is_unsure(self) -> None:
        """It may be an EKS node: its record is missing, its cluster can't be told, or no instance could be read."""
        row = data("vol-data-01", on(own=True))
        kept = data("vol-data-01", on())
        for machine, failing in (
            (vm(2), ()),
            (vm(tags=SELF_MANAGED), ["clusters"]),
            (vm(), ["instances"]),
        ):
            with self.subTest(machine=machine, failing=failing):
                self.assertIs(self.disk(row, machine, failing=failing).held, Held.UNKNOWN)
                self.assertIsNone(self.disk(kept, machine, failing=failing).held)

    def test_a_volume_in_use_that_names_no_holder_is_unsure(self) -> None:
        """Nothing says what it is attached to; one that nothing holds needs no holder."""
        self.assertIs(self.disk(data()).held, Held.UNKNOWN)
        self.assertIsNone(self.disk(data(State="available")).held)

    def test_a_volume_that_goes_with_one_of_its_instances_is_that_ones(self) -> None:
        """The other lets it stay."""
        row = data("vol-data-01", on(1), on(2, own=True), MultiAttachEnabled=True)
        self.assertIs(self.disk(row, vm(), vm(2, tags=NODE)).held, Held.MACHINE)


class MachinesTest(AccountCase):
    """The account's VMs."""

    def test_a_vm_has_all_of_it(self) -> None:
        """How it is bought and placed, its volumes, and what its type must offer."""
        placed = {"AvailabilityZone": "eu-west-1b", "Tenancy": "default", "GroupName": ""}
        tags = {"Name": "web", "env": "dev"}
        found = self.machine(vm(tags=tags, Placement=placed, CurrentInstanceBootMode="uefi", EnaSupport=True))
        expected = Machine(
            id="i-01",
            name="web",
            place=HERE,
            zone="eu-west-1b",
            kind=NITRO,
            linux=True,
            windows=False,
            capacity=Capacity.REGULAR,
            power=Power.ON,
            stays=frozenset(),
            group="",
            fixed=True,
            new=False,
            disks=(
                MachineDisk("vol-root-01", OS_DISK, cached=False),
                MachineDisk("vol-data-01", 0, cached=False),
            ),
            slots=2,
            nics=1,
            addresses=0,
            has=frozenset((Feature.ENA, Feature.UEFI)),
            non_production=True,
        )
        self.assertEqual(found, expected)

    def test_eks_nodes_are_left_out(self) -> None:
        """The Kubernetes part counts them; a node of a cluster that isn't EKS's stays."""
        rows = [vm(1), vm(2, tags=NODE), vm(3, tags=SELF_MANAGED)]
        for clusters, kept in ((["cluster-one"], ["i-01"]), (["cluster-two"], ["i-01", "i-03"])):
            with self.subTest(clusters):
                estate = self.estate(Account(rows, clusters=clusters))
                self.assertEqual([machine.id for machine in estate.machines], kept)
                self.assertEqual(estate.machines_unread, ())

    def test_only_a_vm_charged_for_windows_pays_for_it(self) -> None:
        """One with SQL Server, with Red Hat, or that doesn't say is priced without its software."""
        for operation, pays in (
            ("RunInstances:0002", True),
            ("RunInstances", False),
            ("RunInstances:0006", False),
            ("RunInstances:0010", False),
            ("RunInstances:0800", False),
            ("", False),
        ):
            with self.subTest(operation):
                self.assertIs(self.machine(vm(UsageOperation=operation)).windows, pays)

    def test_whether_a_vm_runs_linux_is_known_apart_from_what_it_pays(self) -> None:
        """Windows on a licence of the customer's own is charged as Linux is."""
        for platform, linux in (("windows", False), (None, True)):
            found = self.machine(vm(Platform=platform, UsageOperation="RunInstances:0800"))
            with self.subTest(platform):
                self.assertEqual((found.linux, found.windows), (linux, False))

    def test_a_vm_takes_a_place_for_each_volume_and_for_each_interface_after_the_first(self) -> None:
        """A root volume and a data volume, with no, one and three network interfaces."""
        for interfaces, slots in ((0, 2), (1, 2), (3, 4)):
            found = self.machine(vm(NetworkInterfaces=[{} for _ in range(interfaces)]))
            with self.subTest(interfaces):
                self.assertEqual((found.slots, found.nics), (slots, interfaces))

    def test_the_addresses_a_type_must_hold(self) -> None:
        """Those of the network interface that has most."""
        interfaces: List[Json] = [{"PrivateIpAddresses": [{"Primary": True}] * number} for number in (1, 4)]
        self.assertEqual(self.machine(vm(NetworkInterfaces=interfaces)).addresses, 4)

    def test_a_vm_that_a_scheduler_fills_isnt_fixed(self) -> None:
        """A machine of a cluster that EKS doesn't run, and one that runs Amazon ECS tasks, by its tags or its role."""
        profile = {"Arn": f"arn:aws:iam::{ACCOUNT}:instance-profile/shop-ECS-role"}
        for row, fixed in (
            (vm(tags=SELF_MANAGED), False),
            (vm(tags={"AmazonECSManaged": ""}), False),
            (vm(tags={"k8s.io/cluster-autoscaler/enabled": "true"}), False),
            (vm(IamInstanceProfile=profile), False),
            (vm(IamInstanceProfile={"Arn": f"arn:aws:iam::{ACCOUNT}:instance-profile/web"}), True),
            (vm(tags={"team": "web"}), True),
        ):
            with self.subTest(row):
                self.assertIs(self.machine(row).fixed, fixed)

    def test_the_state_says_whether_it_is_charged_for(self) -> None:
        """A VM that is stopping isn't any more."""
        for name, power in (
            ("pending", Power.ON),
            ("running", Power.ON),
            ("stopping", Power.OFF),
            ("stopped", Power.OFF),
        ):
            with self.subTest(name):
                self.assertIs(self.machine(vm(State={"Name": name})).power, power)

    def test_what_keeps_a_vm_as_it_is(self) -> None:
        """Each from its own field; a tenancy of default, and a setting that is off, keep nothing."""
        for row, stays in (
            (vm(InstanceLifecycle="spot"), {Stays.SPOT, Stays.ENDS}),
            (vm(InstanceLifecycle="capacity-block"), {Stays.OWN_PRICE}),
            (vm(InstanceLifecycle="interruptible-capacity-reservation"), {Stays.OWN_PRICE}),
            (vm(CapacityReservationId="cr-01"), {Stays.RESERVATION}),
            (vm(Placement={"Tenancy": "dedicated"}), {Stays.HOST}),
            (vm(Placement={"Tenancy": "host"}), {Stays.HOST}),
            (vm(Placement={"Tenancy": "default"}), set()),
            (vm(Placement={"GroupName": "placement-one"}), {Stays.PLACEMENT}),
            (vm(kind=STORE), {Stays.LOCAL_DISK}),
            (vm(RootDeviceType="instance-store"), {Stays.OS_ON_HOST}),
            (vm(RootDeviceType="ebs"), set()),
            (vm(Operator={"Managed": True}), {Stays.SERVICE}),
            (vm(Operator={"Managed": False}), set()),
            (vm(tags={"aws:elasticmapreduce:job-flow-id": "j-01"}), {Stays.SERVICE}),
            (vm(tags={"AWSBatchServiceTag": "batch"}), {Stays.SERVICE}),
            (vm(HibernationOptions={"Configured": True}), {Stays.HIBERNATION}),
            (vm(EnclaveOptions={"Enabled": True}), {Stays.ENCLAVE}),
            (vm(ProductCodes=[{"ProductCodeType": "marketplace"}]), {Stays.IMAGE}),
            (vm(CpuOptions={"NestedVirtualization": "enabled"}), {Stays.PROCESSOR}),
            (vm(NetworkInterfaces=[{"InterfaceType": "efa"}]), {Stays.NETWORK}),
            (vm(InstanceLifecycle="spot", tags={GROUP_TAG: "web"}), {Stays.SPOT}),
        ):
            with self.subTest(row):
                self.assertEqual(self.machine(row, [group("web")]).stays, stays)

    def test_a_vm_whose_type_isnt_known_may_have_a_local_disk(self) -> None:
        """The region doesn't list its type, or the types can't be read."""
        self.assertEqual(self.machine(vm(kind="z9.large")).stays, {Stays.LOCAL_DISK})
        self.assertEqual(self.machine(vm(), failing=["types"]).stays, {Stays.LOCAL_DISK})

    def test_spot_capacity_is_priced_as_such(self) -> None:
        """A capacity block is bought at a price of its own, but isn't spot."""
        for lifecycle, capacity in (("spot", Capacity.SPOT), ("capacity-block", Capacity.REGULAR)):
            with self.subTest(lifecycle):
                self.assertIs(self.machine(vm(InstanceLifecycle=lifecycle)).capacity, capacity)

    def test_a_vm_started_in_the_window_is_new(self) -> None:
        """It may have been given its type then. One that doesn't say when it was started is new."""
        for launched, new in ((BEFORE, False), (WITHIN, True), ("", True)):
            with self.subTest(launched):
                self.assertIs(self.machine(vm(LaunchTime=launched)).new, new)

    def test_a_vm_in_no_group_is_as_old_as_itself(self) -> None:
        """An older VM beside it, in no group either, says nothing of it, though it was made in the window."""
        volumes = [mapping("/dev/xvda", "vol-root-01", WITHIN)]
        found = self.machines(vm(1, LaunchTime=WITHIN, BlockDeviceMappings=volumes), vm(2))
        self.assertEqual({name: machine.new for name, machine in found.items()}, {"i-01": True, "i-02": False})

    def test_a_vm_whose_boot_mode_isnt_known_needs_both(self) -> None:
        """AWS gives it of an instance that has started once."""
        for mode, has in (
            ("legacy-bios", {Feature.LEGACY_BIOS}),
            ("uefi", {Feature.UEFI}),
            ("", {Feature.LEGACY_BIOS, Feature.UEFI}),
        ):
            with self.subTest(mode):
                self.assertEqual(self.machine(vm(CurrentInstanceBootMode=mode)).has, has)

    def test_a_vm_that_uses_nitro_tpm_needs_it(self) -> None:
        """AWS names its version, or none."""
        for said, needed in (("v2.0", True), (None, False)):
            with self.subTest(said):
                self.assertIs(Feature.TPM in self.machine(vm(TpmSupport=said)).has, needed)

    def test_the_tags_say_more_than_the_name(self) -> None:
        """The name counts where no tag says anything."""
        for tags, expected in (
            ({"Name": "web-dev"}, True),
            ({"Name": "web"}, False),
            ({"Name": "web-dev", "env": "production"}, False),
            ({"Name": "web-prod", "env": "staging"}, True),
            (None, False),
        ):
            with self.subTest(tags):
                self.assertIs(self.machine(vm(tags=tags)).non_production, expected)


class GroupsTest(AccountCase):
    """The VMs of Auto Scaling groups."""

    def member(self, *groups: Json, failing: Sequence[str] = ()) -> Machine:
        """Read a VM of the group web."""
        return self.machine(vm(tags={GROUP_TAG: "web"}), groups, failing)

    def test_a_group_of_one_number_is_fixed(self) -> None:
        """Its least and its most are the same, so nothing starts another VM when one gets busier."""
        for least, most, fixed in ((2, 2, True), (1, 4, False)):
            found = self.member(group("web", least, most), group("api", 1, 1))
            with self.subTest(least=least, most=most):
                self.assertEqual((found.group, found.fixed, found.stays), (f"{EU}/web", fixed, frozenset()))

    def test_a_group_that_mixes_types_stays(self) -> None:
        """Its policy names several, so no one type is its VMs'."""
        mixed = group("web", MixedInstancesPolicy={"LaunchTemplate": {}})
        self.assertEqual(self.member(mixed).stays, {Stays.MIXED})

    def test_a_group_that_isnt_known_isnt_fixed_and_may_mix_types(self) -> None:
        """Its record is missing, or the groups can't be read."""
        for found in (self.member(group("api")), self.member(group("web"), failing=["groups"])):
            self.assertEqual((found.fixed, found.stays), (False, {Stays.MIXED}))

    def test_groups_are_read_only_where_a_vm_is_in_one(self) -> None:
        """An EKS node's group is the Kubernetes part's."""
        for tags, read in (({GROUP_TAG: "web"}, True), ({**NODE, GROUP_TAG: "web"}, False), (None, False)):
            self.estate(Account([vm(tags=tags)]))
            with self.subTest(tags):
                self.assertIs("autoscaling describe-auto-scaling-groups" in self.asked, read)

    def test_a_groups_vm_is_as_old_as_the_oldest_of_its_vms(self) -> None:
        """One that the group made in the window does what an older one of the same group did, and no other."""
        web, api = {GROUP_TAG: "web"}, {GROUP_TAG: "api"}
        young = vm(1, tags=web, LaunchTime=WITHIN, BlockDeviceMappings=[mapping("/dev/xvda", "vol-root-01", WITHIN)])
        for tags, launched, new in (
            (web, BEFORE, False),
            (web, WITHIN, True),
            (web, "", True),
            (api, BEFORE, True),
            (None, BEFORE, True),
        ):
            found = self.machines(young, vm(2, tags=tags, LaunchTime=launched), groups=[group("web"), group("api")])
            with self.subTest(tags, launched=launched):
                self.assertIs(found["i-01"].new, new)

    def test_a_groups_vm_that_was_started_again_is_new(self) -> None:
        """Ten minutes after its root volume was attached it may have been given another type."""
        web = {GROUP_TAG: "web"}
        for root, launched, new in (
            (WITHIN, "2025-12-22T09:10:00+00:00", False),
            (WITHIN, "2025-12-22T09:10:01+00:00", True),
            ("2025-12-22T09:10:00.000Z", WITHIN, False),
            (BEFORE, "2025-12-23T09:00:00+00:00", True),
            ("", WITHIN, True),
            (WITHIN, "", True),
        ):
            volumes = [mapping("/dev/sdf", "vol-data-01", BEFORE), mapping("/dev/xvda", "vol-root-01", root)]
            row = vm(1, tags=web, LaunchTime=launched, BlockDeviceMappings=volumes)
            found = self.machines(row, vm(2, tags=web), groups=[group("web")])
            with self.subTest(root, launched=launched):
                self.assertIs(found["i-01"].new, new)

    def test_a_groups_vm_whose_root_volume_is_its_hosts_may_have_been_started_again(self) -> None:
        """Nothing says when it was made."""
        row = vm(1, tags={GROUP_TAG: "web"}, LaunchTime=WITHIN, BlockDeviceMappings=[])
        found = self.machines(row, vm(2, tags={GROUP_TAG: "web"}), groups=[group("web")])
        self.assertTrue(found["i-01"].new)


class UnreadTest(AccountCase):
    """What can't be read is left out, and named once."""

    def unread(self, account: Account) -> Sequence[Sequence[str]]:
        """Give what couldn't be read of the disks, and of the VMs."""
        estate = self.estate(account)
        return estate.disks_unread, estate.machines_unread

    def test_where_the_instances_cant_be_read_the_volumes_stay(self) -> None:
        """Those that nothing holds count all the same."""
        account = Account([vm()], [data(State="available")], failing=["instances"])
        text = (f"AWS's instances in {EU} not read: access denied",)
        self.assertEqual(self.unread(account), (text, text))
        estate = self.estate(account)
        self.assertEqual([disk.state for disk in estate.disks], [DiskState.FREE])
        self.assertEqual(estate.machines, ())

    def test_where_the_volumes_cant_be_read_the_vms_stay(self) -> None:
        """A VM names its own volumes."""
        account = Account([vm()], [data()], failing=["volumes"])
        self.assertEqual(self.unread(account), ((f"AWS's volumes in {EU} not read: access denied",), ()))
        self.assertEqual([machine.id for machine in self.estate(account).machines], ["i-01"])

    def test_where_the_types_cant_be_read_both_stay(self) -> None:
        """Nothing that a type says is known of them."""
        account = Account([vm()], [data("vol-data-01", on())], failing=["types"])
        text = (f"AWS's instance types in {EU} not read: access denied",)
        self.assertEqual(self.unread(account), (text, text))
        estate = self.estate(account)
        self.assertEqual((len(estate.disks), len(estate.machines)), (1, 1))

    def test_where_the_groups_cant_be_read_they_are_named(self) -> None:
        """Their VMs stay."""
        account = Account([vm(tags={GROUP_TAG: "web"})], failing=["groups"])
        self.assertEqual(self.unread(account), ((), (f"AWS's Auto Scaling groups in {EU} not read: access denied",)))

    def test_where_the_clusters_cant_be_read_the_vms_that_may_be_nodes_are_left_out_by_number(self) -> None:
        """The others stay: EKS's own tag, or no cluster's, says what they are."""
        rows = [vm(1), vm(2, tags=NODE), vm(3, tags=SELF_MANAGED), vm(4, tags=SELF_MANAGED)]
        account = Account(rows, failing=["clusters"])
        text = f"2 VMs in {EU} not counted: could not tell EKS nodes apart: access denied"
        self.assertEqual(self.unread(account), ((), (text,)))
        self.assertEqual([machine.id for machine in self.estate(account).machines], ["i-01"])

    def test_rows_that_cant_be_read_are_left_out_by_number(self) -> None:
        """Each kind apart, by the reason."""
        odd_vms = [vm(2, InstanceType=None), vm(3, InstanceType=None)]
        account = Account([vm(), *odd_vms], [data(), data("vol-odd", Size=None)])
        disks, machines = self.unread(account)
        estate = self.estate(account)
        self.assertEqual((len(estate.disks), len(estate.machines)), (1, 1))
        self.assertEqual(disks, (f"1 disk in {EU} not counted: its record can't be read: Size is missing",))
        self.assertEqual(machines, (f"2 VMs in {EU} not counted: its record can't be read: InstanceType is missing",))

    def test_what_is_at_other_prices_is_left_out_by_number(self) -> None:
        """In a Local Zone, in a Wavelength Zone, and on an Outpost; an EKS node among them is the Kubernetes part's."""
        outpost = f"arn:aws:outposts:{EU}:{ACCOUNT}:outpost/op-01"
        zones = (f"{EU}a", f"{EU}-lim-1a", f"{EU}-wl1-dub-wlz-1", "")
        rows = [vm(n, Placement={"AvailabilityZone": zone}) for n, zone in enumerate(zones, 1)]
        rows += [vm(5, OutpostArn=outpost), vm(6, tags=NODE, OutpostArn=outpost)]
        volumes = [data(f"vol-0{n}", on(1), AvailabilityZone=zone) for n, zone in enumerate(zones, 1)]
        account = Account(rows, [*volumes, data("vol-05", on(5), OutpostArn=outpost)])
        estate = self.estate(account)
        self.assertEqual([machine.id for machine in estate.machines], ["i-01", "i-04"])
        self.assertEqual([disk.id for disk in estate.disks], ["vol-01", "vol-04"])
        reason = "in a Local or Wavelength Zone or on an Outpost, at other prices than the region's"
        self.assertEqual(estate.disks_unread, (f"3 disks in {EU} not counted: {reason}",))
        self.assertEqual(estate.machines_unread, (f"3 VMs in {EU} not counted: {reason}",))

    def test_the_types_are_read_only_where_there_are_instances(self) -> None:
        """A region of volumes alone needs none."""
        self.estate(Account(volumes=[data(State="available")]))
        self.assertEqual(self.asked, ["ec2 describe-instances", "ec2 describe-volumes"])

    def test_regions_are_read_apart(self) -> None:
        """One that can't be read leaves the other as it is; both name theirs."""
        other = [aws_failure([arg.replace(EU, US) for arg in ARGS[name]], REFUSED) for name in ("instances", "volumes")]
        calls = [*Account([vm()], [data(State="available")]).calls, *other]
        estate = self.read(calls, US, EU)
        self.assertEqual([machine.place for machine in estate.machines], [HERE])
        self.assertEqual([disk.place for disk in estate.disks], [HERE])
        instances = f"AWS's instances in {US} not read: access denied"
        self.assertEqual(estate.disks_unread, (instances, f"AWS's volumes in {US} not read: access denied"))
        self.assertEqual(estate.machines_unread, (instances,))
