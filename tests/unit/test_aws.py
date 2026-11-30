"""AWS through aws."""

import json
import os
from dataclasses import replace
from datetime import datetime, timezone
from typing import Dict, List, Sequence, Tuple

from tests.replay.recording import Call
from tests.unit.clis import CloudTestCase, answer, aws, failing
from zoorik.cloud.aws import (
    EC2_PRICES,
    INSTANCE_TYPES_TIMEOUT,
    METRIC_SUMS,
    PRICE_LIST_TIMEOUT,
    REQUEST_METRICS,
    AppBalancer,
    AppListener,
    AttachedVolume,
    AwsCli,
    AwsScope,
    Datapoint,
    EbsVolume,
    Ec2Instance,
    EksCluster,
    InboundRule,
    Invocation,
    ListenerAction,
    ListenerRule,
    PriceDimension,
    RuleCondition,
    SecurityGroup,
    SpotPrice,
)
from zoorik.cloud.cli import Window, kubeconfig_file
from zoorik.cloud.fields import Listed
from zoorik.cloud.started import StartedCommands
from zoorik.errors import AccessDenied, NotSignedIn, UnexpectedResponse

SIGNED_OUT = 'Unable to locate credentials. You can configure credentials by running "aws configure".'
IDENTITY = aws("sts", "get-caller-identity", "--region", "us-east-1")
REGIONS = aws("ec2", "describe-regions", "--query", "Regions[].RegionName", "--region", "us-east-1")
INSTANCE_TYPES = aws("ec2", "describe-instance-types", "--region", "eu-west-1")
OFFERINGS = aws(
    "ec2",
    "describe-instance-type-offerings",
    "--location-type",
    "availability-zone",
    "--region",
    "eu-west-1",
)
NETWORK: Dict[str, object] = {
    "MaximumNetworkInterfaces": 2,
    "Ipv4AddressesPerInterface": 2,
    "DefaultNetworkCardIndex": 0,
    "NetworkCards": [{"NetworkCardIndex": 0, "MaximumNetworkInterfaces": 2}],
}
INSTANCES = aws(
    "ec2",
    "describe-instances",
    "--filters",
    "Name=instance-state-name,Values=pending,running,stopping,stopped",
    "--region",
    "eu-west-1",
)


def instance(instance_id: str, **changes: object) -> Dict[str, object]:
    """Make one instance of aws ec2 describe-instances, with changes."""
    record: Dict[str, object] = {
        "InstanceId": instance_id,
        "InstanceType": "m5.large",
        "State": {"Code": 16, "Name": "running"},
        "RootDeviceName": "/dev/xvda",
        "BlockDeviceMappings": [
            {"DeviceName": "/dev/xvda", "Ebs": {"VolumeId": "vol-root"}},
            {"DeviceName": "/dev/sdf", "Ebs": {"VolumeId": "vol-data"}},
        ],
        "NetworkInterfaces": [{"NetworkInterfaceId": "eni-one"}],
    }
    record.update(changes)
    return record


def instance_type(name: str) -> Dict[str, object]:
    """Make one type of aws ec2 describe-instance-types, with what AWS gives for every type."""
    return {
        "InstanceType": name,
        "VCpuInfo": {"DefaultVCpus": 2},
        "MemoryInfo": {"SizeInMiB": 8192},
        "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]},
        "BurstablePerformanceSupported": False,
        "EbsInfo": {"NvmeSupport": "required"},
        "NetworkInfo": NETWORK,
    }


def price_item(attributes: Dict[str, str], dimensions: List[Dict[str, object]]) -> str:
    """Make one PriceList entry, a product with on-demand prices, as the text the Price List gives."""
    term = {
        "priceDimensions": {f"dimension-{index}": dimension for index, dimension in enumerate(dimensions)},
        "sku": "product-one",
    }
    return json.dumps({"product": {"attributes": attributes}, "terms": {"OnDemand": {"term-one": term}}})


class ScopeTest(CloudTestCase):
    """The account scope."""

    def test_signed_out_is_named_as_the_run_prints_it(self) -> None:
        """An aws with no credentials fails the scope as NotSignedIn, which the run prints as its AWS line."""
        host, _ = self.host([failing(IDENTITY, SIGNED_OUT)])
        with self.assertRaises(NotSignedIn) as raised:
            AwsCli(host, StartedCommands()).scope()
        self.assertEqual(f"AWS: {raised.exception}", "AWS: no AWS credentials; run aws configure or aws sso login")

    def test_every_enabled_region_is_read_and_account_calls_go_to_us_east_1(self) -> None:
        """The account and its regions come from us-east-1, whatever region the environment names."""
        host, runner = self.host(
            [answer(IDENTITY, {"Account": "account-one"}), answer(REGIONS, ["eu-west-1", "ap-south-1", "us-east-1"])]
        )
        scope = AwsCli(host, StartedCommands()).scope()
        self.assertEqual(scope, AwsScope("account-one", ("ap-south-1", "eu-west-1", "us-east-1")))
        self.assertEqual(runner.argvs, [IDENTITY, REGIONS])

    def test_a_region_list_failure_is_named_and_not_narrowed(self) -> None:
        """A region list that can't be read fails the scope, named; no region is read in its place."""
        denied = "An error occurred (UnauthorizedOperation) when calling the DescribeRegions operation"
        host, runner = self.host([answer(IDENTITY, {"Account": "account-one"}), failing(REGIONS, denied)])
        with self.assertRaisesRegex(AccessDenied, r"^could not list the account's regions: access denied$"):
            AwsCli(host, StartedCommands()).scope()
        self.assertEqual(len(runner.runs), 2)


