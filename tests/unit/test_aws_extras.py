"""What an EKS machine costs besides its price, at list prices worked out by hand."""

import unittest
from dataclasses import replace
from typing import Dict, List, Mapping, Optional, Sequence, Union
from unittest import mock

from tests.unit.ec2 import NO_FACTS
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
from zoorik.kubernetes.aws_extras import AutoMode, AwsExtras, EksExtras, as_gp3
from zoorik.kubernetes.collect import collect
from zoorik.kubernetes.extras import UNKNOWN_DISK, Extra
from zoorik.kubernetes.model import ClusterId, ClusterRead, Hold, Machine
from zoorik.kubernetes.placement import OS_LABEL
from zoorik.kubernetes.steps import Pipeline
from zoorik.kubernetes.steps.packed import SpareMachines
from zoorik.pricing.aws_ebs import EbsRate, ebs_monthly
from zoorik.pricing.disks import DiskPrices, DiskSpec
from zoorik.pricing.fees import AwsFees
from zoorik.pricing.machines import Capacity, System

REGION = "us-east-1"
CLUSTER = ClusterId(AWS, "account-one", REGION, "cluster-one")
APPS, BURST = "node group apps", "NodePool burst"
TYPE = "m5.xlarge"
NEW = kind("m6i.xlarge")
GONE = CommandFailed("a machine or a volume no longer exists")
DENIED = AccessDenied("access denied")
AUTO_FEES = {TYPE: 0.02568, "m6i.xlarge": 0.02304}


class Prices:
    """A DiskPrices of gp2 at $0.10 a GiB and gp3 at $0.08, with nothing above what gp3 includes.

    A gp3 volume that does all a gp2 one does costs as much as that.
    """

    def monthly(self, region: str, disk: DiskSpec) -> float:
        """Price one volume."""
        prices = {
            DiskSpec("gp2", 100, "", 300, None): 10.0,
            DiskSpec("gp2", 20, "", 100, None): 2.0,
            DiskSpec("gp3", 50, "", 3000, 125): 4.0,
            DiskSpec("gp3", 100, "", 3000, 128): 10.0,
            DiskSpec("gp3", 20, "", 3000, 128): 2.0,
            DiskSpec("standard", 100, "", None, None): 5.0,
        }
        if disk not in prices:
            raise PriceNotFound(f"no {disk.sku} list price in {region}")
        return prices[disk]


class ListPrices:
    """The list prices of gp2, and of gp3 unless it has none: $0.10 and $0.08 a GiB.

    gp3 costs $0.005 for each IOPS above 3,000, and $0.04 for each MiB/s above 125.
    """

    def __init__(self, *, gp3: bool = True) -> None:
        """Have a price for gp3, or none."""
        self._rates = {"gp2": EbsRate(0.1)}
        if gp3:
            self._rates["gp3"] = EbsRate(0.08, {0: 0.005}, 3000, 0.04, 125)

    def monthly(self, region: str, disk: DiskSpec) -> float:
        """Price one volume."""
        if disk.sku not in self._rates:
            raise PriceNotFound(f"no {disk.sku} list price in {region}")
        return ebs_monthly(self._rates[disk.sku], disk)


def nodes(count: int = 2, group: str = "apps") -> List[Node]:
    """Make the machines of a managed node group on instances i-01 and up."""
    return [node(f"eks-{n}", managed(group, "ON_DEMAND"), provider(n)) for n in range(1, count + 1)]


def instance(number: int, *volumes: str) -> Ec2Instance:
    """Make instance i-0<number> with volumes attached."""
    attached = tuple(AttachedVolume(f"/dev/sd{letter}", volume, "") for letter, volume in zip("abcd", volumes))
    return Ec2Instance(f"i-0{number}", TYPE, "running", None, None, None, "/dev/sda", attached, 1, NO_FACTS)


