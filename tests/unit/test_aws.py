"""AWS through aws."""

import json
import os
from dataclasses import replace
from datetime import datetime, timezone
from typing import Dict, List, Optional, Sequence, Tuple
from unittest import mock

from tests.replay.bills import COMPUTE, DAYS, cost_and_usage, cost_month
from tests.replay.recording import Call
from tests.unit.clis import CloudTestCase, answer, aws, failing, get_metric_data
from tests.unit.ec2 import NO_FACTS, NO_TYPE_FACTS
from zoorik.cloud.aws import (
    DATABASE_SIZE,
    EC2_PRICES,
    INSTANCE_TYPES_TIMEOUT,
    METRIC_TOTALS,
    PRICE_LIST_TIMEOUT,
    AppBalancer,
    AppListener,
    AttachedVolume,
    AutoScalingGroup,
    AwsCli,
    AwsCost,
    AwsScope,
    CloudWatchSeries,
    EbsVolume,
    Ec2Instance,
    EksCluster,
    InboundRule,
    InstanceFacts,
    Invocation,
    ListenerAction,
    ListenerRule,
    Maxima,
    MetricTotals,
    PriceDimension,
    RuleCondition,
    SecurityGroup,
    SpotPrice,
    TypeFacts,
    VolumeHolder,
)
from zoorik.cloud.cli import Window, kubeconfig_file
from zoorik.cloud.fields import Listed
from zoorik.cloud.gpus import Gpus
from zoorik.cloud.started import StartedCommands
from zoorik.errors import AccessDenied, CommandFailed, NotSignedIn, UnexpectedResponse

EU = "eu-west-1"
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


def database_figures(dimensions: Sequence[str], *results: Dict[str, object]) -> Call:
    """Make the read of the hourly sizes of cluster-one's database, over a day, from its series by these dimensions."""
    series = [CloudWatchSeries("AWS/EKS", DATABASE_SIZE, ((name, "cluster-one"),)) for name in dimensions]
    argv = get_metric_data(series, "2026-01-04T09:00:00Z", "2026-01-05T09:00:00Z", "--region", EU)
    return answer(argv, {"MetricDataResults": list(results)})