class EksTest(CloudTestCase):
    """EKS clusters."""

    def cluster(self, record: Dict[str, object]) -> EksCluster:
        """Read cluster-one of eu-west-1, whose record is record."""
        described = aws("eks", "describe-cluster", "--name", "cluster-one", "--region", "eu-west-1")
        host, _ = self.host([answer(described, {"cluster": record})])
        return AwsCli(host, StartedCommands()).cluster("eu-west-1", "cluster-one")

    def test_cluster_names_are_read_once_per_region(self) -> None:
        """A region's clusters are listed once, sorted, however many times they are asked for."""
        host, runner = self.host(
            [answer(aws("eks", "list-clusters", "--region", "eu-west-1"), {"clusters": ["two", "one"]})]
        )
        cli = AwsCli(host, StartedCommands())
        self.assertEqual(cli.cluster_names("eu-west-1"), ("one", "two"))
        self.assertEqual(cli.cluster_names("eu-west-1"), ("one", "two"))
        self.assertEqual(len(runner.runs), 1)

    def test_a_cluster_record_is_read(self) -> None:
        """The cluster's status and whether its API server answers from the internet come from its record."""
        record: Dict[str, object] = {
            "name": "cluster-one",
            "status": "ACTIVE",
            "version": "1.31",
            "resourcesVpcConfig": {"endpointPublicAccess": False, "endpointPrivateAccess": True},
        }
        self.assertEqual(self.cluster(record), EksCluster("eu-west-1", "cluster-one", "ACTIVE", public_endpoint=False))

    def test_a_cluster_whose_record_says_nothing_of_its_endpoint_is_read(self) -> None:
        """Nothing, or network settings that leave it out, say neither public nor private."""
        records: Sequence[Dict[str, object]] = ({}, {"resourcesVpcConfig": {}})
        for network in records:
            with self.subTest(network):
                found = self.cluster({"status": "ACTIVE", **network})
                self.assertEqual(found, EksCluster("eu-west-1", "cluster-one", "ACTIVE", public_endpoint=None))

    def test_a_cluster_record_without_its_status_is_unexpected(self) -> None:
        """The run can't tell whether the cluster can be read."""
        with self.assertRaisesRegex(UnexpectedResponse, r"cluster\.status is missing"):
            self.cluster({"name": "cluster-one", "version": "1.31"})

    def test_the_kubeconfig_goes_to_the_clusters_own_file(self) -> None:
        """update-kubeconfig writes the cluster's kubeconfig in the temporary folder."""
        path = kubeconfig_file(self.temp_root, ("eks", "eu-west-1", "cluster-one"))
        argv = aws(
            "eks",
            "update-kubeconfig",
            "--name",
            "cluster-one",
            "--kubeconfig",
            "<temp>/kube/" + os.path.basename(path),
            "--region",
            "eu-west-1",
        )
        host, _ = self.host([answer(argv, None)])
        self.assertEqual(AwsCli(host, StartedCommands()).write_kubeconfig("eu-west-1", "cluster-one"), path)


