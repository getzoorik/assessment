"""What an EKS machine costs besides its price: its own volumes, at US East's list prices worked out by hand."""

import unittest
from dataclasses import replace
from typing import Dict, List, Mapping, Optional, Sequence, Union
from unittest import mock

from tests.unit.fleet import api_pod
from tests.unit.test_cheaper_types import kind
from tests.unit.test_collect import karpenter, managed, node, provider, snapshot
from zoorik.cloud.aws import AttachedVolume, AwsCli, EbsVolume, Ec2Instance, VolumeHolder
from zoorik.cloud.fields import Listed
from zoorik.cloud.keys import AWS
from zoorik.errors import AccessDenied, AssessmentError, CommandFailed, PriceNotFound
from zoorik.kubectl.api import Storage
from zoorik.kubectl.objects import Node, PersistentVolume
from zoorik.kubernetes.assessment import rated
from zoorik.kubernetes.aws_extras import AwsExtras, EksExtras
from zoorik.kubernetes.collect import collect
from zoorik.kubernetes.extras import UNKNOWN_DISK, Extra
from zoorik.kubernetes.model import ClusterId, ClusterRead, Machine
from zoorik.kubernetes.steps import Pipeline
from zoorik.kubernetes.steps.packed import SpareMachines
from zoorik.pricing.disks import DiskSpec
from zoorik.pricing.machines import Capacity

REGION = "us-east-1"
CLUSTER = ClusterId(AWS, "account-one", REGION, "cluster-one")
APPS, BURST = "node group apps", "NodePool burst"
TYPE = "m5.xlarge"
NEW = kind("m6i.xlarge")
GONE = CommandFailed("a machine or a volume no longer exists")
DENIED = AccessDenied("access denied")


class Prices:
    """A DiskPrices of gp2 at $0.10 a GiB and gp3 at $0.08, with nothing above what gp3 includes."""

    def monthly(self, region: str, disk: DiskSpec) -> float:
        """Price one volume."""
        prices = {
            DiskSpec("gp2", 100, "", 300, None): 10.0,
            DiskSpec("gp2", 20, "", 100, None): 2.0,
            DiskSpec("gp3", 50, "", 3000, 125): 4.0,
            DiskSpec("standard", 100, "", None, None): 5.0,
        }
        if disk not in prices:
            raise PriceNotFound(f"no {disk.sku} list price in {region}")
        return prices[disk]


def nodes(count: int = 2, group: str = "apps") -> List[Node]:
    """Make the machines of a managed node group on instances i-01 and up."""
    return [node(f"eks-{n}", managed(group, "ON_DEMAND"), provider(n)) for n in range(1, count + 1)]


def instance(number: int, *volumes: str) -> Ec2Instance:
    """Make instance i-0<number> with volumes attached."""
    attached = tuple(AttachedVolume(f"/dev/sd{letter}", volume) for letter, volume in zip("abcd", volumes))
    return Ec2Instance(f"i-0{number}", TYPE, "running", None, None, None, "/dev/sda", attached, 1)


def volume(name: str, number: int, sku: str = "gp2", size: int = 100, own: bool = True) -> EbsVolume:
    """Make a volume attached to instance i-0<number>, deleted with it when it is its own."""
    iops = {"gp2": max(100, 3 * size), "gp3": 3000, "io1": 1000}.get(sku)
    holders = (VolumeHolder(f"i-0{number}", own),)
    return EbsVolume(name, sku, size, iops, 125 if sku == "gp3" else None, False, holders)


ROOTS = [volume(f"vol-{n}", n) for n in (1, 2)]
INSTANCES = [instance(n, f"vol-{n}") for n in (1, 2)]


def listed(found: Union[Sequence[Ec2Instance], Sequence[EbsVolume], AssessmentError]) -> Mapping[str, object]:
    """Answer a region's list with found, or with why it can't be read."""
    return {"side_effect": found} if isinstance(found, AssessmentError) else {"return_value": Listed(tuple(found), ())}