def instance_type(name: str) -> Dict[str, object]:
    """Make one type of aws ec2 describe-instance-types, with what AWS gives for every type."""
    return {
        "InstanceType": name,
        "VCpuInfo": {"DefaultVCpus": 2},
        "MemoryInfo": {"SizeInMiB": 8192},
        "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]},
        "SupportedVirtualizationTypes": ["hvm"],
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
        """Its status, whether its API server answers from the internet, and what it pays come from its record."""
        record: Dict[str, object] = {
            "name": "cluster-one",
            "status": "ACTIVE",
            "version": "1.33",
            "resourcesVpcConfig": {"endpointPublicAccess": False, "endpointPrivateAccess": True},
            "upgradePolicy": {"supportType": "EXTENDED"},
            "controlPlaneScalingConfig": {"tier": "tier-2xl"},
            "tags": {"env": "dev"},
        }
        self.assertEqual(
            self.cluster(record),
            EksCluster(
                region="eu-west-1",
                name="cluster-one",
                status="ACTIVE",
                public_endpoint=False,
                version="1.33",
                support="EXTENDED",
                tier="tier-2xl",
                tags={"env": "dev"},
            ),
        )

    def test_a_cluster_whose_record_gives_only_its_status_is_read(self) -> None:
        """It says neither public nor private, and nothing of its support; its control plane is the standard one.

        A field of what it pays that is of another type says nothing either.
        """
        records: Sequence[Dict[str, object]] = (
            {},
            {"resourcesVpcConfig": {}, "upgradePolicy": {}, "controlPlaneScalingConfig": {}, "tags": None},
            {"version": 1.33, "upgradePolicy": [], "controlPlaneScalingConfig": "tier-xl", "tags": []},
            {"upgradePolicy": {"supportType": 1}, "controlPlaneScalingConfig": {"tier": ["tier-xl"]}},
        )
        for record in records:
            with self.subTest(record):
                found = self.cluster({"status": "ACTIVE", **record})
                self.assertEqual(found, EksCluster("eu-west-1", "cluster-one", "ACTIVE", None, "", "", "standard", {}))

    def test_a_cluster_record_without_its_status_is_unexpected(self) -> None:
        """The run can't tell whether the cluster can be read."""
        with self.assertRaisesRegex(UnexpectedResponse, r"cluster\.status is missing"):
            self.cluster({"name": "cluster-one", "version": "1.31"})

    def test_the_support_of_each_version_is_read_once_per_region(self) -> None:
        """A region's versions are listed once; one that can't be read leaves out only itself."""
        argv = aws("eks", "describe-cluster-versions", "--region", "eu-west-1")
        versions = [
            {"clusterVersion": "1.35", "status": "standard-support", "versionStatus": "STANDARD_SUPPORT"},
            {"clusterVersion": "1.34", "status": "standard-support"},
            {"clusterVersion": "1.33", "status": "extended-support", "versionStatus": "EXTENDED_SUPPORT"},
        ]
        host, runner = self.host([answer(argv, {"clusterVersions": versions})])
        cli = AwsCli(host, StartedCommands())
        for _ in range(2):
            found = cli.cluster_versions("eu-west-1")
            self.assertEqual(found, {"1.35": "STANDARD_SUPPORT", "1.33": "EXTENDED_SUPPORT"})
        self.assertEqual(len(runner.runs), 1)

    def database_sizes(self, series: List[object], *calls: Call) -> List[float]:
        """Read the hourly sizes of cluster-one's database, whose metric is kept as series, over a day."""
        argv = aws(
            "cloudwatch", "list-metrics", "--namespace", "AWS/EKS", "--metric-name", DATABASE_SIZE, "--region", EU
        )
        named = {"Namespace": "AWS/EKS", "MetricName": DATABASE_SIZE}
        host, _ = self.host([answer(argv, {"Metrics": [{**named, "Dimensions": each} for each in series]}), *calls])
        window = Window(datetime(2026, 1, 4, 9, tzinfo=timezone.utc), datetime(2026, 1, 5, 9, tzinfo=timezone.utc))
        return AwsCli(host, StartedCommands()).database_sizes(EU, "cluster-one", window)

    def test_the_database_size_is_read_from_the_clusters_own_series(self) -> None:
        """Its series are those whose only dimension holds the cluster's name, whatever that dimension is called."""
        series: List[object] = [
            [{"Name": "ClusterName", "Value": "cluster-two"}],
            [{"Name": "ClusterName", "Value": "cluster-one"}],
            [{"Name": "ClusterName", "Value": "cluster-one"}, {"Name": "Member", "Value": "a"}],
            [],
            [{"Name": "Cluster", "Value": "cluster-one"}],
        ]
        sizes = database_figures(
            ("ClusterName", "Cluster"),
            {"Id": "m0", "Timestamps": ["t1", "t2"], "Values": [7e9, 6_500_000_000], "StatusCode": "Complete"},
            {"Id": "m1", "Timestamps": [], "Values": [], "StatusCode": "Complete"},
        )
        self.assertEqual(self.database_sizes(series, sizes), [7_000_000_000.0, 6_500_000_000.0])

    def test_a_database_size_that_cannot_be_read_is_none(self) -> None:
        """It isn't taken for a database that holds nothing."""
        failed = database_figures(
            ("Cluster",), {"Id": "m0", "Timestamps": [], "Values": [], "StatusCode": "InternalError"}
        )
        with self.assertRaisesRegex(CommandFailed, r"^CloudWatch gave no figures \(InternalError\)$"):
            self.database_sizes([[{"Name": "Cluster", "Value": "cluster-one"}]], failed)

    def test_a_cluster_with_no_series_has_no_database_size(self) -> None:
        """Nothing more is asked for it."""
        self.assertEqual(self.database_sizes([[{"Name": "ClusterName", "Value": "cluster-two"}]]), [])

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
                volumes=(AttachedVolume("/dev/xvda", "vol-root", ""), AttachedVolume("/dev/sdf", "vol-data", "")),
                interfaces=1,
                facts=NO_FACTS,
            ),
        )

    def facts(self, **changes: object) -> InstanceFacts:
        """Read the facts of an instance whose record has changes."""
        host, _ = self.host([answer(INSTANCES, {"Reservations": [{"Instances": [instance("i-one", **changes)]}]})])
        (found,) = AwsCli(host, StartedCommands()).instances("eu-west-1").read
        return found.facts

    def test_an_instance_says_how_it_is_bought_and_what_it_may_become(self) -> None:
        """Each fact from its own field; a placement may leave any of its own out."""
        found = self.facts(
            LaunchTime="2025-01-15T08:00:00+00:00",
            UsageOperation="RunInstances:0002",
            Placement={"AvailabilityZone": "eu-west-1a", "Tenancy": "host", "GroupName": "placement-one"},
            OutpostArn="arn:aws:outposts:eu-west-1:123456789012:outpost/op-01",
            CapacityReservationId="cr-01",
            HibernationOptions={"Configured": True},
            EnclaveOptions={"Enabled": True},
            Operator={"Managed": True, "Principal": "eks.amazonaws.com"},
            EnaSupport=True,
            CurrentInstanceBootMode="uefi",
            RootDeviceType="instance-store",
            ProductCodes=[{"ProductCodeId": "code-one", "ProductCodeType": "marketplace"}],
            CpuOptions={"CoreCount": 1, "ThreadsPerCore": 2, "AmdSevSnp": "enabled"},
            NetworkInterfaces=[{"InterfaceType": "efa", "PrivateIpAddresses": [{"Primary": True}]}],
            TpmSupport="v2.0",
            IamInstanceProfile={"Arn": "arn:aws:iam::123456789012:instance-profile/ecsInstanceRole", "Id": "AIP"},
        )
        expected = InstanceFacts(
            launched="2025-01-15T08:00:00+00:00",
            operation="RunInstances:0002",
            zone="eu-west-1a",
            outpost="arn:aws:outposts:eu-west-1:123456789012:outpost/op-01",
            tenancy="host",
            placement_group="placement-one",
            reservation="cr-01",
            hibernation=True,
            enclave=True,
            managed=True,
            ena=True,
            boot_mode="uefi",
            root_on_host=True,
            limited_image=True,
            processor_feature=True,
            network_feature=True,
            tpm=True,
            addresses=1,
            profile="arn:aws:iam::123456789012:instance-profile/ecsInstanceRole",
        )
        self.assertEqual(found, expected)

    def test_what_an_instance_says_no_to(self) -> None:
        """A false is as good as nothing, and an EBS root volume isn't the host's."""
        found = self.facts(
            Placement={},
            HibernationOptions={"Configured": False},
            EnclaveOptions={"Enabled": False},
            Operator={"Managed": False},
            EnaSupport=False,
            RootDeviceType="ebs",
            ProductCodes=[{"ProductCodeId": "code-one", "ProductCodeType": "devpay"}],
            Architecture="x86_64",
            VirtualizationType="hvm",
            CpuOptions={"AmdSevSnp": "disabled", "NestedVirtualization": "disabled"},
            NetworkInterfaces=[{"InterfaceType": "interface", "Attachment": {"EnaSrdSpecification": {}}}],
        )
        self.assertEqual(found, NO_FACTS)

    def test_an_image_that_not_every_type_takes(self) -> None:
        """One sold on the Marketplace may be allowed on some types alone; few take 32 bits or a paravirtual image."""
        for changes in (
            {"ProductCodes": [{"ProductCodeType": "marketplace"}]},
            {"Architecture": "i386"},
            {"VirtualizationType": "paravirtual"},
        ):
            with self.subTest(changes):
                self.assertTrue(self.facts(**changes).limited_image)

    def test_each_processor_feature(self) -> None:
        """Each is enough."""
        for name in ("AmdSevSnp", "NestedVirtualization"):
            with self.subTest(name):
                self.assertTrue(self.facts(CpuOptions={name: "enabled"}).processor_feature)

    def test_a_network_interface_of_a_special_kind(self) -> None:
        """An EFA, any other kind, and one with ENA Express on; it may be any of the instance's."""
        plain = {"InterfaceType": "interface"}
        for odd in (
            {"InterfaceType": "efa"},
            {"InterfaceType": "trunk"},
            {"InterfaceType": "interface", "Attachment": {"EnaSrdSpecification": {"EnaSrdEnabled": True}}},
        ):
            with self.subTest(odd):
                self.assertTrue(self.facts(NetworkInterfaces=[plain, odd]).network_feature)

    def test_the_most_addresses_of_a_network_interface(self) -> None:
        """Of IPv4 or of IPv6, each with its blocks of addresses, whichever is more, on the interface with most."""
        one: List[Dict[str, object]] = [{}]
        two, three = one * 2, one * 3
        for interfaces, most in (
            ([], 0),
            ([{"PrivateIpAddresses": three, "Ipv6Addresses": two}], 3),
            ([{"PrivateIpAddresses": one, "Ipv6Addresses": two}], 2),
            ([{"PrivateIpAddresses": one, "Ipv4Prefixes": three}], 4),
            ([{"PrivateIpAddresses": one, "Ipv6Prefixes": two}], 2),
            ([{"PrivateIpAddresses": one}, {"PrivateIpAddresses": three}], 3),
        ):
            with self.subTest(interfaces):
                self.assertEqual(self.facts(NetworkInterfaces=interfaces).addresses, most)

    def test_an_instance_is_named_by_its_name_tag_or_by_its_id(self) -> None:
        """An instance with no tags, with no Name tag, and with an empty one."""
        for tags, name in (
            (None, "i-one"),
            ([{"Key": "env", "Value": "dev"}], "i-one"),
            ([{"Key": "Name", "Value": ""}], "i-one"),
            ([{"Key": "Name", "Value": "web"}], "web"),
        ):
            host, _ = self.host([answer(INSTANCES, {"Reservations": [{"Instances": [instance("i-one", Tags=tags)]}]})])
            (found,) = AwsCli(host, StartedCommands()).instances("eu-west-1").read
            with self.subTest(tags):
                self.assertEqual(found.name, name)

    def test_an_eks_node_is_told_by_its_tags(self) -> None:
        """EKS tags its own nodes; another node names its cluster, and is EKS's only if the region has that cluster."""
        for tags, clusters, node in (
            ({"eks:cluster-name": "one"}, None, True),
            ({"eks:eks-cluster-name": "one"}, None, True),
            ({"aws:eks:cluster-name": "one"}, None, True),
            ({"kubernetes.io/cluster/one": "owned"}, ["one", "two"], True),
            ({"kubernetes.io/cluster/other": "owned"}, ["one", "two"], False),
            ({"kubernetes.io/cluster/other": "", "kubernetes.io/cluster/two": ""}, ["one", "two"], True),
            ({"Name": "eks:cluster-name"}, None, False),
        ):
            record = instance("i-one", Tags=[{"Key": key, "Value": value} for key, value in tags.items()])
            calls = [answer(INSTANCES, {"Reservations": [{"Instances": [record]}]})]
            if clusters is not None:
                calls.append(answer(aws("eks", "list-clusters", "--region", "eu-west-1"), {"clusters": clusters}))
            host, _ = self.host(calls)
            cli = AwsCli(host, StartedCommands())
            (found,) = cli.instances("eu-west-1").read
            with self.subTest(tags):
                self.assertIs(cli.eks_node("eu-west-1", found), node)

    def test_auto_scaling_groups_are_read_by_their_names(self) -> None:
        """One that mixes instances says so; one that can't be read is left out."""
        fixed: Dict[str, object] = {"AutoScalingGroupName": "web", "MinSize": 2, "MaxSize": 5}
        mixed = {**fixed, "AutoScalingGroupName": "jobs", "MixedInstancesPolicy": {"LaunchTemplate": {}}}
        listing = aws("autoscaling", "describe-auto-scaling-groups", "--region", "eu-west-1")
        host, _ = self.host([answer(listing, {"AutoScalingGroups": [fixed, {**fixed, "MinSize": None}, mixed]})])
        web = AutoScalingGroup("web", 2, 5, mixed=False)
        self.assertEqual(
            AwsCli(host, StartedCommands()).auto_scaling_groups("eu-west-1"),
            {"web": web, "jobs": replace(web, name="jobs", mixed=True)},
        )

    def test_the_running_instances_of_pools_are_read(self) -> None:
        """Only they are asked for, by the tags of what started them; a record that can't be read is left out."""
        argv = aws(
            "ec2",
            "describe-instances",
            "--filters",
            "Name=instance-state-name,Values=running",
            "Name=tag-key,Values=eks:nodegroup-name,karpenter.sh/nodepool,eks:kubernetes-node-pool-name,"
            "aws:autoscaling:groupName",
            "--region",
            EU,
        )
        tags = [{"Key": "eks:nodegroup-name", "Value": "apps"}, {"Key": "team"}]
        launched = "2026-01-05T08:00:00+00:00"
        records = [
            instance("i-one", Tags=tags, LaunchTime=launched, InstanceLifecycle="spot"),
            instance("i-two", Tags=tags, InstanceType=None),
            instance("i-three", Tags=tags, LaunchTime=launched, InstanceType="m5.xlarge"),
        ]
        reservations = [{"Instances": records[:2]}, {"OwnerId": "none"}, {"Instances": records[2:]}]
        host, _ = self.host([answer(argv, {"Reservations": reservations})])
        found = AwsCli(host, StartedCommands()).pool_instances(EU)
        self.assertEqual([each.id for each in found], ["i-one", "i-three"])
        for each in found:
            self.assertEqual(each.tags, {"eks:nodegroup-name": "apps", "team": ""})
            self.assertEqual(each.facts.launched, launched)

    def test_the_instances_auto_scaling_groups_have_in_service_are_named(self) -> None:
        """Those in a warm pool, starting, set aside or leaving aren't in service; a record that can't be read isn't."""
        states = ("InService", "Warmed:Running", "Pending:Wait", "Standby", "Terminating:Wait")
        members: List[Dict[str, object]] = [
            {"InstanceId": f"i-{index}", "LifecycleState": state} for index, state in enumerate(states)
        ]
        groups = [
            {"AutoScalingGroupName": "asg-one", "Instances": [*members, {"InstanceId": "i-odd"}]},
            {"AutoScalingGroupName": "asg-two"},
            {"AutoScalingGroupName": "asg-three", "Instances": [{"InstanceId": "i-9", "LifecycleState": "InService"}]},
        ]
        argv = aws("autoscaling", "describe-auto-scaling-groups", "--region", EU)
        host, _ = self.host([answer(argv, {"AutoScalingGroups": groups})])
        self.assertEqual(AwsCli(host, StartedCommands()).in_service(EU), {"i-0", "i-9"})

    def test_instances_are_read_once_per_region(self) -> None:
        """Both parts ask for a region's instances, and the region is read once."""
        host, runner = self.host([answer(INSTANCES, {"Reservations": [{"Instances": [instance("i-one")]}]})])
        cli = AwsCli(host, StartedCommands())
        self.assertEqual(cli.instances("eu-west-1"), cli.instances("eu-west-1"))
        self.assertEqual(len(runner.runs), 1)

    def test_what_an_instance_leaves_out_is_read_as_none(self) -> None:
        """A root device it doesn't name, a tag with no value, and a mapping of no EBS volume; or no mappings at all."""
        mappings = [
            {"DeviceName": "/dev/xvda", "Ebs": {"VolumeId": "vol-root", "AttachTime": "2025-01-15T08:00:00+00:00"}},
            {"DeviceName": "/dev/sdb", "VirtualName": "ephemeral0"},
            {"DeviceName": "/dev/sdc", "Ebs": {"Status": "attaching"}},
        ]
        odd = instance("i-one", RootDeviceName=None, Tags=[{"Key": "Name"}], BlockDeviceMappings=mappings)
        bare = instance("i-two", BlockDeviceMappings=None)
        host, _ = self.host([answer(INSTANCES, {"Reservations": [{"Instances": [odd, bare]}]})])
        first, second = AwsCli(host, StartedCommands()).instances("eu-west-1").read
        self.assertEqual((first.root_device, first.tags), (None, {"Name": ""}))
        root = AttachedVolume("/dev/xvda", "vol-root", "2025-01-15T08:00:00+00:00")
        self.assertEqual((first.volumes, second.volumes), ((root,), ()))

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

    def test_instances_are_read_by_their_ids_a_hundred_a_call(self) -> None:
        """101 ids take two calls, and an instance that can't be read is left out."""
        ids = [f"i-{number}" for number in range(101)]
        calls = [
            (aws("ec2", "describe-instances", "--instance-ids", *part, "--region", "eu-west-1"), records)
            for part, records in (
                (ids[:100], [instance("i-0"), instance("i-1", NetworkInterfaces=None)]),
                (ids[100:], [instance("i-100")]),
            )
        ]
        host, runner = self.host([answer(argv, {"Reservations": [{"Instances": found}]}) for argv, found in calls])
        found = AwsCli(host, StartedCommands()).instances_by_id("eu-west-1", ids)
        self.assertEqual([each.id for each in found], ["i-0", "i-100"])
        self.assertEqual(runner.argvs, [argv for argv, _ in calls])

    def test_volumes_are_read_by_their_ids_two_hundred_a_call(self) -> None:
        """201 ids take two calls, and a volume that can't be read is left out."""
        ids = [f"vol-{number}" for number in range(201)]
        volume: Dict[str, object] = {"VolumeType": "gp2", "Size": 100, "MultiAttachEnabled": False}
        calls = [
            (aws("ec2", "describe-volumes", "--volume-ids", *part, "--region", "eu-west-1"), records)
            for part, records in (
                (ids[:200], [{**volume, "VolumeId": "vol-0"}, {"VolumeId": "vol-1"}]),
                (ids[200:], [{**volume, "VolumeId": "vol-200"}]),
            )
        ]
        host, runner = self.host([answer(argv, {"Volumes": found}) for argv, found in calls])
        found = AwsCli(host, StartedCommands()).volumes_by_id("eu-west-1", ids)
        self.assertEqual([each.id for each in found], ["vol-0", "vol-200"])
        self.assertEqual(runner.argvs, [argv for argv, _ in calls])

    def test_an_id_that_names_nothing_any_more_is_named(self) -> None:
        """EC2 refuses the whole call that asks for it; Systems Manager's refusal of an instance is another."""
        errors = (
            "An error occurred (InvalidInstanceID.NotFound) when calling the DescribeInstances operation: The instance "
            "ID 'i-one' does not exist",
            "An error occurred (InvalidVolume.NotFound) when calling the DescribeVolumes operation: The volume "
            "'vol-one' does not exist.",
        )
        for error in errors:
            with self.subTest(error):
                argv = aws("ec2", "describe-instances", "--instance-ids", "i-one", "--region", "eu-west-1")
                host, _ = self.host([failing(argv, error)])
                with self.assertRaisesRegex(CommandFailed, "^a machine or a volume no longer exists$"):
                    AwsCli(host, StartedCommands()).instances_by_id("eu-west-1", ["i-one"])

    def test_volumes_are_read_once_per_region(self) -> None:
        """Both parts ask for a region's volumes, and the region is read once."""
        listing = aws("ec2", "describe-volumes", "--region", "eu-west-1")
        host, runner = self.host([answer(listing, {"Volumes": []})])
        cli = AwsCli(host, StartedCommands())
        self.assertEqual(cli.volumes("eu-west-1"), cli.volumes("eu-west-1"))
        self.assertEqual(len(runner.runs), 1)

    def test_volumes_are_read(self) -> None:
        """IOPS and throughput are None where the volume type has none, and one nothing holds has no holder.

        An attachment that doesn't say whether the volume is deleted with it counts as one that doesn't delete it.
        """
        gp3: Dict[str, object] = {
            "VolumeId": "vol-one",
            "VolumeType": "gp3",
            "Size": 100,
            "Iops": 3000,
            "Throughput": 125,
            "MultiAttachEnabled": False,
            "AvailabilityZone": "eu-west-1b",
            "OutpostArn": "arn:aws:outposts:eu-west-1:123456789012:outpost/op-01",
            "State": "in-use",
            "CreateTime": "2025-01-15T08:00:00+00:00",
            "Tags": [{"Key": "Name", "Value": "data"}],
            "Operator": {"Managed": True},
            "Attachments": [
                {"InstanceId": "i-one", "DeleteOnTermination": True},
                {"InstanceId": "i-two", "DeleteOnTermination": False},
                {"InstanceOwningService": "ecs.amazonaws.com"},
            ],
        }
        st1: Dict[str, object] = {
            "VolumeId": "vol-two",
            "VolumeType": "st1",
            "Size": 500,
            "MultiAttachEnabled": False,
        }
        found = self.volumes([gp3, st1])
        one = EbsVolume(
            id="vol-one",
            volume_type="gp3",
            size_gib=100,
            iops=3000,
            throughput=125,
            multi_attach=False,
            zone="eu-west-1b",
            outpost="arn:aws:outposts:eu-west-1:123456789012:outpost/op-01",
            state="in-use",
            created="2025-01-15T08:00:00+00:00",
            tags={"Name": "data"},
            managed=True,
            holders=(VolumeHolder("i-one", own=True), VolumeHolder("i-two", own=False), VolumeHolder("", own=False)),
        )
        two = EbsVolume("vol-two", "st1", 500, None, None, False, "", "", "", "", {}, False, ())
        self.assertEqual(found.read, (one, two))
        self.assertEqual(found.unreadable, ())

    def test_a_regions_volumes_are_read_once(self) -> None:
        """Both the disk part and the account part ask for them."""
        host, _ = self.host([answer(aws("ec2", "describe-volumes", "--region", "eu-west-1"), {"Volumes": []})])
        cli = AwsCli(host, StartedCommands())
        none: Listed[EbsVolume] = Listed((), ())
        self.assertEqual([cli.volumes("eu-west-1") for _ in range(2)], [none, none])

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

    def test_a_types_gpus_are_those_it_has_whole(self) -> None:
        """All of one kind, with every detail of them: a part of a GPU, two kinds or one detail less give none.

        A type with whole GPUs may leave out which part of one each is. The GPUs of an x1.large, which isn't real, are
        two of NVIDIA's T4, of 16 GiB each.
        """
        whole: Dict[str, object] = {
            "Name": "T4",
            "Manufacturer": "NVIDIA",
            "Count": 2,
            "MemoryInfo": {"SizeInMiB": 16384},
        }
        found = Gpus("NVIDIA", "T4", 16384, 2)
        cases: List[Tuple[List[Dict[str, object]], Optional[Gpus]]] = [
            ([whole], found),
            ([{**whole, "GpuPartitionSize": 1.0}], found),
            ([{**whole, "GpuPartitionSize": 0.125}], None),
            ([{**whole, "Count": 0}], None),
            ([whole, whole], None),
            ([], None),
            ([{**whole, "MemoryInfo": {}}], None),
            *(([{key: value for key, value in whole.items() if key != left_out}], None) for left_out in whole),
        ]
        for devices, gpus in cases:
            record = {**instance_type("x1.large"), "GpuInfo": {"Gpus": devices}}
            host, _ = self.host([answer(INSTANCE_TYPES, {"InstanceTypes": [record]})])
            with self.subTest(devices):
                kind = AwsCli(host, StartedCommands()).instance_types("eu-west-1")["x1.large"]
                self.assertEqual((kind.gpu, kind.gpus), (True, gpus))
        host, _ = self.host([answer(INSTANCE_TYPES, {"InstanceTypes": [instance_type("m5.large")]})])
        self.assertIsNone(AwsCli(host, StartedCommands()).instance_types("eu-west-1")["m5.large"].gpus)

    def test_a_types_accelerators_are_named(self) -> None:
        """Of every kind, each by its number and name; a type that lists none has none."""
        for info, named in (
            ({"GpuInfo": {"Gpus": [{"Name": "T4", "Manufacturer": "NVIDIA", "Count": 4}]}}, "4 x T4"),
            ({"InferenceAcceleratorInfo": {"Accelerators": [{"Name": "Inferentia", "Count": 1}]}}, "1 x Inferentia"),
            ({"NeuronInfo": {"NeuronDevices": [{"Name": "Trainium2", "Count": 16}]}}, "16 x Trainium2"),
            ({"FpgaInfo": {"Fpgas": [{"Name": "VU47P", "Count": 2}]}}, "2 x VU47P"),
            ({"MediaAcceleratorInfo": {"Accelerators": [{"Name": "U30", "Count": 2}]}}, "2 x U30"),
            ({"GpuInfo": {}}, ""),
            ({}, ""),
        ):
            host, _ = self.host([answer(INSTANCE_TYPES, {"InstanceTypes": [{**instance_type("x1.large"), **info}]})])
            with self.subTest(info):
                kind = AwsCli(host, StartedCommands()).instance_types("eu-west-1")["x1.large"]
                self.assertEqual(kind.facts.accelerators, named)

    def test_what_a_type_says_of_ena_and_nitro_tpm(self) -> None:
        """ENA that it needs or takes, and NitroTPM that it takes."""
        for said, ena in (("required", True), ("supported", True), ("unsupported", False)):
            record = {**instance_type("x1.large"), "NetworkInfo": {**NETWORK, "EnaSupport": said}}
            record["NitroTpmSupport"] = said
            host, _ = self.host([answer(INSTANCE_TYPES, {"InstanceTypes": [record]})])
            facts = AwsCli(host, StartedCommands()).instance_types("eu-west-1")["x1.large"].facts
            with self.subTest(said):
                self.assertEqual((facts.ena, facts.tpm), (ena, said == "supported"))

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
            "CurrentGeneration": True,
            "Hypervisor": "nitro",
            "SupportedBootModes": ["legacy-bios", "uefi"],
            "NitroTpmSupport": "supported",
            "VCpuInfo": {"DefaultVCpus": 2, "DefaultThreadsPerCore": 2},
            "MemoryInfo": {"SizeInMiB": 8192},
            "ProcessorInfo": {"SupportedArchitectures": ["x86_64"], "SustainedClockSpeedInGhz": 3.1},
            "SupportedVirtualizationTypes": ["hvm"],
            "BurstablePerformanceSupported": False,
            "EbsInfo": {
                "MaximumEbsAttachments": 27,
                "AttachmentLimitType": "shared",
                "NvmeSupport": "required",
                "EbsOptimizedInfo": {
                    "BaselineIops": 3600,
                    "BaselineThroughputInMBps": 81.25,
                    "MaximumIops": 18750,
                    "MaximumThroughputInMBps": 593.75,
                },
            },
            "InstanceStorageInfo": {"Disks": [{"Count": 1, "SizeInGB": 75}], "NvmeSupport": "required"},
            "NetworkInfo": {
                "MaximumNetworkInterfaces": 6,
                "Ipv4AddressesPerInterface": 10,
                "DefaultNetworkCardIndex": 1,
                "EnaSupport": "required",
                "NetworkCards": [
                    {
                        "NetworkCardIndex": 0,
                        "MaximumNetworkInterfaces": 4,
                        "BaselineBandwidthInGbps": 0.75,
                        "PeakBandwidthInGbps": 10.0,
                    },
                    {
                        "NetworkCardIndex": 1,
                        "MaximumNetworkInterfaces": 3,
                        "BaselineBandwidthInGbps": 0.5,
                        "PeakBandwidthInGbps": 5.0,
                    },
                ],
            },
        }
        small = {
            **instance_type("t3.micro"),
            "BurstablePerformanceSupported": True,
            "SupportedVirtualizationTypes": ["paravirtual"],
        }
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
        facts = TypeFacts(
            current=True,
            clock_ghz=3.1,
            threads=2,
            hypervisor="nitro",
            boot_modes=("legacy-bios", "uefi"),
            ena=True,
            tpm=True,
            # Over both of its network cards.
            network_gbps=1.25,
            network_burst_gbps=15.0,
            burst_iops=18750,
            burst_mbps=593.75,
            accelerators="",
        )
        self.assertEqual((large.facts, micro.facts), (facts, NO_TYPE_FACTS))
        self.assertEqual((micro.burstable, micro.max_attachments, micro.baseline_iops), (True, None, None))
        self.assertEqual((micro.store_disks, micro.store_nvme, micro.hvm, large.hvm), (0, None, False, True))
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

    WINDOW = Window(datetime(2026, 1, 4, 9, tzinfo=timezone.utc), datetime(2026, 1, 5, 9, tzinfo=timezone.utc))
    HOURS = ("2026-01-04T09:00:00+00:00", "2026-01-04T10:00:00+00:00")

    def result(self, query: str, *values: float, status: str = "Complete") -> Dict[str, object]:
        """Make one result of get-metric-data: a query's figures of the first hours."""
        stamps = list(self.HOURS[: len(values)])
        return {"Id": query, "Label": "", "Timestamps": stamps, "Values": list(values), "StatusCode": status}

    def maxima(self, series: Sequence[CloudWatchSeries], *results: Dict[str, object]) -> List[Maxima]:
        """Read series whose one call answers results."""
        argv = get_metric_data(series, "2026-01-04T09:00:00Z", "2026-01-05T09:00:00Z", "--region", "eu-west-1")
        host, _ = self.host([answer(argv, {"MetricDataResults": list(results)})])
        return AwsCli(host, StartedCommands()).maxima("eu-west-1", series, self.WINDOW)

    def test_the_maximum_of_each_hour_is_read_for_each_series(self) -> None:
        """The series come in the order asked, with the hours of every page; one with no data has no hour."""
        series = [CloudWatchSeries("AWS/EBS", name, (("VolumeId", "vol-one"),)) for name in ("a", "b", "c")]
        page = {**self.result("m0", 30.0), "Timestamps": [self.HOURS[1]]}
        results = [self.result("m2", 7), self.result("m0", 600.0), self.result("m1"), page]
        first, second = self.HOURS
        self.assertEqual(self.maxima(series, *results), [{first: 600.0, second: 30.0}, {}, {first: 7.0}])

    def test_a_series_cloudwatch_couldnt_read_gives_the_reason(self) -> None:
        """It fails on one series and leaves one out of its answer; the third is read."""
        series = [CloudWatchSeries("AWS/EBS", name, (("VolumeId", "vol-one"),)) for name in ("a", "b", "c")]
        failed, missing, good = self.maxima(
            series, self.result("m0", 1.0, status="InternalError"), self.result("m2", 1.0, status="PartialData")
        )
        self.assertIsInstance(failed, CommandFailed)
        self.assertEqual(str(failed), "CloudWatch gave no figures (InternalError)")
        self.assertIsInstance(missing, CommandFailed)
        self.assertEqual(str(missing), "CloudWatch gave no figures")
        self.assertEqual(good, {self.HOURS[0]: 1.0})

    def test_a_series_whose_result_cannot_be_read_gives_only_its_own_reason(self) -> None:
        """Its figures are no list; the second is read, and what says no id is nobody's."""
        series = [CloudWatchSeries("AWS/EBS", name, (("VolumeId", "vol-one"),)) for name in ("a", "b")]
        odd, nobody = {**self.result("m0", 1.0), "Values": None}, {**self.result("", 1.0), "Id": None}
        failed, good = self.maxima(series, odd, nobody, self.result("m1", 2.0))
        self.assertIsInstance(failed, UnexpectedResponse)
        path = "aws cloudwatch get-metric-data.MetricDataResults[0].Values"
        self.assertEqual(str(failed), f"unexpected answer: {path} is missing")
        self.assertEqual(good, {self.HOURS[0]: 2.0})

    def split(self, series: Sequence[CloudWatchSeries]) -> List[List[str]]:
        """Give the commands that read series, whose answers don't come."""
        cli = mock.Mock(read=mock.Mock(return_value={"MetricDataResults": []}))
        with mock.patch("zoorik.cloud.aws.CloudCli", return_value=cli):
            AwsCli(self.host([])[0], StartedCommands()).maxima("eu-west-1", series, self.WINDOW)
        return [call.args[0] for call in cli.read.call_args_list]

    def test_series_are_read_100_a_call(self) -> None:
        """201 series are calls of 100, 100 and 1, each with ids of its own."""
        volumes = [CloudWatchSeries("AWS/EBS", "VolumeWriteBytes", (("VolumeId", f"vol-{n:017}"),)) for n in range(201)]
        commands = [json.loads(argv[argv.index("--metric-data-queries") + 1]) for argv in self.split(volumes)]
        self.assertEqual([len(queries) for queries in commands], [100, 100, 1])
        self.assertEqual([queries[0]["Id"] for queries in commands], ["m0", "m0", "m0"])
        asked = [query["MetricStat"]["Metric"]["Dimensions"][0]["Value"] for call in commands for query in call]
        self.assertEqual(asked, [f"vol-{n:017}" for n in range(201)])

    def test_a_calls_command_line_fits_on_windows(self) -> None:
        """Series with long dimensions are fewer a call, so the line stays below Windows's 32,767 characters."""
        dimensions = tuple((f"DimensionNumber{n}", "a-value-of-some-length") for n in range(8))
        agents = [CloudWatchSeries("CWAgent", "mem_used_percent", dimensions) for _ in range(100)]
        commands = self.split(agents)
        self.assertGreater(len(commands), 1)
        # A quote of the JSON takes a backslash of its own on the line.
        lengths = [sum(len(arg) + arg.count('"') + 3 for arg in argv) for argv in commands]
        self.assertLess(max(lengths), 32_767)

    def test_a_metrics_series_are_listed_with_their_dimensions(self) -> None:
        """A series that isn't as the API documents it leaves out only itself."""
        argv = aws(
            *("cloudwatch", "list-metrics", "--namespace", "CWAgent", "--metric-name", "mem_used_percent"),
            *("--region", "eu-west-1"),
        )
        dimensions = [{"Name": "InstanceId", "Value": "i-01"}, {"Name": "ImageId", "Value": "ami-01"}]
        metrics = [
            {"Namespace": "CWAgent", "MetricName": "mem_used_percent", "Dimensions": dimensions},
            {"Namespace": "CWAgent", "MetricName": "mem_used_percent"},
        ]
        host, _ = self.host([answer(argv, {"Metrics": metrics})])
        self.assertEqual(
            AwsCli(host, StartedCommands()).metric_series("eu-west-1", "CWAgent", "mem_used_percent"),
            (CloudWatchSeries("CWAgent", "mem_used_percent", (("InstanceId", "i-01"), ("ImageId", "ami-01"))),),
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
        """One isn't JSON, and others have a price beside theirs that isn't in US dollars, or isn't a finite number.

        An entry is read whole, or not.
        """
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
        endless: List[Dict[str, object]] = [
            {"unit": "GB-Mo", "pricePerUnit": {"USD": price}} for price in ("NaN", "Infinity", "1e400")
        ]
        gp3, gp2 = (price_item({"volumeApiName": kind}, [usd]) for kind in ("gp3", "gp2"))
        unread = [price_item({"volumeApiName": "io1"}, [usd, price]) for price in (cny, *endless)]
        items = [gp3, "{not json", *unread, gp2]
        host, _ = self.host([answer(argv, {"PriceList": items})])
        products = AwsCli(host, StartedCommands()).price_products(EC2_PRICES, (("regionCode", "eu-west-1"),))
        self.assertEqual([product.attributes["volumeApiName"] for product in products], ["gp3", "gp2"])

    def test_spot_prices_are_read_for_each_zone(self) -> None:
        """One read gives the region's history: each entry's machine type, zone, price and when it took effect.

        An entry that names no type leaves out only itself, and one whose price isn't a number only its type.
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
        others = {"m5.xlarge": "nan", "c5.large": "inf", "r5.large": "1e400"}
        endless = [{**entry, "InstanceType": kind, "SpotPrice": price} for kind, price in others.items()]
        host, _ = self.host([answer(argv, {"SpotPriceHistory": [entry, nameless, *endless]})])
        at = datetime(2026, 1, 5, 9, 30, tzinfo=timezone.utc)
        self.assertEqual(
            AwsCli(host, StartedCommands()).spot_prices("eu-west-1", "Linux/UNIX", at),
            [SpotPrice("m5.large", "eu-west-1a", 0.035, "t1")],
        )

    def test_a_usage_types_savings_plan_prices_are_read_in_their_pages(self) -> None:
        """Only a plan for a year, 365 x 86,400 = 31,536,000 seconds, in US dollars has a price, one it gives whole."""

        def rate(usd: object, seconds: int = 31536000, currency: str = "USD") -> Dict[str, object]:
            """Make the price of one plan."""
            return {
                "savingsPlanOffering": {"durationSeconds": seconds, "currency": currency},
                "rate": usd,
                "unit": "Hrs",
            }

        asked = ["savingsplans", "describe-savings-plans-offering-rates", "--savings-plan-types", "EC2Instance"]
        asked += ["--savings-plan-payment-options", "No Upfront", "--usage-types", "EU-BoxUsage:m8i.large"]
        asked += ["--operations", "RunInstances", "--region", "us-east-1"]
        unread = [rate("x"), rate(0.07), rate(None), {"rate": "0.07", "unit": "Hrs"}]
        first = {"searchResults": [rate("0.05", seconds=94608000), rate("0.078055"), *unread], "nextToken": "page-two"}
        second = {"searchResults": [rate("0.55", currency="CNY"), rate("0.09")], "nextToken": ""}
        host, _ = self.host([answer(aws(*asked), first), answer(aws(*asked, "--next-token", "page-two"), second)])
        self.assertEqual(
            AwsCli(host, StartedCommands()).plan_prices("EU-BoxUsage:m8i.large", "RunInstances"),
            [PriceDimension(0.078055, "Hrs"), PriceDimension(0.09, "Hrs")],
        )

    def test_a_bill_is_read_in_its_months_and_pages(self) -> None:
        """30 days touch two months, each with its own groups. An empty token, like none, ends the pages."""
        lines = (COMPUTE, ["Usage"], ["USAGE_TYPE", "OPERATION"])
        box, other = ("EU-BoxUsage:m6i.xlarge", "RunInstances"), ("EU-BoxUsage:m6i.large", "RunInstances:0002")
        first = {
            "ResultsByTime": [
                cost_month([(box, "432.0000000000", "Hrs", "86.4000000000")]),
                cost_month([(box, "288", "Hrs", "57.6"), (other, "1.5", "N/A", "0.15")]),
            ],
            "NextPageToken": "page-two",
        }
        second = {"ResultsByTime": [cost_month([]), cost_month([(other, "2", "Hrs", "0.2")])], "NextPageToken": ""}
        calls = [answer(cost_and_usage(*lines), first), answer(cost_and_usage(*lines, "page-two"), second)]
        host, _ = self.host(calls)
        kinds = {"SERVICE": (COMPUTE,), "RECORD_TYPE": ("Usage",)}
        self.assertEqual(
            AwsCli(host, StartedCommands()).cost_rows("account-one", kinds, ("USAGE_TYPE", "OPERATION"), DAYS),
            [
                AwsCost(box, 432.0, "Hrs", 86.4),
                AwsCost(box, 288.0, "Hrs", 57.6),
                AwsCost(other, 1.5, "N/A", 0.15),
                AwsCost(other, 2.0, "Hrs", 0.2),
            ],
        )

    def test_a_bill_of_another_shape_is_unexpected(self) -> None:
        """A metric that isn't there fails the bill, and is named by its place."""
        group = {"Keys": ["EU-EBS:VolumeUsage.gp3"], "Metrics": {"UsageQuantity": {"Amount": "1", "Unit": "GB-Mo"}}}
        argv = cost_and_usage("EC2 - Other", ["Usage"], ["USAGE_TYPE"])
        host, _ = self.host([answer(argv, {"ResultsByTime": [{"Groups": [group]}]})])
        place = r"aws ce get-cost-and-usage\.ResultsByTime\[0\]\.Groups\[0\]\.Metrics\.NetAmortizedCost"
        with self.assertRaisesRegex(UnexpectedResponse, rf"^unexpected answer: {place} is missing$"):
            kinds = {"SERVICE": ("EC2 - Other",), "RECORD_TYPE": ("Usage",)}
            AwsCli(host, StartedCommands()).cost_rows("account-one", kinds, ("USAGE_TYPE",), DAYS)

    def test_a_group_without_a_value_for_each_dimension_is_unexpected(self) -> None:
        """A usage type alone, where its operation was asked for too, or no name at all."""
        dimensions = ("USAGE_TYPE", "OPERATION")
        argv = cost_and_usage(COMPUTE, ["Usage"], dimensions)
        kinds = {"SERVICE": (COMPUTE,), "RECORD_TYPE": ("Usage",)}
        place = r"aws ce get-cost-and-usage\.ResultsByTime\[0\]\.Groups\[0\]\.Keys"
        for keys in (["EU-BoxUsage:m6i.xlarge"], [], ["EU-BoxUsage:m6i.xlarge", "RunInstances", "EU"]):
            with self.subTest(keys=keys):
                host, _ = self.host([answer(argv, {"ResultsByTime": [cost_month([(keys, "720", "Hrs", "144")])]})])
                message = rf"^unexpected answer: {place} is not one value for each dimension$"
                with self.assertRaisesRegex(UnexpectedResponse, message):
                    AwsCli(host, StartedCommands()).cost_rows("account-one", kinds, dimensions, DAYS)

    def test_cost_explorers_own_limit_is_a_throttle(self) -> None:
        """Its LimitExceededException is tried again, as every throttled call is."""
        argv = cost_and_usage("EC2 - Other", ["Usage"], ["USAGE_TYPE"])
        limited = "An error occurred (LimitExceededException) when calling the GetCostAndUsage operation: ..."
        host, runner = self.host([failing(argv, limited), answer(argv, {"ResultsByTime": []})])
        kinds = {"SERVICE": ("EC2 - Other",), "RECORD_TYPE": ("Usage",)}
        self.assertEqual(AwsCli(host, StartedCommands()).cost_rows("account-one", kinds, ("USAGE_TYPE",), DAYS), [])
        self.assertEqual(len(runner.argvs), 2)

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


class UnusedTest(CloudTestCase):
    """What may be charged for though nothing uses it."""

    def test_each_list_is_read_as_its_records(self) -> None:
        """Each kind has a command of its own, and a key its records are under."""
        for command, key, read in (
            (("ec2", "describe-addresses"), "Addresses", AwsCli.addresses),
            (("elbv2", "describe-load-balancers"), "LoadBalancers", AwsCli.balancers),
            (("elb", "describe-load-balancers"), "LoadBalancerDescriptions", AwsCli.classic_balancers),
            (("ec2", "describe-nat-gateways"), "NatGateways", AwsCli.nat_gateways),
            (("ec2", "describe-route-tables"), "RouteTables", AwsCli.route_tables),
            (("ec2", "describe-capacity-reservations"), "CapacityReservations", AwsCli.capacity_reservations),
        ):
            with self.subTest(command):
                argv = aws(*command, "--region", "eu-west-1")
                host, _ = self.host([answer(argv, {key: [{"Name": "one"}, {"Name": "two"}]})])
                records = read(AwsCli(host, StartedCommands()), "eu-west-1")
                self.assertEqual([record.text("Name") for record in records], ["one", "two"])

    def test_the_keys_of_a_vpn_connections_tunnels_are_never_kept(self) -> None:
        """AWS gives them with the connection, so only the fields that are used are taken from its answer."""
        fields = "VpnConnectionId: VpnConnectionId, State: State, VpnConcentratorId: VpnConcentratorId"
        query = f"{{VpnConnections: VpnConnections[].{{{fields}, TunnelBandwidth: Options.TunnelBandwidth}}}}"
        argv = aws("ec2", "describe-vpn-connections", "--query", query, "--region", "eu-west-1")
        host, _ = self.host([answer(argv, {"VpnConnections": [{"VpnConnectionId": "vpn-1"}]})])
        (record,) = AwsCli(host, StartedCommands()).vpn_connections("eu-west-1")
        self.assertEqual(record.text("VpnConnectionId"), "vpn-1")


class MetricTotalsTest(CloudTestCase):
    """What a series' periods add up to."""

    WINDOW = Window(datetime(2026, 1, 4, 9, tzinfo=timezone.utc), datetime(2026, 1, 5, 9, tzinfo=timezone.utc))

    def series(self, number: int) -> CloudWatchSeries:
        """Name the series of a VPN connection's tunnels, of which the sum of each day is asked."""
        return CloudWatchSeries("AWS/VPN", "TunnelState", (("VpnId", f"vpn-{number}"),), 86400, "Sum")

    def call(self, numbers: range, results: Sequence[Dict[str, object]]) -> Call:
        """Make the GetMetricData call that asks for connections' tunnels, and its answer."""
        series = [self.series(number) for number in numbers]
        options = ("--query", METRIC_TOTALS, "--region", "eu-west-1")
        argv = get_metric_data(series, "2026-01-04T09:00:00Z", "2026-01-05T09:00:00Z", *options)
        return answer(argv, {"MetricDataResults": list(results)})

    def totals(self, calls: Sequence[Call], series: int) -> List[object]:
        """Read so many connections' tunnels through calls; a failure comes as its text."""
        host, _ = self.host(calls)
        asked = [self.series(number) for number in range(series)]
        found = AwsCli(host, StartedCommands()).metric_totals("eu-west-1", asked, self.WINDOW)
        return [each if isinstance(each, MetricTotals) else str(each) for each in found]

    def test_each_metric_has_its_own_totals(self) -> None:
        """CloudWatch may give them in another order than they were asked."""
        results: List[Dict[str, object]] = [
            {"Id": "m1", "StatusCode": "Complete", "Periods": 24, "Sum": 30.0, "Least": 1.0},
            {"Id": "m0", "StatusCode": "Complete", "Periods": 24, "Sum": 0.0, "Least": 0.0},
        ]
        totals = self.totals([self.call(range(2), results)], 2)
        self.assertEqual(totals, [MetricTotals(24, 0.0, 0.0), MetricTotals(24, 30.0, 1.0)])

    def test_the_pages_of_a_metric_add_up(self) -> None:
        """Twenty hours and four, whose lowest figures are 2 and 1: 24 hours, 40 + 6 = 46, and 1."""
        results: List[Dict[str, object]] = [
            {"Id": "m0", "StatusCode": "PartialData", "Periods": 20, "Sum": 40.0, "Least": 2.0},
            {"Id": "m0", "StatusCode": "Complete", "Periods": 4, "Sum": 6.0, "Least": 1.0},
            {"Id": "m0", "StatusCode": "Complete", "Periods": 0, "Sum": 0, "Least": None},
        ]
        self.assertEqual(self.totals([self.call(range(1), results)], 1), [MetricTotals(24, 46.0, 1.0)])

    def test_a_metric_with_no_figures_has_none(self) -> None:
        """Nothing was reported in any hour."""
        results: List[Dict[str, object]] = [
            {"Id": "m0", "StatusCode": "Complete", "Periods": 0, "Sum": 0, "Least": None}
        ]
        self.assertEqual(self.totals([self.call(range(1), results)], 1), [MetricTotals(0, 0.0, 0.0)])

    def test_a_metric_that_is_not_given_fails_alone(self) -> None:
        """One is refused, one has no answer, and one is read."""
        results: List[Dict[str, object]] = [
            {"Id": "m0", "StatusCode": "Forbidden", "Periods": 0, "Sum": 0, "Least": None},
            {"Id": "m2", "StatusCode": "Complete", "Periods": 24, "Sum": 24.0, "Least": 1.0},
            {"Id": "m3", "StatusCode": "InternalError", "Periods": 0, "Sum": 0, "Least": None},
        ]
        self.assertEqual(
            self.totals([self.call(range(4), results)], 4),
            [
                "CloudWatch gave no figures (Forbidden)",
                "CloudWatch gave no figures",
                MetricTotals(24, 24.0, 1.0),
                "CloudWatch gave no figures (InternalError)",
            ],
        )

    def test_a_result_that_cannot_be_read_leaves_out_only_its_metric(self) -> None:
        """One with no sum, one with no status, one that names no metric, so that m2 has none, and one that is read."""
        results: List[Dict[str, object]] = [
            {"Id": "m0", "StatusCode": "Complete", "Periods": 24, "Sum": None, "Least": 0.0},
            {"Id": "m1", "StatusCode": 1, "Periods": 24, "Sum": 24.0, "Least": 1.0},
            {"Id": None, "StatusCode": "Complete", "Periods": 24, "Sum": 24.0, "Least": 1.0},
            {"Id": "m3", "StatusCode": "Complete", "Periods": 24, "Sum": 24.0, "Least": 1.0},
        ]
        result = "unexpected answer: aws cloudwatch get-metric-data.MetricDataResults"
        self.assertEqual(
            self.totals([self.call(range(4), results)], 4),
            [
                f"{result}[0].Sum is missing",
                f"{result}[1].StatusCode is not a text",
                "CloudWatch gave no figures",
                MetricTotals(24, 24.0, 1.0),
            ],
        )

    def test_a_call_that_fails_leaves_out_only_its_metrics(self) -> None:
        """The hundred of the first call; the next one is read by the second."""
        refused = failing(self.call(range(100), []).argv, "An error occurred (AccessDenied)")
        last: List[Dict[str, object]] = [
            {"Id": "m0", "StatusCode": "Complete", "Periods": 24, "Sum": 50.0, "Least": 0.0}
        ]
        totals = self.totals([refused, self.call(range(100, 101), last)], 101)
        self.assertEqual(totals, [*["access denied"] * 100, MetricTotals(24, 50.0, 0.0)])

    def test_no_metric_asks_nothing(self) -> None:
        """A region with nothing to ask for makes no call."""
        self.assertEqual(self.totals([], 0), [])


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
            "AvailabilityZones": [{"ZoneName": "eu-west-1a"}, {"ZoneName": "eu-west-1b"}],
            "SecurityGroups": ["sg-one", "sg-two"],
            "CreatedTime": "2026-01-05T09:00:00.120000+00:00",
        }
        outpost = {"ZoneName": "eu-west-1a", "OutpostId": "op-one"}
        placed = {**record, "LoadBalancerArn": "arn-two", "AvailabilityZones": [outpost]}
        local = {**record, "LoadBalancerArn": "arn-three", "AvailabilityZones": [{"ZoneName": "eu-west-1-abc-1a"}]}
        odd = {key: value for key, value in record.items() if key != "VpcId"}
        others = [{"LoadBalancerArn": f"arn-{kind}", "Type": kind} for kind in ("network", "gateway")]
        listing = answer(self.elb("describe-load-balancers"), {"LoadBalancers": [record, *others, odd, placed, local]})
        found = self.cli(listing).app_balancers("eu-west-1")
        one = AppBalancer(
            arn="arn-one",
            state="active",
            scheme="internal",
            vpc="vpc-one",
            addresses="ipv4",
            sites=frozenset(("eu-west-1",)),
            security_groups=frozenset(("sg-one", "sg-two")),
            created="2026-01-05T09:00:00.120000+00:00",
        )
        two = replace(one, arn="arn-two", sites=frozenset(("op-one",)))
        three = replace(one, arn="arn-three", sites=frozenset(("eu-west-1-abc-1",)))
        self.assertEqual(found.read, (one, two, three))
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
        """How an HTTPS listener checks its clients, and what each does with a request no rule takes."""
        https = {
            "ListenerArn": "listener-one",
            "Port": 443,
            "Protocol": "HTTPS",
            "MutualAuthentication": {
                "Mode": "verify",
                "TrustStoreArn": "store-one",
                "IgnoreClientCertificateExpiry": False,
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
                AppListener("listener-one", 443, "HTTPS", ("verify", "store-one", "False"), (not_found,)),
                AppListener("listener-two", 80, "HTTP", (), (redirect, ListenerAction("forward", ()))),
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