class Ec2Test(CloudTestCase):
    """EC2 instances, volumes and instance types."""

    def volumes(self, records: List[Dict[str, object]]) -> Listed[EbsVolume]:
        """Read the volumes of eu-west-1 from records."""
        listing = aws("ec2", "describe-volumes", "--region", "eu-west-1")
        host, _ = self.host([answer(listing, {"Volumes": records})])
        return AwsCli(host, StartedCommands()).volumes("eu-west-1")

    def test_instances_are_read_and_an_untagged_instance_has_no_tags(self) -> None:
        """Tags, Platform and InstanceLifecycle, which AWS leaves out where they don't apply, read as None."""
        tagged = instance("i-one", Tags=[{"Key": "Name", "Value": "web"}], Platform="windows", InstanceLifecycle="spot")
        reservations = {"Reservations": [{"Instances": [tagged]}, {"Instances": [instance("i-two")]}]}
        host, _ = self.host([answer(INSTANCES, reservations)])
        found = AwsCli(host, StartedCommands()).instances("eu-west-1")
        self.assertEqual(found.unreadable, ())
        first, second = found.read
        self.assertEqual((first.tags, first.platform, first.lifecycle), ({"Name": "web"}, "windows", "spot"))
        self.assertEqual(
            second,
            Ec2Instance(
                id="i-two",
                instance_type="m5.large",
                state="running",
                platform=None,
                tags=None,
                lifecycle=None,
                root_device="/dev/xvda",
                volumes=(AttachedVolume("/dev/xvda", "vol-root"), AttachedVolume("/dev/sdf", "vol-data")),
                interfaces=1,
            ),
        )

    def test_instances_are_read_once_per_region(self) -> None:
        """Both parts ask for a region's instances, and the region is read once."""
        host, runner = self.host([answer(INSTANCES, {"Reservations": [{"Instances": [instance("i-one")]}]})])
        cli = AwsCli(host, StartedCommands())
        self.assertEqual(cli.instances("eu-west-1"), cli.instances("eu-west-1"))
        self.assertEqual(len(runner.runs), 1)

    def test_what_an_instance_leaves_out_is_read_as_none(self) -> None:
        """A root device it doesn't name, a tag with no value, and a mapping of no EBS volume; or no mappings at all."""
        mappings = [
            {"DeviceName": "/dev/xvda", "Ebs": {"VolumeId": "vol-root"}},
            {"DeviceName": "/dev/sdb", "VirtualName": "ephemeral0"},
            {"DeviceName": "/dev/sdc", "Ebs": {"Status": "attaching"}},
        ]
        odd = instance("i-one", RootDeviceName=None, Tags=[{"Key": "Name"}], BlockDeviceMappings=mappings)
        bare = instance("i-two", BlockDeviceMappings=None)
        host, _ = self.host([answer(INSTANCES, {"Reservations": [{"Instances": [odd, bare]}]})])
        first, second = AwsCli(host, StartedCommands()).instances("eu-west-1").read
        self.assertEqual((first.root_device, first.tags), (None, {"Name": ""}))
        self.assertEqual((first.volumes, second.volumes), ((AttachedVolume("/dev/xvda", "vol-root"),), ()))

    def test_an_instance_that_cannot_be_read_leaves_out_only_itself(self) -> None:
        """So does a reservation without its instances: the first and the third of three instances are read."""
        odd = instance("i-two", NetworkInterfaces=None)
        reservations = [{"Instances": [instance("i-one"), odd]}, {}, {"Instances": [instance("i-three")]}]
        host, _ = self.host([answer(INSTANCES, {"Reservations": reservations})])
        found = AwsCli(host, StartedCommands()).instances("eu-west-1")
        self.assertEqual([each.id for each in found.read], ["i-one", "i-three"])
        self.assertEqual(
            [(row.record.known_text("InstanceId"), row.reason) for row in found.unreadable],
            [
                ("", "its record can't be read: Instances is missing"),
                ("i-two", "its record can't be read: NetworkInterfaces is missing"),
            ],
        )

    def test_volumes_are_read(self) -> None:
        """IOPS and throughput are None where the volume type has none."""
        gp3: Dict[str, object] = {
            "VolumeId": "vol-one",
            "VolumeType": "gp3",
            "Size": 100,
            "Iops": 3000,
            "Throughput": 125,
            "MultiAttachEnabled": False,
        }
        st1: Dict[str, object] = {
            "VolumeId": "vol-two",
            "VolumeType": "st1",
            "Size": 500,
            "MultiAttachEnabled": False,
        }
        found = self.volumes([gp3, st1])
        self.assertEqual(
            found.read,
            (EbsVolume("vol-one", "gp3", 100, 3000, 125, False), EbsVolume("vol-two", "st1", 500, None, None, False)),
        )
        self.assertEqual(found.unreadable, ())

    def test_a_volume_that_cannot_be_read_leaves_out_only_itself(self) -> None:
        """The second of three doesn't say whether it is shared, so a pool can't take it as its instance's own."""
        records: List[Dict[str, object]] = [
            {"VolumeId": f"vol-{name}", "VolumeType": "gp2", "Size": 100, "MultiAttachEnabled": False}
            for name in ("one", "two", "three")
        ]
        del records[1]["MultiAttachEnabled"]
        found = self.volumes(records)
        self.assertEqual([volume.id for volume in found.read], ["vol-one", "vol-three"])
        (left_out,) = found.unreadable
        self.assertEqual(left_out.reason, "its record can't be read: MultiAttachEnabled is missing")

    def test_an_instance_type_that_cannot_be_read_leaves_out_only_itself(self) -> None:
        """One lists no default network card, and one gives no EBS limits."""
        records = [instance_type(name) for name in ("m5.large", "x9.large", "x9.xlarge", "m6i.large")]
        records[1].update(NetworkInfo={**NETWORK, "DefaultNetworkCardIndex": 1})
        del records[2]["EbsInfo"]
        host, _ = self.host([answer(INSTANCE_TYPES, {"InstanceTypes": records})])
        types = AwsCli(host, StartedCommands()).instance_types("eu-west-1")
        self.assertEqual(sorted(types), ["m5.large", "m6i.large"])

    def test_a_type_with_gpu_details_has_a_gpu(self) -> None:
        """AWS counts no whole GPU for a type that has a part of one, and lists no GPU details for a type without."""
        details: List[Dict[str, object]] = [
            {"Gpus": [{"Name": "T4", "Count": 1}]},
            {"Gpus": [{"Name": "L4", "Count": 0}]},
            {},
        ]
        records = [{**instance_type(f"g{index}.large"), "GpuInfo": info} for index, info in enumerate(details)]
        host, _ = self.host([answer(INSTANCE_TYPES, {"InstanceTypes": [*records, instance_type("m5.large")]})])
        types = AwsCli(host, StartedCommands()).instance_types("eu-west-1")
        self.assertEqual(sorted(name for name, kind in types.items() if kind.gpu), ["g0.large", "g1.large", "g2.large"])
        self.assertFalse(types["m5.large"].gpu)

    def test_an_offering_that_cannot_be_read_leaves_out_only_itself(self) -> None:
        """The type is offered in the zones its other offerings name."""
        offers = [
            {"InstanceType": "m5.large", "Location": "eu-west-1a"},
            {"InstanceType": "m5.large"},
            {"Location": "eu-west-1b"},
            {"InstanceType": "m5.large", "Location": "eu-west-1c"},
        ]
        host, _ = self.host([answer(OFFERINGS, {"InstanceTypeOfferings": offers})])
        zones = AwsCli(host, StartedCommands()).type_zones("eu-west-1")
        self.assertEqual(zones, {"m5.large": ("eu-west-1a", "eu-west-1c")})

    def test_instance_types_and_their_zones_are_read_once_per_region(self) -> None:
        """Each region's types are read once with their limits; the parts AWS gives for some types only may be None.

        A type's network interfaces are those of its default network card.
        """
        full = {
            "InstanceType": "m5d.large",
            "VCpuInfo": {"DefaultVCpus": 2},
            "MemoryInfo": {"SizeInMiB": 8192},
            "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]},
            "BurstablePerformanceSupported": False,
            "EbsInfo": {
                "MaximumEbsAttachments": 27,
                "AttachmentLimitType": "shared",
                "NvmeSupport": "required",
                "EbsOptimizedInfo": {"BaselineIops": 3600, "BaselineThroughputInMBps": 81.25},
            },
            "InstanceStorageInfo": {"Disks": [{"Count": 1, "SizeInGB": 75}], "NvmeSupport": "required"},
            "NetworkInfo": {
                "MaximumNetworkInterfaces": 6,
                "Ipv4AddressesPerInterface": 10,
                "DefaultNetworkCardIndex": 1,
                "NetworkCards": [
                    {"NetworkCardIndex": 0, "MaximumNetworkInterfaces": 4},
                    {"NetworkCardIndex": 1, "MaximumNetworkInterfaces": 3},
                ],
            },
        }
        small = {**instance_type("t3.micro"), "BurstablePerformanceSupported": True}
        offerings = {
            "InstanceTypeOfferings": [
                {"InstanceType": "m5d.large", "Location": "eu-west-1b"},
                {"InstanceType": "m5d.large", "Location": "eu-west-1a"},
                {"InstanceType": "t3.micro", "Location": "eu-west-1c"},
            ]
        }
        host, runner = self.host(
            [answer(INSTANCE_TYPES, {"InstanceTypes": [full, small]}), answer(OFFERINGS, offerings)]
        )
        cli = AwsCli(host, StartedCommands())
        types = cli.instance_types("eu-west-1")
        self.assertIs(cli.instance_types("eu-west-1"), types)
        large, micro = types["m5d.large"], types["t3.micro"]
        self.assertEqual((large.vcpus, large.memory_mib, large.architectures), (2, 8192, ("x86_64",)))
        self.assertEqual((large.max_attachments, large.attachment_limit, large.ebs_nvme), (27, "shared", "required"))
        self.assertEqual((large.baseline_iops, large.baseline_mbps, large.store_disks), (3600, 81.25, 1))
        self.assertEqual((large.store_nvme, large.max_interfaces, large.ipv4_per_interface), ("required", 3, 10))
        self.assertEqual((micro.burstable, micro.max_attachments, micro.baseline_iops), (True, None, None))
        self.assertEqual((micro.store_disks, micro.store_nvme), (0, None))
        zones = cli.type_zones("eu-west-1")
        self.assertEqual(dict(zones), {"m5d.large": ("eu-west-1a", "eu-west-1b"), "t3.micro": ("eu-west-1c",)})
        self.assertIs(cli.type_zones("eu-west-1"), zones)
        self.assertEqual([run[1] for run in runner.runs], [INSTANCE_TYPES_TIMEOUT, INSTANCE_TYPES_TIMEOUT])