def made_cli(
    instances: Union[Sequence[Ec2Instance], AssessmentError] = tuple(INSTANCES),
    volumes: Union[Sequence[EbsVolume], AssessmentError] = tuple(ROOTS),
    hidden_instances: Union[Sequence[Ec2Instance], AssessmentError] = (),
    hidden_volumes: Union[Sequence[EbsVolume], AssessmentError] = (),
) -> mock.Mock:
    """Make an AwsCli of a region's instances and volumes, and those its lists hide: each, or why it can't be read."""
    cli: mock.Mock = mock.create_autospec(AwsCli, instance=True)
    cli.instances.configure_mock(**listed(instances))
    cli.volumes.configure_mock(**listed(volumes))
    for read, hidden in ((cli.instances_by_id, hidden_instances), (cli.volumes_by_id, hidden_volumes)):
        read.side_effect = hidden if isinstance(hidden, AssessmentError) else [list(hidden)]
    return cli


def claimed(*handles: str) -> Storage:
    """Make a cluster's storage whose PersistentVolumes are EBS volumes of these ids."""
    driver = "ebs.csi.aws.com"
    volumes = tuple(PersistentVolume(f"pv-{handle}", driver, None, None, False, handle) for handle in handles)
    return Storage((), volumes, (), None)


def source(machines: Sequence[Node], storage: Optional[Storage] = None) -> ClusterRead:
    """Make what the run read of a cluster of machines, with a pod on each and its volumes."""
    pods = [replace(api_pod(f"p{n}"), node=each.name) for n, each in enumerate(machines)]
    return ClusterRead(snapshot(machines, pods, storage=storage or claimed()), {})


def read(cli: mock.Mock, machines: Sequence[Node], storage: Optional[Storage] = None) -> EksExtras:
    """Read what a cluster's machines cost besides their price, through cli."""
    found = source(machines, storage)
    return AwsExtras(cli, Prices()).read(CLUSTER, found, collect(CLUSTER, found).state, {})


def machines_of(machines: Sequence[Node]) -> Sequence[Machine]:
    """Give the machines of a cluster as collected."""
    return collect(CLUSTER, source(machines)).state.machines


def today(extras: EksExtras, machines: Sequence[Node]) -> List[Extra]:
    """Give what each machine costs besides its price."""
    return [extras.machine(each) for each in machines_of(machines)]


class OwnVolumesTest(unittest.TestCase):
    """A machine's own volumes: gp2 at $0.10 a GiB, gp3 at $0.08."""

    def test_they_go_with_the_machine_and_a_new_one_has_as_much(self) -> None:
        """A root of 100 GiB gp2, $10, on each machine, and nothing uncounted."""
        found = read(made_cli(), nodes())
        self.assertEqual(today(found, nodes()), [Extra(10.0), Extra(10.0)])
        self.assertEqual((found.new(APPS, NEW), found.notes), (Extra(10.0), ()))

    def test_one_that_ec2_keeps_is_no_saving_and_a_new_machine_has_it(self) -> None:
        """A root deleted with the machine, $10, and a data volume that isn't, gp3 50 GiB $4: $10 goes, $14 comes."""
        instances = [instance(1, "vol-1", "vol-data")]
        volumes = [ROOTS[0], volume("vol-data", 1, "gp3", 50, own=False)]
        found = read(made_cli(instances, volumes), nodes(1))
        self.assertEqual(today(found, nodes(1)), [Extra(10.0)])
        self.assertEqual(found.new(APPS, NEW), Extra(14.0))

    def test_an_apps_volume_is_not_the_machines(self) -> None:
        """A PersistentVolume's volume goes on with its app, though this one would be deleted with the machine."""
        instances = [instance(1, "vol-1", "vol-app")]
        volumes = [ROOTS[0], volume("vol-app", 1, "gp3", 50)]
        found = read(made_cli(instances, volumes), nodes(1), claimed("vol-app"))
        self.assertEqual((today(found, nodes(1)), found.new(APPS, NEW)), ([Extra(10.0)], Extra(10.0)))

    def test_a_volume_of_several_machines_goes_with_none(self) -> None:
        """Deleted with its last machine, so one machine's going doesn't delete it: $2 of gp2 20 GiB goes, $12 comes."""
        shared = replace(ROOTS[0], holders=(VolumeHolder("i-01", True), VolumeHolder("i-02", True)))
        instances = [instance(1, "vol-root", "vol-1")]
        found = read(made_cli(instances, [volume("vol-root", 1, size=20), shared]), nodes(1))
        self.assertEqual((today(found, nodes(1)), found.new(APPS, NEW)), ([Extra(2.0)], Extra(12.0)))

    def test_a_new_machine_has_the_dearest_of_its_pools(self) -> None:
        """One root of 20 GiB, $2, and one of 100 GiB, $10, in apps: $10. Another pool's, $2."""
        machines = [*nodes(2), node("other", karpenter("burst", "on-demand"), provider(3))]
        instances = [*INSTANCES, instance(3, "vol-3")]
        found = read(
            made_cli(instances, [ROOTS[0], volume("vol-2", 2, size=20), volume("vol-3", 3, size=20)]), machines
        )
        self.assertEqual(today(found, machines), [Extra(10.0), Extra(2.0), Extra(2.0)])
        self.assertEqual(found.new(APPS, NEW), Extra(10.0))
        self.assertEqual(found.new(BURST, NEW), Extra(2.0))