def volume(name: str, number: int, sku: str = "gp2", size: int = 100, own: bool = True) -> EbsVolume:
    """Make a volume attached to instance i-0<number>, deleted with it when it is its own."""
    iops = {"gp2": max(100, 3 * size), "gp3": 3000, "io1": 1000}.get(sku)
    holders = (VolumeHolder(f"i-0{number}", own),)
    mbps = 125 if sku == "gp3" else None
    return EbsVolume(name, sku, size, iops, mbps, False, "", "", "in-use", "", {}, False, holders)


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


def fees_of(found: Union[Mapping[str, float], AssessmentError]) -> mock.Mock:
    """Make a price list of EKS Auto Mode's fees by machine type, or why it can't be read."""
    fees: mock.Mock = mock.create_autospec(AwsFees, instance=True)
    fees.auto_mode.side_effect = found if isinstance(found, AssessmentError) else [found]
    return fees


def read(
    cli: mock.Mock, machines: Sequence[Node], storage: Optional[Storage] = None, prices: Optional[DiskPrices] = None
) -> EksExtras:
    """Read what a cluster's machines cost besides their price, through cli, at prices."""
    found, fees = source(machines, storage), fees_of(DENIED)
    extras = AwsExtras(cli, prices or Prices(), fees).read(CLUSTER, found, collect(CLUSTER, found).state, {})
    # Only a cluster with a machine that EKS Auto Mode runs has its fees read.
    fees.auto_mode.assert_not_called()
    return extras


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


class Gp3Test(unittest.TestCase):
    """The machines' gp2 volumes as gp3, at list prices."""

    def test_a_gp2_volume_becomes_a_gp3_one_that_does_as_much(self) -> None:
        """gp2 gives 3 IOPS a GiB, 3,000 to 16,000 with its burst, and 128 MiB/s up to 170 GiB, 250 above."""
        sizes = {8: (3000, 128), 170: (3000, 128), 171: (3000, 250), 1000: (3000, 250), 1001: (3003, 250)}
        sizes.update({5333: (15999, 250), 5334: (16000, 250), 16384: (16000, 250)})
        for size, (iops, mbps) in sizes.items():
            with self.subTest(size):
                self.assertEqual(as_gp3(size), DiskSpec("gp3", size, "", iops, mbps))

    def test_the_root_of_a_machine_costs_less_on_gp3_where_it_does(self) -> None:
        """GB x 0.10 against GB x 0.08, with 3 MiB/s more than gp3 includes up to 170 GiB, $0.12, and 125 above, $5.

        And 3,000 IOPS more at 2,000 GiB, $15: 160 + 15 + 5 = 180. At the first five sizes gp3 costs no less.
        """
        stays = {5: 0.5, 6: 0.6, 171: 17.1, 200: 20.0, 250: 25.0}
        cheaper = {7: (0.7, 0.68), 8: (0.8, 0.76), 20: (2.0, 1.72), 80: (8.0, 6.52), 100: (10.0, 8.12)}
        cheaper.update({170: (17.0, 13.72), 251: (25.1, 25.08), 500: (50.0, 45.0), 1000: (100.0, 85.0)})
        cheaper[2000] = (200.0, 180.0)
        for size, (now, on_gp3) in {**{each: (month, None) for each, month in stays.items()}, **cheaper}.items():
            with self.subTest(size):
                found = read(made_cli(volumes=[volume("vol-1", 1, size=size)]), nodes(1), prices=ListPrices())
                self.assertEqual(today(found, nodes(1)), [Extra(now, cheaper_disk=on_gp3)])
                self.assertEqual(found.new(APPS, NEW), Extra(now, cheaper_disk=on_gp3))

    def test_only_a_gp2_volume_that_costs_less_then_changes(self) -> None:
        """A root of 100 GiB gp2, $10 and 8.12 then; 5 GiB gp2, $0.50 and 0.52 then; and 50 GiB gp3, which stays.

        The gp3 one has 6,000 IOPS: 4 + 3000 x 0.005 = $19. So 10 + 0.50 + 19 = 29.50, and 8.12 + 0.50 + 19 = 27.62.
        """
        volumes = [ROOTS[0], volume("vol-2", 1, size=5), replace(volume("vol-3", 1, "gp3", 50), iops=6000)]
        cli = made_cli([instance(1, "vol-1", "vol-2", "vol-3")], volumes)
        (extra,) = today(read(cli, nodes(1), prices=ListPrices()), nodes(1))
        self.assertEqual((extra.disk, round(extra.cheaper_disk or 0.0, 2)), (29.5, 27.62))

    def test_a_volume_that_ec2_keeps_changes_in_a_new_machine_alone(self) -> None:
        """Only what goes with a machine is in its cost: a gp2 root of $10, 8.12 on gp3, which EC2 keeps."""
        found = read(made_cli(volumes=[volume("vol-1", 1, own=False)]), nodes(1), prices=ListPrices())
        self.assertEqual(today(found, nodes(1)), [Extra()])
        self.assertEqual(found.new(APPS, NEW), Extra(10.0, cheaper_disk=8.12))

    def test_a_new_machine_on_gp3_costs_what_the_dearest_of_its_pool_does_then(self) -> None:
        """Roots of 100 GiB gp2, $10 or 8.12 on gp3, and of 110 GiB gp3, $8.80: $10, then $8.80, not 8.12."""
        volumes = [ROOTS[0], volume("vol-2", 2, "gp3", 110)]
        found = read(made_cli(volumes=volumes), nodes(), prices=ListPrices())
        self.assertEqual(found.new(APPS, NEW), Extra(10.0, cheaper_disk=8.8))

    def test_gp3_with_no_list_price_leaves_the_disks_as_they_are_and_is_named(self) -> None:
        """Each gp2 root still costs $10, and the reason is given once."""
        found = read(made_cli(), nodes(), prices=ListPrices(gp3=False))
        self.assertEqual((today(found, nodes()), found.new(APPS, NEW)), ([Extra(10.0)] * 2, Extra(10.0)))
        self.assertEqual(found.notes, ("machine disks on gp3 not counted: no gp3 list price in us-east-1",))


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
        """The volume of an app isn't asked for either, nor is one of a machine outside the cluster."""
        cli = made_cli([instance(1, "vol-1", "vol-app"), instance(9, "vol-9")], ROOTS)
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