class SystemsManagerTest(CloudTestCase):
    """Systems Manager Run Command."""

    def test_online_instances_are_named(self) -> None:
        """Only instances whose agent is online are listed; an entry that names none leaves out only itself."""
        argv = aws(
            "ssm",
            "describe-instance-information",
            "--filters",
            "Key=PingStatus,Values=Online",
            "Key=ResourceType,Values=EC2Instance",
            "--region",
            "eu-west-1",
        )
        listed = [{"InstanceId": "i-one"}, {"PingStatus": "Online"}, {"InstanceId": "i-two"}]
        host, _ = self.host([answer(argv, {"InstanceInformationList": listed})])
        self.assertEqual(AwsCli(host, StartedCommands()).ssm_online("eu-west-1"), frozenset({"i-one", "i-two"}))

    def test_a_sent_command_is_kept_as_started_and_read_until_it_arrives(self) -> None:
        """The command's id comes back; its invocation is None until it reaches the instance, then it is read.

        While it runs, it may give no details and no output.
        """
        parameters = json.dumps({"commands": ["echo S", "echo E"], "executionTimeout": ["120"]})
        send = aws(
            "ssm",
            "send-command",
            "--instance-ids",
            "i-one",
            "--document-name",
            "AWS-RunShellScript",
            "--comment",
            "Zoorik disk assessment: reads disk usage",
            "--timeout-seconds",
            "300",
            "--parameters",
            parameters,
            "--region",
            "eu-west-1",
        )
        invocation = aws(
            "ssm",
            "get-command-invocation",
            "--command-id",
            "command-one",
            "--instance-id",
            "i-one",
            "--region",
            "eu-west-1",
        )
        not_yet = "An error occurred (InvocationDoesNotExist) when calling the GetCommandInvocation operation"
        running = {"Status": "InProgress"}
        done = {"Status": "Failed", "StatusDetails": "ExecutionTimedOut", "StandardOutputContent": "S\nE\n"}
        host, _ = self.host(
            [
                answer(send, {"Command": {"CommandId": "command-one"}}),
                failing(invocation, not_yet),
                answer(invocation, running),
                answer(invocation, done),
            ]
        )
        started = StartedCommands()
        cli = AwsCli(host, started)
        self.assertEqual(cli.send_command("eu-west-1", "i-one", "echo S\necho E"), "command-one")
        self.assertIn("Systems Manager Run Command had already started in 1 instance", started.note())
        self.assertIsNone(cli.command_invocation("eu-west-1", "command-one", "i-one"))
        self.assertEqual(
            [cli.command_invocation("eu-west-1", "command-one", "i-one") for _ in range(2)],
            [Invocation("InProgress", "InProgress", ""), Invocation("Failed", "ExecutionTimedOut", "S\nE\n")],
        )