class HiddenTest(unittest.TestCase):
    """The machines and volumes that EC2's lists hide, such as EKS Auto Mode's, are asked for by their ids."""

    def test_they_are_read_by_their_ids(self) -> None:
        """The region's lists have i-01 and vol-1: i-02 is asked for, then vol-2, which is its root."""
        cli = made_cli(INSTANCES[:1], ROOTS[:1], INSTANCES[1:], ROOTS[1:])
        found = read(cli, nodes())
        self.assertEqual((today(found, nodes()), found.notes), ([Extra(10.0), Extra(10.0)], ()))
        cli.instances_by_id.assert_called_once_with(REGION, ["i-02"])
        cli.volumes_by_id.assert_called_once_with(REGION, ["vol-2"])

    def test_nothing_is_asked_for_by_id_when_the_lists_have_it_all(self) -> None:
        """The volume of an app isn't asked for either."""
        cli = made_cli([instance(1, "vol-1", "vol-app")], ROOTS)
        read(cli, nodes(1), claimed("vol-app"))
        cli.instances_by_id.assert_not_called()
        cli.volumes_by_id.assert_not_called()

    def test_a_machine_that_has_just_gone_leaves_only_the_hidden_ones_unknown(self) -> None:
        """EC2 refuses the whole call that names it: i-02 has no known disk, and i-01 of the same pool has."""
        found = read(made_cli(INSTANCES[:1], hidden_instances=GONE), nodes())
        self.assertEqual(today(found, nodes()), [Extra(10.0), Extra()])
        self.assertEqual(found.notes, ("machine disks not readable: a machine or a volume no longer exists",))

    def test_a_volume_that_has_just_gone_leaves_only_the_hidden_ones_unknown(self) -> None:
        """The same for the volumes."""
        found = read(made_cli(volumes=ROOTS[:1], hidden_volumes=GONE), nodes())
        self.assertEqual(today(found, nodes()), [Extra(10.0), Extra()])
        self.assertEqual(found.notes, ("machine disks not readable: a machine or a volume no longer exists",))