class WindowsTest(unittest.TestCase):
    """What the price of an EKS cluster's Windows machines holds, by what is charged for their EC2 instances."""

    def systems(self, cli: mock.Mock, machines: Sequence[Node]) -> Sequence[Union[System, str]]:
        """Give what the price of each machine holds."""
        found = read(cli, machines)
        return [found.system(each) for each in machines_of(machines)]

    def windows(self, operation: str) -> Ec2Instance:
        """Make instance i-01 with its root, for which an operation is charged."""
        made = instance(1, "vol-1")
        return replace(made, facts=replace(made.facts, operation=operation))

    def node(self) -> Node:
        """Make the Windows machine on i-01."""
        (made,) = nodes(1, "win")
        return replace(made, labels={**made.labels, OS_LABEL: "windows"})

    def test_windows_alone_has_a_price_and_another_licence_has_none(self) -> None:
        """RunInstances:0002 is Windows; 0800 is a licence of the customer's, 0006 SQL Server's beside it."""
        unpriced = "its licence isn't priced"
        operations = {"RunInstances:0002": System.WINDOWS, "RunInstances:0800": unpriced, "RunInstances": unpriced}
        for operation, system in {**operations, "RunInstances:0006": unpriced, "": unpriced}.items():
            with self.subTest(operation):
                self.assertEqual(self.systems(made_cli([self.windows(operation)]), [self.node()]), [system])

    def test_an_instance_the_list_hides_says_it_too(self) -> None:
        """It is read by its id; where EC2 refuses that, why isn't known."""
        cli = made_cli([], hidden_instances=[self.windows("RunInstances:0002")])
        self.assertEqual(self.systems(cli, [self.node()]), [System.WINDOWS])
        refused = "could not read its EC2 instance: a machine or a volume no longer exists"
        self.assertEqual(self.systems(made_cli([], hidden_instances=GONE), [self.node()]), [refused])

    def test_a_linux_machine_pays_for_linux(self) -> None:
        """Whatever is charged for its instance."""
        cli = made_cli([self.windows("RunInstances:0800")])
        self.assertEqual(self.systems(cli, nodes(1)), [System.LINUX])

    def test_a_machine_whose_instance_is_not_known_says_why(self) -> None:
        """EC2 doesn't list it, its node doesn't name it, or the list can't be read."""
        missing = "its EC2 instance was not found"
        self.assertEqual(self.systems(made_cli([]), [self.node()]), [missing])
        unnamed = replace(self.node(), provider_id=None)
        self.assertEqual(self.systems(made_cli(), [unnamed]), [missing])
        self.assertEqual(
            self.systems(made_cli(DENIED), [self.node()]), ["could not read its EC2 instance: access denied"]
        )