class MetricsAndPricesTest(CloudTestCase):
    """CloudWatch, the Price List and spot price history."""

    def test_the_maximum_of_each_hour_is_read(self) -> None:
        """Each datapoint gives its hour and its Maximum; an hour with no data may come without one."""
        argv = aws(
            "cloudwatch",
            "get-metric-statistics",
            "--namespace",
            "AWS/EBS",
            "--metric-name",
            "VolumeReadOps",
            "--dimensions",
            "Name=VolumeId,Value=vol-one",
            "--start-time",
            "2026-01-04T09:00:00Z",
            "--end-time",
            "2026-01-05T09:00:00Z",
            "--period",
            "3600",
            "--statistics",
            "Maximum",
            "--region",
            "eu-west-1",
        )
        points = [
            {"Timestamp": "2026-01-04T09:00:00Z", "Maximum": 600.0, "Unit": "Count"},
            {"Timestamp": "2026-01-04T10:00:00Z", "Unit": "Count"},
        ]
        host, _ = self.host([answer(argv, {"Datapoints": points})])
        window = Window(datetime(2026, 1, 4, 9, tzinfo=timezone.utc), datetime(2026, 1, 5, 9, tzinfo=timezone.utc))
        self.assertEqual(
            AwsCli(host, StartedCommands()).volume_maxima("eu-west-1", "vol-one", "VolumeReadOps", window),
            [Datapoint("2026-01-04T09:00:00Z", 600.0), Datapoint("2026-01-04T10:00:00Z", None)],
        )

    def test_price_products_are_parsed_with_their_on_demand_prices(self) -> None:
        """Each PriceList entry is parsed; a product with no on-demand terms has no on-demand prices."""
        filters = json.dumps(
            [
                {"Type": "TERM_MATCH", "Field": "regionCode", "Value": "eu-west-1"},
                {"Type": "TERM_MATCH", "Field": "productFamily", "Value": "Storage"},
            ]
        )
        argv = aws(
            "pricing",
            "get-products",
            "--service-code",
            "AmazonEC2",
            "--format-version",
            "aws_v1",
            "--filters",
            filters,
            "--region",
            "us-east-1",
        )
        priced = price_item(
            {"volumeApiName": "gp3"}, [{"unit": "GB-Mo", "pricePerUnit": {"USD": "0.0880000000"}, "beginRange": "0"}]
        )
        reserved_only = json.dumps({"product": {"attributes": {"volumeApiName": "io2"}}, "terms": {"Reserved": {}}})
        host, runner = self.host([answer(argv, {"PriceList": [priced, reserved_only], "FormatVersion": "aws_v1"})])
        first, second = AwsCli(host, StartedCommands()).price_products(
            EC2_PRICES, (("regionCode", "eu-west-1"), ("productFamily", "Storage"))
        )
        self.assertEqual(first.attributes, {"volumeApiName": "gp3"})
        self.assertEqual(first.on_demand, (PriceDimension(0.088, "GB-Mo"),))
        self.assertEqual(second.on_demand, ())
        self.assertEqual(runner.runs[0][1], PRICE_LIST_TIMEOUT)

    def test_price_products_are_read_for_the_service_asked(self) -> None:
        """Another service's price list is asked for by its own code."""
        filters = json.dumps([{"Type": "TERM_MATCH", "Field": "operation", "Value": "CreateOperation"}])
        listed = ("pricing", "get-products", "--service-code", "AmazonEKS", "--format-version", "aws_v1")
        argv = aws(*listed, "--filters", filters, "--region", "us-east-1")
        host, _ = self.host([answer(argv, {"PriceList": []})])
        terms = (("operation", "CreateOperation"),)
        self.assertEqual(AwsCli(host, StartedCommands()).price_products("AmazonEKS", terms), [])

    def test_a_price_list_entry_that_cannot_be_read_leaves_out_only_itself(self) -> None:
        """One is not JSON, and one has a price in no US dollars beside its price in them: it is read whole, or not."""
        filters = json.dumps([{"Type": "TERM_MATCH", "Field": "regionCode", "Value": "eu-west-1"}])
        argv = aws(
            "pricing",
            "get-products",
            "--service-code",
            "AmazonEC2",
            "--format-version",
            "aws_v1",
            "--filters",
            filters,
            "--region",
            "us-east-1",
        )
        usd: Dict[str, object] = {"unit": "GB-Mo", "pricePerUnit": {"USD": "0.08"}}
        cny: Dict[str, object] = {"unit": "GB-Mo", "pricePerUnit": {"CNY": "0.53"}}
        gp3, gp2 = (price_item({"volumeApiName": kind}, [usd]) for kind in ("gp3", "gp2"))
        items = [gp3, "{not json", price_item({"volumeApiName": "io1"}, [usd, cny]), gp2]
        host, _ = self.host([answer(argv, {"PriceList": items})])
        products = AwsCli(host, StartedCommands()).price_products(EC2_PRICES, (("regionCode", "eu-west-1"),))
        self.assertEqual([product.attributes["volumeApiName"] for product in products], ["gp3", "gp2"])

    def test_spot_prices_are_read_for_each_zone(self) -> None:
        """One read gives the region's history: each entry's machine type, zone, price and when it took effect.

        An entry that names no type leaves out only itself.
        """
        argv = aws(
            "ec2",
            "describe-spot-price-history",
            "--product-descriptions",
            "Linux/UNIX",
            "--start-time",
            "2026-01-05T09:30:00Z",
            "--region",
            "eu-west-1",
        )
        entry = {"InstanceType": "m5.large", "AvailabilityZone": "eu-west-1a", "SpotPrice": "0.035", "Timestamp": "t1"}
        nameless = {key: value for key, value in entry.items() if key != "InstanceType"}
        host, _ = self.host([answer(argv, {"SpotPriceHistory": [entry, nameless]})])
        at = datetime(2026, 1, 5, 9, 30, tzinfo=timezone.utc)
        self.assertEqual(
            AwsCli(host, StartedCommands()).spot_prices("eu-west-1", at),
            [SpotPrice("m5.large", "eu-west-1a", 0.035, "t1")],
        )

    def test_every_call_names_its_region(self) -> None:
        """No aws call takes its region from the environment or a profile."""
        host, runner = self.host(
            [
                answer(IDENTITY, {"Account": "account-one"}),
                answer(REGIONS, ["eu-west-1"]),
                answer(aws("eks", "list-clusters", "--region", "eu-west-1"), {"clusters": []}),
                answer(aws("ec2", "describe-volumes", "--region", "eu-west-1"), {"Volumes": []}),
            ]
        )
        cli = AwsCli(host, StartedCommands())
        cli.scope()
        cli.cluster_names("eu-west-1")
        cli.volumes("eu-west-1")
        for argv in runner.argvs:
            self.assertIn("--region", argv)