class UnknownTest(unittest.TestCase):
    """A machine whose own volumes, or their cost, the run doesn't know."""

    def test_refused_lists_leave_every_machine_unknown_and_are_named(self) -> None:
        """Instances refused, or volumes: each machine has one disk uncounted, and so has a new one."""
        for cli in (made_cli(instances=DENIED), made_cli(volumes=DENIED)):
            with self.subTest():
                found = read(cli, nodes())
                self.assertEqual(today(found, nodes()), [Extra(uncounted=UNKNOWN_DISK)] * 2)
                self.assertEqual(found.new(APPS, NEW), Extra(uncounted=UNKNOWN_DISK))
                self.assertEqual(found.notes, ("machine disks not readable: access denied",))

    def test_a_machine_with_no_answer_or_no_volume_is_unknown(self) -> None:
        """i-01 isn't in any answer, i-02 has gone and has no volume any more, i-03's isn't in any answer."""
        instances = [instance(2), instance(3, "vol-3")]
        found = read(made_cli(instances), nodes(3))
        self.assertEqual(today(found, nodes(3)), [Extra(uncounted=UNKNOWN_DISK)] * 3)
        self.assertEqual(found.notes, ("machine disks not known for 3 machines",))

    def test_a_machine_with_a_volume_that_is_not_known_is_unknown(self) -> None:
        """Its root is known, and what else is attached to it isn't, so a new machine may cost more than the root."""
        found = read(made_cli([instance(1, "vol-1", "vol-data")]), nodes(1))
        self.assertEqual(found.new(APPS, NEW), Extra(uncounted=UNKNOWN_DISK))

    def test_a_machine_with_no_provider_id_is_unknown(self) -> None:
        """Beside one that is known, it counts nothing; the pool is known, and EC2 is asked for no empty id."""
        machines = [nodes(1)[0], node("eks-9", managed("apps", "ON_DEMAND"))]
        cli = made_cli()
        found = read(cli, machines)
        cli.instances_by_id.assert_not_called()
        self.assertEqual((today(found, machines), found.new(APPS, NEW)), ([Extra(10.0), Extra()], Extra(10.0)))
        self.assertEqual(found.notes, ("machine disks not known for 1 machine",))

    def test_a_magnetic_volume_is_unknown(self) -> None:
        """It costs something for each request too, which the run can't know."""
        found = read(made_cli(volumes=[volume("vol-1", 1, "standard")]), nodes(1))
        self.assertEqual(today(found, nodes(1)), [Extra(uncounted=UNKNOWN_DISK)])
        self.assertEqual(found.notes, ("machine disks not known for 1 machine",))

    def test_a_volume_with_no_list_price_is_named(self) -> None:
        """Both machines have an io1 root: named once, and each has one disk uncounted."""
        found = read(made_cli(volumes=[volume(f"vol-{n}", n, "io1") for n in (1, 2)]), nodes())
        self.assertEqual(today(found, nodes()), [Extra(uncounted=UNKNOWN_DISK)] * 2)
        self.assertEqual(found.notes, ("machine disks not priced: no io1 list price in us-east-1",))

    def test_a_cluster_with_no_machine_that_may_have_a_price_reads_nothing(self) -> None:
        """A node that doesn't say how it is bought has no price, so its volumes don't count."""
        cli = made_cli()
        unpriced = [node("eks-1", karpenter("burst", None), provider(1))]
        self.assertEqual(read(cli, unpriced), EksExtras((), {}, {}))
        cli.instances.assert_not_called()
        cli.volumes.assert_not_called()


class StepTest(unittest.TestCase):
    """Step 2 with a machine's own volumes, on two machines of $0.096 an hour whose pods fit one."""

    def saved(self, own: bool) -> List[int]:
        """Give what the cluster costs before and after step 2, each root deleted with its machine or kept."""
        roots = [volume(f"vol-{n}", n, own=own) for n in (1, 2)]
        found = source(nodes())
        before = collect(CLUSTER, found).state
        extras = AwsExtras(made_cli(volumes=roots), Prices()).read(CLUSTER, found, before, {})
        prices: Dict[str, float] = {"regular": 0.096, "spot": 0.04}
        keys = {(AWS, REGION, TYPE, Capacity(capacity)): price for capacity, price in prices.items()}
        _, (step,) = Pipeline([SpareMachines()]).run(rated(CLUSTER, before, keys, extras))
        return [step.before, step.after]

    def test_a_machine_that_goes_takes_its_root_with_it(self) -> None:
        """70.08 and 10 each: 160.16 to 80.08, a saving of $80. A root that EC2 keeps isn't counted: 140.16 to 70.08."""
        self.assertEqual(self.saved(own=True), [160, 80])
        self.assertEqual(self.saved(own=False), [140, 70])