class HoldTest(unittest.TestCase):
    """What sets a machine apart from one that is charged for while it runs, at its type's price."""

    def holds(self, cli: mock.Mock, machines: Sequence[Node]) -> List[Optional[Hold]]:
        """Give it for each of a cluster's machines, read through cli."""
        found = read(cli, machines)
        return [found.hold(each) for each in machines_of(machines)]

    def test_the_instance_says_it(self) -> None:
        """Its capacity is reserved, its host is dedicated, or its hardware is: with a reservation, as a host."""
        facts = (
            NO_FACTS,
            replace(NO_FACTS, tenancy="default", reservation=""),
            replace(NO_FACTS, tenancy="default", reservation="cr-1"),
            replace(NO_FACTS, tenancy="dedicated"),
            replace(NO_FACTS, tenancy="dedicated", reservation="cr-1"),
            replace(NO_FACTS, tenancy="host", reservation="cr-1"),
        )
        instances = [replace(instance(number), facts=each) for number, each in enumerate(facts, 1)]
        expected = [None, None, Hold.RESERVATION, Hold.TENANCY, Hold.HOST, Hold.HOST]
        self.assertEqual(self.holds(made_cli(instances), nodes(6)), expected)

    def test_an_instance_the_list_hides_says_it_too(self) -> None:
        """I-02 is read by its id; where EC2 refuses that, it isn't known."""
        reserved = replace(INSTANCES[1], facts=replace(NO_FACTS, reservation="cr-1"))
        cli = made_cli(INSTANCES[:1], hidden_instances=[reserved])
        self.assertEqual(self.holds(cli, nodes()), [None, Hold.RESERVATION])
        cli.instances_by_id.assert_called_once_with(REGION, ["i-02"])
        self.assertEqual(self.holds(made_cli(INSTANCES[:1], hidden_instances=GONE), nodes()), [None, Hold.UNKNOWN])

    def test_a_machine_whose_instance_isnt_known_may_be_held(self) -> None:
        """The list is refused, has no such instance, or the node names none; its volumes have nothing to do with it."""
        self.assertEqual(self.holds(made_cli(instances=DENIED), nodes()), [Hold.UNKNOWN] * 2)
        unnamed = node("eks-9", managed("apps", "ON_DEMAND"))
        self.assertEqual(self.holds(made_cli(INSTANCES[:1]), [*nodes(), unnamed]), [None, Hold.UNKNOWN, Hold.UNKNOWN])
        self.assertEqual(self.holds(made_cli(volumes=DENIED), nodes()), [None, None])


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
        self.assertEqual(read(cli, unpriced), EksExtras((), AutoMode(frozenset(), {}, {"eks-1": 4}), {}, {}, {}, {}))
        cli.instances.assert_not_called()
        cli.volumes.assert_not_called()