class LoadBalancersTest(CloudTestCase):
    """Elastic Load Balancing, and what stands around a load balancer."""

    def cli(self, *calls: Call) -> AwsCli:
        """Make an AWS that answers from calls."""
        host, _ = self.host(calls)
        return AwsCli(host, StartedCommands())

    def elb(self, *args: str) -> List[str]:
        """Give an Elastic Load Balancing command of eu-west-1."""
        return aws("elbv2", *args, "--region", "eu-west-1")

    def test_application_load_balancers_are_read(self) -> None:
        """The other kinds aren't asked about, and one that can't be read leaves out only itself."""
        record: Dict[str, object] = {
            "LoadBalancerArn": "arn-one",
            "Type": "application",
            "State": {"Code": "active"},
            "Scheme": "internal",
            "VpcId": "vpc-one",
            "IpAddressType": "ipv4",
            "AvailabilityZones": [{"ZoneName": "a", "SubnetId": "subnet-a"}, {"ZoneName": "b", "SubnetId": "subnet-b"}],
            "SecurityGroups": ["sg-one", "sg-two"],
            "CreatedTime": "2026-01-05T09:00:00.120000+00:00",
        }
        pooled = {
            **record,
            "LoadBalancerArn": "arn-two",
            "CustomerOwnedIpv4Pool": "pool-one",
            "IpamPools": {"Ipv4IpamPoolId": "pool-two"},
        }
        odd = {key: value for key, value in record.items() if key != "VpcId"}
        others = [{"LoadBalancerArn": f"arn-{kind}", "Type": kind} for kind in ("network", "gateway")]
        listing = answer(self.elb("describe-load-balancers"), {"LoadBalancers": [record, *others, odd, pooled]})
        found = self.cli(listing).app_balancers("eu-west-1")
        one = AppBalancer(
            arn="arn-one",
            state="active",
            scheme="internal",
            vpc="vpc-one",
            addresses="ipv4",
            subnets=frozenset(("subnet-a", "subnet-b")),
            security_groups=frozenset(("sg-one", "sg-two")),
            pools=(None, None),
            created="2026-01-05T09:00:00.120000+00:00",
        )
        self.assertEqual(found.read, (one, replace(one, arn="arn-two", pools=("pool-one", "pool-two"))))
        self.assertEqual([row.reason for row in found.unreadable], ["its record can't be read: VpcId is missing"])

    def test_tags_are_read_twenty_load_balancers_at_a_time(self) -> None:
        """21 load balancers take two calls; a tag may have no value, and a load balancer no tags."""
        arns = [f"arn-{index}" for index in range(21)]
        first: List[Dict[str, object]] = [{"ResourceArn": arn, "Tags": []} for arn in arns[1:20]]
        first.append({"ResourceArn": "arn-0", "Tags": [{"Key": "team", "Value": "web"}, {"Key": "kept"}]})
        second = [{"ResourceArn": "arn-20", "Tags": [{"Key": "team", "Value": "shop"}]}]
        tags = self.cli(
            answer(self.elb("describe-tags", "--resource-arns", *arns[:20]), {"TagDescriptions": first}),
            answer(self.elb("describe-tags", "--resource-arns", "arn-20"), {"TagDescriptions": second}),
        ).balancer_tags("eu-west-1", arns)
        self.assertEqual(
            (tags["arn-0"], tags["arn-1"], tags["arn-20"]), ({"team": "web", "kept": ""}, {}, {"team": "shop"})
        )

    def test_tags_that_cannot_be_read_are_not_among_them(self) -> None:
        """A load balancer with no list of tags has none; the odd ones leave out only themselves."""
        asked = self.elb("describe-tags", "--resource-arns", "arn-one", "arn-two", "arn-three")
        records = [
            {"ResourceArn": "arn-one"},
            {"ResourceArn": "arn-two", "Tags": [{"Value": "web"}]},
            {"Tags": []},
            {"ResourceArn": "arn-three", "Tags": [{"Key": "team", "Value": "web"}]},
        ]
        cli = self.cli(answer(asked, {"TagDescriptions": records}))
        tags = cli.balancer_tags("eu-west-1", ["arn-one", "arn-two", "arn-three"])
        self.assertEqual(tags, {"arn-one": {}, "arn-three": {"team": "web"}})

    def test_quotas_are_read_by_name(self) -> None:
        """AWS gives each quota as text."""
        limits = {"Limits": [{"Name": "rules-per-application-load-balancer", "Max": "100"}]}
        found = self.cli(answer(self.elb("describe-account-limits"), limits)).balancer_limits("eu-west-1")
        self.assertEqual(found, {"rules-per-application-load-balancer": 100})

    def test_a_quota_that_is_not_a_number_is_not_among_them(self) -> None:
        """Nor is one that isn't a finite number; the others are read."""
        for most in ("many", "nan", "inf", "1e400", "9" * 5000, "", None, 100):
            with self.subTest(str(most)[:9]):
                limits = {"Limits": [{"Name": "rules", "Max": most}, {"Max": "1"}, {"Name": "targets", "Max": "1000"}]}
                found = self.cli(answer(self.elb("describe-account-limits"), limits)).balancer_limits("eu-west-1")
                self.assertEqual(found, {"targets": 1000})

    def test_attributes_are_read(self) -> None:
        """A load balancer's and a listener's, each with its key and value."""
        listed = {"Attributes": [{"Key": "idle_timeout.timeout_seconds", "Value": "60"}]}
        cli = self.cli(
            answer(self.elb("describe-load-balancer-attributes", "--load-balancer-arn", "arn-one"), listed),
            answer(self.elb("describe-listener-attributes", "--listener-arn", "listener-one"), {"Attributes": []}),
        )
        found = cli.balancer_attributes("eu-west-1", "arn-one")
        self.assertEqual(found, frozenset((("idle_timeout.timeout_seconds", "60"),)))
        self.assertEqual(cli.listener_attributes("eu-west-1", "listener-one"), frozenset())

    def test_the_web_acl_of_a_load_balancer_is_named(self) -> None:
        """None when it has none: the query gives an answer that is never empty, which aws would print nothing for."""
        asked = ("wafv2", "get-web-acl-for-resource", "--resource-arn", "arn-one", "--query", "{acl: WebACL.ARN}")
        argv = aws(*asked, "--region", "eu-west-1")
        for acl in ("acl-one", None):
            with self.subTest(acl):
                found = self.cli(answer(argv, {"acl": acl})).balancer_firewall("eu-west-1", "arn-one")
                self.assertEqual(found, acl)

    def test_target_groups_are_read_by_load_balancer(self) -> None:
        """One call gives the region's; a target group behind no load balancer is nobody's."""
        groups: List[Dict[str, object]] = [
            {"TargetGroupArn": "group-one", "LoadBalancerArns": ["arn-one"]},
            {"TargetGroupArn": "group-two", "LoadBalancerArns": []},
            {"TargetGroupArn": "group-three", "LoadBalancerArns": ["arn-one"]},
            {"TargetGroupArn": "group-four"},
        ]
        found = self.cli(answer(self.elb("describe-target-groups"), {"TargetGroups": groups}))
        self.assertEqual(found.balancer_target_groups("eu-west-1"), {"arn-one": ("group-one", "group-three")})

    def test_targets_are_counted(self) -> None:
        """Each target that is registered counts, healthy or not."""
        argv = self.elb("describe-target-health", "--target-group-arn", "group-one")
        targets = [{"Target": {"Id": name}, "TargetHealth": {"State": "unhealthy"}} for name in ("i-one", "i-two")]
        found = self.cli(answer(argv, {"TargetHealthDescriptions": targets})).target_count("eu-west-1", "group-one")
        self.assertEqual(found, 2)

    def test_listeners_are_read(self) -> None:
        """An HTTPS listener's TLS and client settings, and what each does with a request no rule takes."""
        https = {
            "ListenerArn": "listener-one",
            "Port": 443,
            "Protocol": "HTTPS",
            "SslPolicy": "policy-one",
            "MutualAuthentication": {
                "Mode": "verify",
                "TrustStoreArn": "store-one",
                "IgnoreClientCertificateExpiry": False,
                "AdvertiseTrustStoreCaNames": "off",
                "TrustStoreAssociationStatus": "active",
            },
            "DefaultActions": [{"Type": "fixed-response", "FixedResponseConfig": {"StatusCode": "404"}}],
        }
        to = {
            "Protocol": "HTTPS",
            "Port": "443",
            "Host": "#{host}",
            "Path": "/#{path}",
            "Query": "#{query}",
            "StatusCode": "HTTP_301",
        }
        http = {
            "ListenerArn": "listener-two",
            "Port": 80,
            "Protocol": "HTTP",
            "DefaultActions": [{"Type": "redirect", "RedirectConfig": to}, {"Type": "forward"}],
        }
        argv = self.elb("describe-listeners", "--load-balancer-arn", "arn-one")
        found = self.cli(answer(argv, {"Listeners": [https, http]})).app_listeners("eu-west-1", "arn-one")
        not_found = ListenerAction("fixed-response", ("404", ""))
        redirect = ListenerAction("redirect", ("HTTPS", "443", "#{host}", "/#{path}", "#{query}", "HTTP_301"))
        self.assertEqual(
            found,
            (
                AppListener(
                    "listener-one",
                    443,
                    "HTTPS",
                    "policy-one",
                    ("verify", "store-one", "off", "False"),
                    (not_found,),
                ),
                AppListener("listener-two", 80, "HTTP", None, (), (redirect, ListenerAction("forward", ()))),
            ),
        )

    def test_rules_are_read_in_the_order_they_are_tried(self) -> None:
        """By their priority as a number, without the default one; a condition on hosts or paths gives its values."""
        path = {"Field": "path-pattern", "Values": ["/*"], "PathPatternConfig": {"Values": ["/*"]}}
        host = {"Field": "host-header", "HostHeaderConfig": {"Values": ["a.com", "b.com"]}}
        regex = {"Field": "host-header", "HostHeaderConfig": {"RegexValues": ["^a"]}, "RegexValues": ["^a"]}
        header = {"Field": "http-header", "HttpHeaderConfig": {"HttpHeaderName": "x", "Values": ["1"]}}
        forward = [{"Type": "forward", "TargetGroupArn": "group-one"}]
        rules = [
            {"Priority": "10", "IsDefault": False, "Conditions": [regex, header], "Actions": forward},
            {"Priority": "9", "IsDefault": False, "Conditions": [host, path], "Actions": forward},
            {"Priority": "default", "IsDefault": True, "Conditions": [], "Actions": forward},
        ]
        argv = self.elb("describe-rules", "--listener-arn", "listener-one")
        found = self.cli(answer(argv, {"Rules": rules})).listener_rules("eu-west-1", "listener-one")
        hosts, paths = RuleCondition("host-header", ("a.com", "b.com")), RuleCondition("path-pattern", ("/*",))
        others = (RuleCondition("host-header", ()), RuleCondition("http-header", ()))
        actions = (ListenerAction("forward", ()),)
        self.assertEqual(found, (ListenerRule((hosts, paths), actions), ListenerRule(others, actions)))

    def test_certificates_are_read(self) -> None:
        """The default one with the others, each once."""
        argv = self.elb("describe-listener-certificates", "--listener-arn", "listener-one")
        listed = [{"CertificateArn": arn, "IsDefault": arn == "cert-one"} for arn in ("cert-one", "cert-two")]
        found = self.cli(answer(argv, {"Certificates": listed})).listener_certificates("eu-west-1", "listener-one")
        self.assertEqual(found, frozenset(("cert-one", "cert-two")))

    def test_security_groups_are_read(self) -> None:
        """What each lets in: addresses, prefix lists and other groups, on some ports or on all."""
        permission = {
            "IpProtocol": "tcp",
            "FromPort": 443,
            "ToPort": 444,
            "IpRanges": [{"CidrIp": "10.0.0.0/8", "Description": "office"}],
            "Ipv6Ranges": [{"CidrIpv6": "::/0"}],
            "PrefixListIds": [{"PrefixListId": "pl-one"}],
            "UserIdGroupPairs": [{"GroupId": "sg-two", "UserId": "account-one"}],
        }
        groups = [
            {"GroupId": "sg-one", "Tags": [{"Key": "team", "Value": "web"}], "IpPermissions": [permission]},
            {"GroupId": "sg-two", "IpPermissions": [{"IpProtocol": "-1", "IpRanges": []}]},
        ]
        argv = aws("ec2", "describe-security-groups", "--region", "eu-west-1")
        found = self.cli(answer(argv, {"SecurityGroups": groups})).security_groups("eu-west-1")
        sources = frozenset(("10.0.0.0/8", "::/0", "pl-one", "sg-two"))
        self.assertEqual(
            found,
            {
                "sg-one": SecurityGroup({"team": "web"}, (InboundRule("tcp", 443, 444, sources),)),
                "sg-two": SecurityGroup({}, (InboundRule("-1", 0, 65535, frozenset()),)),
            },
        )

    def test_security_groups_that_cannot_be_read_are_not_among_them(self) -> None:
        """One with a rule, a tag or an id that is odd leaves out only itself."""
        groups = [
            {"GroupId": "sg-one", "IpPermissions": [{"IpProtocol": "tcp", "UserIdGroupPairs": [{"UserId": "1"}]}]},
            {"GroupId": "sg-two", "IpPermissions": [], "Tags": [{"Value": "web"}]},
            {"IpPermissions": []},
            {"GroupId": "sg-three", "IpPermissions": []},
        ]
        argv = aws("ec2", "describe-security-groups", "--region", "eu-west-1")
        found = self.cli(answer(argv, {"SecurityGroups": groups})).security_groups("eu-west-1")
        self.assertEqual(found, {"sg-three": SecurityGroup({}, ())})


class BalancerRequestsTest(CloudTestCase):
    """The requests of Application Load Balancers."""

    WINDOW = Window(datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 15, tzinfo=timezone.utc))

    def asked(self, pairs: Sequence[Tuple[str, str]]) -> List[str]:
        """Give the command that asks for some load balancers' metrics, each by its name and its metric."""
        queries = [
            {
                "Id": f"m{index}",
                "MetricStat": {
                    "Metric": {
                        "Namespace": "AWS/ApplicationELB",
                        "MetricName": metric,
                        "Dimensions": [{"Name": "LoadBalancer", "Value": f"app/{name}/1"}],
                    },
                    "Period": 86400,
                    "Stat": "Sum",
                },
            }
            for index, (name, metric) in enumerate(pairs)
        ]
        times = ("--start-time", "2026-01-01T00:00:00Z", "--end-time", "2026-01-15T00:00:00Z")
        data = ("cloudwatch", "get-metric-data", "--metric-data-queries", json.dumps(queries))
        return aws(*data, *times, "--query", METRIC_SUMS, "--region", "eu-west-1")

    def results(self, *sums: float) -> List[Dict[str, object]]:
        """Give what CloudWatch answers for some metrics, in the order they were asked for."""
        return [{"Id": f"m{index}", "StatusCode": "Complete", "Sum": each} for index, each in enumerate(sums)]

    def read(self, results: List[Dict[str, object]]) -> Dict[str, float]:
        """Read one load balancer's requests from the results of its five metrics."""
        argv = self.asked([("one", metric) for metric in REQUEST_METRICS])
        host, _ = self.host([answer(argv, results)])
        arn = "arn:aws:elasticloadbalancing:eu-west-1:1:loadbalancer/app/one/1"
        found = AwsCli(host, StartedCommands()).balancer_requests("eu-west-1", [arn], self.WINDOW)
        return {name.rsplit("/", 2)[1]: requests for name, requests in found.items()}

    def test_the_requests_targets_took_and_those_it_answered_itself(self) -> None:
        """The five metrics add up: 1,000 + 20 + 300 + 40 + 5 = 1,365."""
        self.assertEqual(
            REQUEST_METRICS,
            (
                "RequestCount",
                "HTTP_Fixed_Response_Count",
                "HTTPCode_ELB_3XX_Count",
                "HTTPCode_ELB_4XX_Count",
                "HTTPCode_ELB_5XX_Count",
            ),
        )
        self.assertEqual(self.read(self.results(1000.0, 20.0, 300.0, 40.0, 5.0)), {"one": 1365.0})

    def test_a_metric_in_two_parts_adds_up(self) -> None:
        """Its first part says that there are more: 600 + 400 + 4 x 10 = 1,040."""
        parts = self.results(600.0, 10.0, 10.0, 10.0, 10.0)
        parts[0]["StatusCode"] = "PartialData"
        parts.append({"Id": "m0", "StatusCode": "Complete", "Sum": 400.0})
        self.assertEqual(self.read(parts), {"one": 1040.0})

    def test_a_metric_that_is_not_given_is_unexpected(self) -> None:
        """Left out, or not read: its load balancer would have too few requests."""
        failed = self.results(1.0, 2.0, 3.0, 4.0, 5.0)
        failed[4]["StatusCode"] = "InternalError"
        for results in (failed, self.results(1.0, 2.0, 3.0, 4.0)):
            with self.subTest(results):
                reason = r"^unexpected answer: aws cloudwatch get-metric-data gave no HTTPCode_ELB_5XX_Count$"
                with self.assertRaisesRegex(UnexpectedResponse, reason):
                    self.read(results)

    def test_ten_load_balancers_are_asked_for_at_a_time(self) -> None:
        """11 load balancers take two calls: 50 metrics, and 5. Each metric of the first is 1, and of the second 2."""
        pairs = [(str(index), metric) for index in range(11) for metric in REQUEST_METRICS]
        host, runner = self.host(
            [
                answer(self.asked(pairs[:50]), self.results(*[1.0] * 50)),
                answer(self.asked(pairs[50:]), self.results(*[2.0] * 5)),
            ]
        )
        arns = [f"arn:aws:elasticloadbalancing:eu-west-1:1:loadbalancer/app/{index}/1" for index in range(11)]
        found = AwsCli(host, StartedCommands()).balancer_requests("eu-west-1", arns, self.WINDOW)
        self.assertEqual([found[arn] for arn in arns], [5.0] * 10 + [10.0])
        self.assertEqual(len(runner.runs), 2)

    def test_no_load_balancers_take_no_call(self) -> None:
        """There is nothing to ask for."""
        host, _ = self.host([])
        self.assertEqual(AwsCli(host, StartedCommands()).balancer_requests("eu-west-1", [], self.WINDOW), {})