class AutoModeTest(unittest.TestCase):
    """EKS Auto Mode's fee by machine type, with a root of 100 GiB gp2, $10, on each machine."""

    def nodes(self) -> List[Node]:
        """Make a machine of a managed node group, and one of NodePool burst that EKS Auto Mode runs."""
        labels = {**karpenter("burst", "on-demand"), "eks.amazonaws.com/compute-type": "auto"}
        return [nodes(1)[0], node("eks-2", labels, provider(2))]

    def read(self, fees: Union[Mapping[str, float], AssessmentError]) -> EksExtras:
        """Read what the two machines cost besides their price."""
        found = source(self.nodes())
        extras = AwsExtras(made_cli(), Prices(), fees_of(fees))
        return extras.read(CLUSTER, found, collect(CLUSTER, found).state, {})

    def test_a_machine_it_runs_has_its_types_fee_and_so_has_a_new_one_of_its_pool(self) -> None:
        """$0.02568 an hour on the m5.xlarge it runs, $0.02304 on a new m6i.xlarge there, and none in the node group."""
        found = self.read(AUTO_FEES)
        self.assertEqual(today(found, self.nodes()), [Extra(10.0), Extra(10.0, 0.02568)])
        self.assertEqual((found.new(APPS, NEW), found.new(BURST, NEW)), (Extra(10.0), Extra(10.0, 0.02304)))
        self.assertEqual(found.notes, ())

    def test_a_machine_of_its_pool_that_it_does_not_run_pays_no_fee(self) -> None:
        """Only the node's own label says who runs it."""
        (_, run), found = self.nodes(), self.read(AUTO_FEES)
        other = replace(run, labels=karpenter("burst", "on-demand"))
        self.assertEqual(today(found, [run, other]), [Extra(10.0, 0.02568), Extra(10.0)])

    def test_a_type_it_has_no_fee_for_is_not_one_it_runs(self) -> None:
        """So none is made in its pool, and the node group may have one."""
        found = self.read(AUTO_FEES)
        other = kind("m5zn.xlarge")
        self.assertEqual((found.new(APPS, other), found.new(BURST, other)), (Extra(10.0), None))

    def test_a_machine_whose_type_has_no_fee_has_its_vcpus_uncounted(self) -> None:
        """Its 4, so one that a step removed comes back only where others of its vCPUs went."""
        found = self.read({"m6i.xlarge": 0.02304})
        self.assertEqual(today(found, self.nodes()), [Extra(10.0), Extra(10.0, uncounted=(0, 4))])

    def test_fees_that_can_not_be_read_keep_the_types_of_its_machines_and_are_named(self) -> None:
        """Its machine's fee counts $0 and its 4 vCPUs are uncounted; its pool gets no type, and the node group may."""
        found = self.read(DENIED)
        self.assertEqual(today(found, self.nodes()), [Extra(10.0), Extra(10.0, uncounted=(0, 4))])
        self.assertEqual((found.new(APPS, NEW), found.new(BURST, NEW)), (Extra(10.0), None))
        self.assertEqual(found.notes, ("EKS Auto Mode fees not known: access denied",))


class StepTest(unittest.TestCase):
    """Step 2 with a machine's own volumes, on two machines of $0.096 an hour whose pods fit one."""

    def saved(self, own: bool) -> List[int]:
        """Give what the cluster costs before and after step 2, each root deleted with its machine or kept."""
        roots = [volume(f"vol-{n}", n, own=own) for n in (1, 2)]
        found = source(nodes())
        before = collect(CLUSTER, found).state
        extras = AwsExtras(made_cli(volumes=roots), Prices(), fees_of(DENIED)).read(CLUSTER, found, before, {})
        prices: Dict[str, float] = {"regular": 0.096, "spot": 0.04}
        keys = {(AWS, REGION, TYPE, Capacity(capacity), System.LINUX): price for capacity, price in prices.items()}
        _, (step,) = Pipeline([SpareMachines()]).run(rated(CLUSTER, before, keys, extras))
        return [step.before, step.after]

    def test_a_machine_that_goes_takes_its_root_with_it(self) -> None:
        """70.08 and 10 each: 160.16 to 80.08, a saving of $80. A root that EC2 keeps isn't counted: 140.16 to 70.08."""
        self.assertEqual(self.saved(own=True), [160, 80])
        self.assertEqual(self.saved(own=False), [140, 70])
