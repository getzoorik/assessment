"""AWS's load balancers of EKS Ingresses, read for a shared one."""

import unittest
from dataclasses import replace
from datetime import datetime, timezone
from typing import Dict, List, Mapping, Sequence, Tuple, Union

from tests.replay.recording import Call
from tests.unit.clis import CloudTestCase, WatchingRunner, answer, aws, failing, get_metric_data
from tests.unit.test_balancer_prices import price_call
from zoorik.cloud.aws import (
    METRIC_TOTALS,
    AppListener,
    AwsCli,
    CloudWatchSeries,
    InboundRule,
    ListenerAction,
    ListenerRule,
    RuleCondition,
    SecurityGroup,
)
from zoorik.cloud.started import StartedCommands
from zoorik.errors import UnexpectedResponse
from zoorik.kubernetes.aws_balancers import AwsBalancers, hosts_of, let_in, limits_of, redirect_of, takes_all
from zoorik.kubernetes.balancers import Limits, Shared
from zoorik.pricing.balancer_prices import BalancerPrices
from zoorik.pricing.price_list import PriceList
from zoorik.savings import Place, Saving

REGION = "us-east-1"
ACCOUNT = "account-one"
PLACE = Place("aws", ACCOUNT, REGION, "cluster-one")
NOW = datetime(2026, 1, 15, 9, 30, tzinfo=timezone.utc)
# The last 14 whole days before NOW, 336 hours.
FROM, TO = "2026-01-01T00:00:00Z", "2026-01-15T00:00:00Z"
OLD, NEW = "2025-06-01T08:00:00.000000+00:00", "2026-01-14T08:00:00.000000+00:00"
QUOTAS = {"listeners": 50, "rules": 100, "certificates": 25, "target-groups": 100, "targets": 1000}
USAGE = (("LoadBalancerUsage", "Hrs", "0.0225"), ("LCUUsage", "LCU-Hrs", "0.008"))
DENIED = "An error occurred (AccessDenied) when calling an operation: not authorized to perform it"
# What counts the requests that targets took, and those the load balancer answered itself.
METRICS = (
    "RequestCount",
    "HTTP_Fixed_Response_Count",
    "HTTPCode_ELB_3XX_Count",
    "HTTPCode_ELB_4XX_Count",
    "HTTPCode_ELB_5XX_Count",
)
NOT_FOUND = {"Type": "fixed-response", "FixedResponseConfig": {"ContentType": "text/plain", "StatusCode": "404"}}
# What a load balancer answers a read with, or the error it fails with.
Answer = Union[object, Exception]


def arn_of(name: str) -> str:
    """Give the ARN of a load balancer."""
    return f"arn:aws:elasticloadbalancing:{REGION}:1:loadbalancer/app/{name}/1"


def tags_of(tags: Mapping[str, str]) -> List[Dict[str, str]]:
    """Write tags as AWS does."""
    return [{"Key": key, "Value": value} for key, value in tags.items()]


def rule_for(priority: int, *conditions: Dict[str, object]) -> Dict[str, object]:
    """Make one rule that forwards what its conditions take."""
    forward = [{"Type": "forward", "TargetGroupArn": "group-one"}]
    return {"Priority": str(priority), "IsDefault": False, "Conditions": list(conditions), "Actions": forward}


def for_host(*hosts: str) -> Dict[str, object]:
    """Make a rule's condition on hosts."""
    return {"Field": "host-header", "HostHeaderConfig": {"Values": list(hosts)}}


def for_path(*paths: str) -> Dict[str, object]:
    """Make a rule's condition on paths."""
    return {"Field": "path-pattern", "PathPatternConfig": {"Values": list(paths)}}


class Alb:
    """A made-up load balancer of the Ingress web/<name>: an HTTPS listener with one rule, for the host <name>.com."""

    def __init__(self, name: str) -> None:
        """Make the load balancer as its controller does, with a security group of its own."""
        self.name = name
        self.arn = arn_of(name)
        self.record: Dict[str, object] = {
            "LoadBalancerArn": self.arn,
            "Type": "application",
            "State": {"Code": "active"},
            "Scheme": "internet-facing",
            "VpcId": "vpc-one",
            "IpAddressType": "ipv4",
            "AvailabilityZones": [{"ZoneName": "us-east-1a"}, {"ZoneName": "us-east-1b"}],
            "SecurityGroups": [f"sg-{name}", "sg-backend"],
            "CreatedTime": OLD,
        }
        self.tags = {"elbv2.k8s.aws/cluster": "cluster-one", "ingress.k8s.aws/stack": f"web/{name}"}
        self.group_tags = {"elbv2.k8s.aws/cluster": "cluster-one"}
        self.sources = ["0.0.0.0/0"]
        self.prefix_lists: List[Dict[str, str]] = []
        self.firewall: Answer = {"acl": None}
        self.listener: Dict[str, object] = {
            "ListenerArn": f"listener-{name}",
            "Port": 443,
            "Protocol": "HTTPS",
            "MutualAuthentication": {"Mode": "off"},
            "DefaultActions": [NOT_FOUND],
        }
        self.rules = [rule_for(1, for_host(f"{name}.com"), for_path("/*"))]
        self.certificates = [f"cert-{name}"]
        self.targets = 2
        self.requests = 0.0

    @property
    def security_group(self) -> Dict[str, object]:
        """Give the security group its controller made for it."""
        ranges = [{"CidrIp": source} for source in self.sources]
        port = self.listener["Port"]
        opened: List[Dict[str, object]] = [
            {"IpProtocol": "tcp", "FromPort": port, "ToPort": port, "IpRanges": ranges},
            {"IpProtocol": "tcp", "FromPort": port, "ToPort": port, "PrefixListIds": self.prefix_lists},
        ]
        return {"GroupId": f"sg-{self.name}", "Tags": tags_of(self.group_tags), "IpPermissions": opened}

    def calls(self) -> List[Call]:
        """Give what each of its own reads answers."""
        arn, listener = self.arn, f"listener-{self.name}"
        acl = ("wafv2", "get-web-acl-for-resource", "--resource-arn", arn, "--query", "{acl: WebACL.ARN}")
        default = {"Priority": "default", "IsDefault": True, "Conditions": [], "Actions": [NOT_FOUND]}
        targets = [{"Target": {"Id": f"i-{index}"}} for index in range(self.targets)]
        certificates = [{"CertificateArn": each, "IsDefault": False} for each in self.certificates]
        firewall = aws(*acl, "--region", REGION)
        return [
            failing(firewall, DENIED) if isinstance(self.firewall, Exception) else answer(firewall, self.firewall),
            answer(elb("describe-listeners", "--load-balancer-arn", arn), {"Listeners": [self.listener]}),
            answer(elb("describe-rules", "--listener-arn", listener), {"Rules": [default, *self.rules]}),
            answer(elb("describe-listener-certificates", "--listener-arn", listener), {"Certificates": certificates}),
            answer(
                elb("describe-target-health", "--target-group-arn", f"group-{self.name}"),
                {"TargetHealthDescriptions": targets},
            ),
        ]


def elb(*args: str) -> List[str]:
    """Give an Elastic Load Balancing command."""
    return aws("elbv2", *args, "--region", REGION)


def listing(albs: Sequence[Alb], *more: Dict[str, object]) -> Call:
    """Give the region's load balancers: albs, and more records."""
    return answer(elb("describe-load-balancers"), {"LoadBalancers": [*(alb.record for alb in albs), *more]})


def tagging(albs: Sequence[Alb]) -> Call:
    """Give the tags of load balancers."""
    tags = [{"ResourceArn": alb.arn, "Tags": tags_of(alb.tags)} for alb in albs]
    return answer(elb("describe-tags", "--resource-arns", *(alb.arn for alb in albs)), {"TagDescriptions": tags})


def grouping(albs: Sequence[Alb]) -> Call:
    """Give the target group of each load balancer."""
    groups = [{"TargetGroupArn": f"group-{alb.name}", "LoadBalancerArns": [alb.arn]} for alb in albs]
    return answer(elb("describe-target-groups"), {"TargetGroups": groups})


def securing(albs: Sequence[Alb]) -> Call:
    """Give the region's security groups: each load balancer's own, and the one they share for their targets."""
    tags = tags_of({"elbv2.k8s.aws/cluster": "cluster-one", "elbv2.k8s.aws/resource": "backend-sg"})
    groups: List[Dict[str, object]] = [{"GroupId": "sg-backend", "Tags": tags, "IpPermissions": []}]
    groups += (
        {"GroupId": name, "IpPermissions": [{"IpProtocol": "tcp", "FromPort": 1, "ToPort": 999, "IpRanges": []}]}
        for name in ("sg-one", "sg-two")
    )
    argv = aws("ec2", "describe-security-groups", "--region", REGION)
    return answer(argv, {"SecurityGroups": [*groups, *(alb.security_group for alb in albs)]})


def requesting(albs: Sequence[Alb]) -> Call:
    """Give the requests of load balancers over the 14 days, all of them among those a target took."""
    asked = [(alb, metric) for alb in albs for metric in METRICS]
    sums = [alb.requests if metric == "RequestCount" else 0.0 for alb, metric in asked]
    return request_call(albs, requests_of(sums))


def requests_of(sums: Sequence[float]) -> List[Dict[str, object]]:
    """Give what CloudWatch answers for some series, in the order they were asked for: what each adds up to."""
    return [
        {"Id": f"m{index}", "StatusCode": "Complete", "Periods": 14, "Sum": each, "Least": 0.0}
        for index, each in enumerate(sums)
    ]


def request_call(albs: Sequence[Alb], results: Sequence[Dict[str, object]]) -> Call:
    """Give the read of load balancers' requests over the 14 days, and its answer."""
    series = [
        CloudWatchSeries("AWS/ApplicationELB", metric, (("LoadBalancer", f"app/{alb.name}/1"),), 86400, "Sum")
        for alb in albs
        for metric in METRICS
    ]
    options = ("--query", METRIC_TOTALS, "--region", REGION)
    return answer(get_metric_data(series, FROM, TO, *options), {"MetricDataResults": list(results)})


def quotas(changes: Mapping[str, int]) -> Call:
    """Give the account's quotas, with changes."""
    limits = [
        {"Name": f"{what}-per-application-load-balancer", "Max": str(most)}
        for what, most in {**QUOTAS, **changes}.items()
    ]
    return answer(elb("describe-account-limits"), {"Limits": limits})


class AwsBalancersTest(CloudTestCase):
    """AwsBalancers, on a made-up account."""

    def shared(self, calls: Sequence[Call], *places: Place) -> Tuple[Shared, WatchingRunner]:
        """Count the shared load balancers of some clusters, cluster-one when none is given."""
        host, runner = self.host(calls)
        aws_cli = AwsCli(host, StartedCommands())
        balancers = AwsBalancers(aws_cli, BalancerPrices(PriceList(aws_cli)), NOW)
        return balancers.shared(places or (PLACE,), lambda done, total: None), runner

    def region(self, albs: Sequence[Alb], alike: Sequence[Alb], **limits: int) -> List[Call]:
        """Give the region's reads: albs are its load balancers, and alike those with another one to share with."""
        old = [alb for alb in alike if alb.record["CreatedTime"] != NEW]
        return [
            listing(albs),
            tagging(albs),
            grouping(albs),
            securing(albs),
            *([requesting(old)] if old else []),
            quotas(limits),
            price_call(REGION, USAGE),
        ]

    def names(self, *albs: Alb, **limits: int) -> List[str]:
        """Read load balancers, each of them in full, and name the Ingresses that share one."""
        calls = [*self.region(albs, albs, **limits), *(call for alb in albs for call in alb.calls())]
        shared, _ = self.shared(calls)
        return [f"{item.place.namespace}/{item.name}" for saving in shared.savings for item in saving.items]

    def test_three_load_balancers_become_one(self) -> None:
        """Three Ingresses of a cluster with a load balancer each: 2 x 0.0225 x 730 = $32.85, $10.95 for each."""
        albs = [Alb(name) for name in "abc"]
        calls = [*self.region(albs, albs), *(call for alb in albs for call in alb.calls())]
        shared, _ = self.shared(calls)
        (saving,) = shared.savings
        self.assertEqual([item.name for item in saving.items], ["a", "b", "c"])
        self.assertEqual([round(item.dollars, 4) for item in saving.items], [10.95] * 3)
        self.assertEqual({item.place for item in saving.items}, {replace(PLACE, namespace="web")})
        self.assertEqual((saving.month, saving.unread), (33, ()))
        self.assertEqual(shared.taken, frozenset(alb.arn for alb in albs))

    def test_what_is_not_an_ingress_of_the_cluster_is_left_out(self) -> None:
        """A group's load balancer, another cluster's, one with no tags, and one that doesn't serve: none is read."""
        albs = [Alb(name) for name in "abcdef"]
        albs[2].tags["ingress.k8s.aws/stack"] = "group-one"
        albs[3].tags["elbv2.k8s.aws/cluster"] = "cluster-two"
        albs[4].tags = {"eks:eks-cluster-name": "cluster-one"}
        albs[5].record["State"] = {"Code": "failed"}
        calls = [listing(albs), tagging(albs[:5])]
        calls += self.region(albs, albs[:2])[2:]
        calls += (call for alb in albs[:2] for call in alb.calls())
        shared, _ = self.shared(calls)
        self.assertEqual(shared.taken, frozenset(alb.arn for alb in albs[:2]))

    def test_the_load_balancers_of_auto_mode_share_too(self) -> None:
        """Its controller writes the same on tags of its own: 0.0225 x 730 = $16.425, $8.2125 for each of the two.

        A group's load balancer, and the one of an Ingress of the other controller, have no other one to share with.
        """
        albs = [Alb(name) for name in "abcd"]
        for alb in (albs[0], albs[1], albs[3]):
            alb.tags = {"eks:eks-cluster-name": "cluster-one", "ingress.eks.amazonaws.com/stack": f"web/{alb.name}"}
        albs[3].tags["ingress.eks.amazonaws.com/stack"] = "group-one"
        calls = [*self.region(albs, albs[:2]), *(call for alb in albs[:2] for call in alb.calls())]
        (saving,) = self.shared(calls)[0].savings
        self.assertEqual([(item.name, round(item.dollars, 4)) for item in saving.items], [("a", 8.2125), ("b", 8.2125)])

    def test_a_load_balancer_with_the_tags_of_both_controllers_counts_once(self) -> None:
        """Somebody wrote the second pair of tags on two: one goes, 0.0225 x 730 = $16.425, $8.2125 for each."""
        albs = [Alb(name) for name in "ab"]
        for alb in albs:
            alb.tags["eks:eks-cluster-name"] = "cluster-one"
            alb.tags["ingress.eks.amazonaws.com/stack"] = f"web/{alb.name}"
        calls = [*self.region(albs, albs), *(call for alb in albs for call in alb.calls())]
        (saving,) = self.shared(calls)[0].savings
        self.assertEqual([round(item.dollars, 4) for item in saving.items], [8.2125] * 2)

    def test_each_controller_shares_its_own(self) -> None:
        """Two of each: each pair saves 0.0225 x 730 / 2 = $8.2125 an Ingress, and the four don't become one."""
        albs = [Alb(name) for name in "abcd"]
        for alb in albs[2:]:
            alb.tags = {"eks:eks-cluster-name": "cluster-one", "ingress.eks.amazonaws.com/stack": f"web/{alb.name}"}
        calls = [*self.region(albs, albs), *(call for alb in albs for call in alb.calls())]
        (saving,) = self.shared(calls)[0].savings
        self.assertEqual([round(item.dollars, 4) for item in saving.items], [8.2125] * 4)

    def test_an_impaired_load_balancer_is_read(self) -> None:
        """It serves, and it costs its fee."""
        one, other = Alb("a"), Alb("b")
        other.record["State"] = {"Code": "active_impaired"}
        self.assertEqual(self.names(one, other), ["web/a", "web/b"])

    def test_nothing_more_is_read_for_one_with_no_other_to_share_with(self) -> None:
        """Two in two networks: the list and the tags are all that is read, and there is no row."""
        one, other = Alb("a"), Alb("b")
        other.record["VpcId"] = "vpc-two"
        shared, runner = self.shared([listing([one, other]), tagging([one, other])])
        self.assertEqual(shared, Shared((), frozenset()))
        self.assertEqual(len(runner.runs), 2)

    def test_nothing_more_is_read_for_one_each_in_two_clusters(self) -> None:
        """A group's Ingresses are one cluster's."""
        one, other = Alb("a"), Alb("b")
        other.tags["elbv2.k8s.aws/cluster"] = "cluster-two"
        places = (PLACE, replace(PLACE, cluster="cluster-two"))
        shared, runner = self.shared([listing([one, other]), tagging([one, other])], *places)
        self.assertEqual((shared.savings, len(runner.runs)), ((), 2))

    def test_two_networks_of_a_cluster_share_one_each(self) -> None:
        """Two pairs: each saves 0.0225 x 730 / 2 = $8.2125 an Ingress."""
        albs = [Alb(name) for name in "abcd"]
        for alb in albs[2:]:
            alb.record["VpcId"] = "vpc-two"
        calls = [*self.region(albs, albs), *(call for alb in albs for call in alb.calls())]
        (saving,) = self.shared(calls)[0].savings
        self.assertEqual([round(item.dollars, 4) for item in saving.items], [8.2125] * 4)

    def test_where_a_load_balancer_is_keeps_it_apart(self) -> None:
        """Its scheme, network and kind of addresses, and whether it is in the region, a Local Zone or an Outpost."""
        for field, value in (
            ("Scheme", "internal"),
            ("VpcId", "vpc-two"),
            ("IpAddressType", "dualstack"),
            ("AvailabilityZones", [{"ZoneName": "us-east-1-bos-1a"}]),
            ("AvailabilityZones", [{"ZoneName": "us-east-1a", "OutpostId": "op-one"}]),
        ):
            with self.subTest(value):
                one, two, other = Alb("a"), Alb("b"), Alb("c")
                other.record[field] = value
                albs = [one, two, other]
                calls = [*self.region(albs, albs[:2]), *one.calls(), *two.calls()]
                shared, _ = self.shared(calls)
                self.assertEqual(shared.taken, frozenset((one.arn, two.arn)))

    def test_what_guards_a_load_balancer_keeps_it_apart(self) -> None:
        """Its web ACL, and where its security groups let a port of both be reached from."""
        guarded, closed, secured = (Alb("b") for _ in range(3))
        guarded.firewall = {"acl": "acl-one"}
        closed.sources = ["10.0.0.0/8"]
        secured.record["SecurityGroups"] = ["sg-one"]
        for other in (guarded, closed, secured):
            with self.subTest(vars(other)):
                self.assertEqual(self.names(Alb("a"), other), [])

    def test_security_groups_that_let_the_same_in(self) -> None:
        """Two may share behind one of the customer's own, behind two, and where the controller made one's."""
        for groups in (("sg-one", "sg-one"), ("sg-one", "sg-two"), ("sg-a", "sg-b")):
            with self.subTest(groups):
                one, other = Alb("a"), Alb("b")
                one.record["SecurityGroups"], other.record["SecurityGroups"] = [groups[0]], [groups[1]]
                other.group_tags = {}
                self.assertEqual(self.names(one, other), ["web/a", "web/b"])

    def test_how_a_listener_checks_its_clients_keeps_it_apart(self) -> None:
        """Whether it does, by which trust store, and whether a certificate may be out of date."""
        check = {"Mode": "verify", "TrustStoreArn": "store-one"}
        for client, found in (
            (None, 0),
            ({**check, "Mode": "passthrough"}, 0),
            ({**check, "TrustStoreArn": "store-two"}, 0),
            ({**check, "IgnoreClientCertificateExpiry": True}, 0),
            ({**check, "IgnoreClientCertificateExpiry": False, "AdvertiseTrustStoreCaNames": "on"}, 2),
        ):
            with self.subTest(client):
                one, other = Alb("a"), Alb("b")
                one.listener["MutualAuthentication"], other.listener["MutualAuthentication"] = check, client
                self.assertEqual(len(self.names(one, other)), found)

    def test_a_listener_that_does_not_check_its_clients(self) -> None:
        """One that says so, with any other setting, and one that says nothing are the same."""
        for client in (None, {}, {"Mode": "off", "IgnoreClientCertificateExpiry": False}):
            with self.subTest(client):
                other = Alb("b")
                other.listener["MutualAuthentication"] = client
                self.assertEqual(self.names(Alb("a"), other), ["web/a", "web/b"])

    def test_clients_certificates_are_checked_on_two_ports(self) -> None:
        """Three that check them on a port each: two become one, and the third stays. All three do when none checks."""
        for mode, found in (("verify", 2), ("passthrough", 3)):
            with self.subTest(mode):
                albs = [Alb(name) for name in "abc"]
                for index, alb in enumerate(albs):
                    alb.listener["Port"] = 443 + index
                    alb.listener["MutualAuthentication"] = {"Mode": mode}
                self.assertEqual(len(self.names(*albs)), found)

    def test_the_rules_of_a_security_group_the_controller_makes(self) -> None:
        """Two ports reached from 40 places each are 80 of 60 rules; a prefix list counts for 60 of them.

        Security groups of the customer's own get no rule from the controller.
        """
        many = [f"10.0.{index}.0/24" for index in range(40)]
        for sources, lists in ((many, []), (["0.0.0.0/0"], [{"PrefixListId": "pl-one"}])):
            for tags in ({"elbv2.k8s.aws/cluster": "one"}, {"eks:eks-cluster-name": "one"}, {"team": "web"}):
                with self.subTest(lists=lists, tags=tags):
                    one, other = Alb("a"), Alb("b")
                    other.listener["Port"] = 8443
                    for alb in (one, other):
                        alb.sources, alb.prefix_lists = sources, lists
                        alb.group_tags = tags
                    self.assertEqual(len(self.names(one, other)), 2 if "team" in tags else 0)

    def test_plain_http_and_https_on_one_port(self) -> None:
        """A port has one protocol; an HTTP listener has no certificates to ask for."""
        one, other = Alb("a"), Alb("b")
        for alb in (one, other):
            del alb.listener["MutualAuthentication"]
        other.listener["Protocol"] = "HTTP"
        calls = [*self.region([one, other], [one, other]), *one.calls(), *other.calls()]
        shared, runner = self.shared(calls)
        self.assertEqual(shared.savings, ())
        self.assertNotIn(elb("describe-listener-certificates", "--listener-arn", "listener-b"), runner.argvs)

    def test_what_one_set_of_settings_gives_to_all_keeps_no_load_balancer_apart(self) -> None:
        """Its zones of the region, its tags, its TLS policy, and the namespace of the Ingress; the others aren't read.

        One goes: 0.0225 x 730 = $16.425, $8.2125 for each.
        """
        zoned, tagged, policy, elsewhere = (Alb("b") for _ in range(4))
        zoned.record["AvailabilityZones"] = [{"ZoneName": "us-east-1c"}]
        tagged.tags["team"] = "shop"
        policy.listener["SslPolicy"] = "policy-two"
        elsewhere.tags["ingress.k8s.aws/stack"] = "shop/b"
        for other in (zoned, tagged, policy, elsewhere):
            with self.subTest(vars(other)):
                albs = [Alb("a"), other]
                calls = [*self.region(albs, albs), *(call for alb in albs for call in alb.calls())]
                (saving,) = self.shared(calls)[0].savings
                self.assertEqual([round(item.dollars, 4) for item in saving.items], [8.2125] * 2)

    def test_the_quotas_of_the_account_count(self) -> None:
        """One rule, one certificate, one target group and two targets each: one less than both together is too few."""
        for what, most in (("rules", 2), ("certificates", 2), ("target-groups", 2), ("targets", 4), ("listeners", 1)):
            with self.subTest(what):
                self.assertEqual(len(self.names(Alb("a"), Alb("b"), **{what: most})), 2)
                self.assertEqual(self.names(Alb("a"), Alb("b"), **{what: most - 1}), [])

    def test_the_requests_of_the_14_days(self) -> None:
        """6 rules each, with 1,209,600 requests in 336 hours, 3,600 an hour: 12 rules, 2 beyond the 10 free ones.

        2 x 3,600 x 2 = 14,400 of the 3,600,000 a unit holds: 0.004 units x $0.008 x 730 = $0.02336, off $16.425.
        """
        one, other = Alb("a"), Alb("b")
        for alb in (one, other):
            alb.rules = [rule_for(index + 1, for_host(f"{alb.name}{index}.com")) for index in range(6)]
            alb.requests = 1209600.0
        shared, _ = self.shared([*self.region([one, other], [one, other]), *one.calls(), *other.calls()])
        (saving,) = shared.savings
        self.assertAlmostEqual(sum(item.dollars for item in saving.items), 16.40164)

    def measured(self, albs: Sequence[Alb], results: Sequence[Dict[str, object]]) -> Saving:
        """Count the shared load balancers of albs, of whose requests CloudWatch answers results."""
        found = request_call(albs, results)
        reads = [found if each == requesting(albs) else each for each in self.region(albs, albs)]
        (saving,) = self.shared([*reads, *(call for alb in albs for call in alb.calls())])[0].savings
        return saving

    def test_the_requests_a_load_balancer_answers_itself(self) -> None:
        """The same, with a fifth of each one's 1,209,600 requests in each of the five metrics: 241,920."""
        one, other = Alb("a"), Alb("b")
        for alb in (one, other):
            alb.rules = [rule_for(index + 1, for_host(f"{alb.name}{index}.com")) for index in range(6)]
        saving = self.measured([one, other], requests_of([241920.0] * 10))
        self.assertAlmostEqual(sum(item.dollars for item in saving.items), 16.40164)

    def test_a_metric_that_is_not_given_leaves_the_requests_unread(self) -> None:
        """Left out, or not read: its load balancer would have too few requests. Eleven rules need them."""
        failed, short = requests_of([1.0] * 10), requests_of([1.0] * 9)
        failed[4]["StatusCode"] = "InternalError"
        for results, why in ((failed, " (InternalError)"), (short, "")):
            with self.subTest(why):
                one, other = Alb("a"), Alb("b")
                other.rules = [rule_for(index + 1, for_host(f"b{index}.com")) for index in range(10)]
                saving = self.measured([one, other], results)
                reason = f"requests of load balancers in us-east-1: CloudWatch gave no figures{why}"
                self.assertEqual((saving.items, saving.unread), ((), (reason,)))

    def test_the_requests_of_one_made_during_the_14_days(self) -> None:
        """All its requests count as those of its whole days, so the hours before it was made aren't idle ones.

        6 rules each, so 12, 2 beyond the 10 free ones, for 864,000 requests. Made on 4 January, it has 10 whole days,
        240 hours: 3,600 an hour. 3,600 x 2 = 7,200 of 3,600,000: 0.002 units x $0.008 x 730 = $0.01168 off $16.425.
        Made on 13 January it has one, 24 hours: 36,000 an hour, $0.1168. The other one has no requests.
        """
        for made, dollars in (("2026-01-04T08:00:00.000000+00:00", 16.41332), ("2026-01-13T23:59:59+00:00", 16.3082)):
            with self.subTest(made):
                one, other = Alb("a"), Alb("b")
                for alb in (one, other):
                    alb.rules = [rule_for(index + 1, for_host(f"{alb.name}{index}.com")) for index in range(6)]
                other.record["CreatedTime"], other.requests = made, 864000.0
                shared, _ = self.shared([*self.region([one, other], [one, other]), *one.calls(), *other.calls()])
                (saving,) = shared.savings
                self.assertAlmostEqual(sum(item.dollars for item in saving.items), dollars)

    def test_one_that_was_not_there_for_a_whole_day_has_no_requests_to_go_by(self) -> None:
        """One rule each is tried free of charge; with ten more it isn't, and how often can't be known."""
        one, other = Alb("a"), Alb("b")
        other.record["CreatedTime"] = NEW
        self.assertEqual(len(self.names(one, other)), 2)
        other.rules += (rule_for(index + 2, for_host(f"b{index}.com")) for index in range(9))
        self.assertEqual(self.names(one, other), [])

    def test_requests_that_cannot_be_read_leave_out_only_what_needs_them(self) -> None:
        """The report names them once. One rule each is tried free of charge, 0.0225 x 730 = $16.425; eleven aren't."""
        for many, month in ((1, 16), (10, 0)):
            with self.subTest(many):
                one, other = Alb("a"), Alb("b")
                other.rules = [rule_for(index + 1, for_host(f"b{index}.com")) for index in range(many)]
                reads = self.region([one, other], [one, other])
                denied = requesting([one, other])
                calls = [failing(each.argv, DENIED) if each == denied else each for each in reads]
                (saving,) = self.shared([*calls, *one.calls(), *other.calls()])[0].savings
                reason = "requests of load balancers in us-east-1: access denied"
                self.assertEqual((saving.month, saving.unread), (month, (reason,)))

    def test_hosts_are_compared_in_small_letters(self) -> None:
        """A host in capitals is the same host."""
        one, other = Alb("a"), Alb("b")
        other.rules = [rule_for(1, for_host("A.com"), for_path("/*"))]
        self.assertEqual(self.names(one, other), [])

    def test_a_default_answer_of_an_app_takes_any_host(self) -> None:
        """Two such load balancers stay apart; one goes with another whose host has a rule for every path."""
        forward = [{"Type": "forward", "TargetGroupArn": "group-one"}]
        one, other, part = Alb("a"), Alb("b"), Alb("b")
        one.listener["DefaultActions"] = forward
        self.assertEqual(len(self.names(one, other)), 2)
        part.rules = [rule_for(1, for_host("b.com"), for_path("/api"))]
        self.assertEqual(self.names(one, part), [])
        other.listener["DefaultActions"] = forward
        self.assertEqual(self.names(one, other), [])

    def test_two_that_redirect_every_request_to_the_same_place(self) -> None:
        """Each answers any host, and they share only where all of them are sent to the same place."""
        for port, found in (("443", ["web/a", "web/b"]), ("8443", [])):
            with self.subTest(port):
                one, other = Alb("a"), Alb("b")
                for alb, to in ((one, "443"), (other, port)):
                    alb.rules = []
                    alb.listener["Port"], alb.listener["Protocol"] = 80, "HTTP"
                    config = {"Protocol": "HTTPS", "Port": to, "StatusCode": "HTTP_301"}
                    alb.listener["DefaultActions"] = [{"Type": "redirect", "RedirectConfig": config}]
                self.assertEqual(self.names(one, other), found)

    def test_a_wildcard_is_not_whole(self) -> None:
        """A host of the other's that fits it would lose the requests it has no rule for, or those it has one for."""
        one, part = Alb("a"), Alb("b")
        one.rules = [rule_for(1, for_host("*.example.com"), for_path("/*"))]
        part.rules = [rule_for(1, for_host("b.example.com"), for_path("/api"))]
        self.assertEqual(self.names(one, part), [])
        part.rules = [rule_for(1, for_host("b.example.com"), for_path("/*"))]
        self.assertEqual(len(self.names(one, part)), 2)

    def test_a_region_that_cannot_be_read_is_named(self) -> None:
        """Whatever the region's own read that fails, besides the requests, its load balancers are left out."""
        albs = [Alb("a"), Alb("b")]
        reads = self.region(albs, albs)
        for failed in (each for each in reads if each != requesting(albs)):
            with self.subTest(failed.argv[1:3]):
                calls = [failing(failed.argv, DENIED) if each is failed else each for each in reads]
                shared, _ = self.shared(calls)
                (saving,) = shared.savings
                self.assertEqual(saving.unread, ("load balancers in us-east-1: access denied",))
                self.assertEqual((saving.items, shared.taken), ((), frozenset()))

    def test_a_load_balancer_that_cannot_be_read_leaves_out_only_itself(self) -> None:
        """The others become one, and it is counted with its reason: two that fail the same way are one line."""
        albs = [Alb(name) for name in "abcd"]
        for alb in albs[2:]:
            alb.firewall = PermissionError()
        calls = [*self.region(albs, albs), *(call for alb in albs for call in alb.calls())]
        shared, _ = self.shared(calls)
        (saving,) = shared.savings
        self.assertEqual([item.name for item in saving.items], ["a", "b"])
        self.assertEqual(saving.unread, ("2 load balancers in us-east-1: access denied",))

    def test_a_record_that_cannot_be_read_leaves_out_only_itself(self) -> None:
        """It is named with what is missing, and so it is when no other load balancer has one to share with."""
        for names, found in (("a", 0), ("ab", 2)):
            with self.subTest(names):
                albs = [Alb(name) for name in names]
                odd = {key: value for key, value in Alb("c").record.items() if key != "VpcId"}
                calls = [listing(albs, odd), tagging(albs)]
                if found:
                    calls += self.region(albs, albs)[2:]
                    calls += (call for alb in albs for call in alb.calls())
                (saving,) = self.shared(calls)[0].savings
                reason = "1 load balancer in us-east-1: its record can't be read: VpcId is missing"
                self.assertEqual((saving.unread, len(saving.items)), ((reason,), found))

    def test_a_security_group_that_is_not_listed(self) -> None:
        """What it lets in can't be known, so its load balancer is left out."""
        one, two, other = Alb("a"), Alb("b"), Alb("c")
        other.record["SecurityGroups"] = ["sg-unknown"]
        albs = [one, two, other]
        calls = [*self.region(albs, albs), *one.calls(), *two.calls()]
        (saving,) = self.shared(calls)[0].savings
        self.assertEqual(saving.unread, ("1 load balancer in us-east-1: its security groups can't be read",))
        self.assertEqual(len(saving.items), 2)

    def test_tags_that_cannot_be_read_leave_out_only_their_load_balancer(self) -> None:
        """It may be an Ingress's, so it is named; the others become one."""
        albs = [Alb(name) for name in "abc"]
        calls = [*self.region(albs, albs[:2]), *(call for alb in albs[:2] for call in alb.calls())]
        tags: List[Dict[str, object]] = [{"ResourceArn": alb.arn, "Tags": tags_of(alb.tags)} for alb in albs]
        tags[2]["Tags"] = [{"Value": "a tag with no key"}]
        calls[1] = answer(calls[1].argv, {"TagDescriptions": tags})
        (saving,) = self.shared(calls)[0].savings
        self.assertEqual(saving.unread, ("1 load balancer in us-east-1: its tags can't be read",))
        self.assertEqual([item.name for item in saving.items], ["a", "b"])

    def test_only_regions_with_a_cluster_are_read(self) -> None:
        """With no cluster nothing is asked for."""
        host, runner = self.host([])
        cli = AwsCli(host, StartedCommands())
        shared = AwsBalancers(cli, BalancerPrices(PriceList(cli)), NOW).shared((), lambda done, total: None)
        self.assertEqual((shared, runner.runs), (Shared((), frozenset()), []))


class ListenerRulesTest(unittest.TestCase):
    """What a rule takes."""

    ANY_PATH = RuleCondition("path-pattern", ("/*",))
    FORWARD = (ListenerAction("forward", ()),)

    def rule(self, *conditions: RuleCondition) -> ListenerRule:
        """Make a rule that forwards."""
        return ListenerRule(conditions, self.FORWARD)

    def test_the_hosts_of_a_rule(self) -> None:
        """Those it says, in small letters; any when it says none, or says them as regular expressions."""
        for rule, hosts in (
            (self.rule(RuleCondition("host-header", ("A.com", "b.com"))), {"a.com", "b.com"}),
            (self.rule(self.ANY_PATH), {"*"}),
            (self.rule(), {"*"}),
            (self.rule(RuleCondition("host-header", ())), {"*"}),
        ):
            with self.subTest(rule):
                self.assertEqual(hosts_of(rule), frozenset(hosts))

    def test_a_rule_that_takes_every_request_for_its_hosts(self) -> None:
        """One on hosts alone, or with every path; not one that also looks at a path, a header or a method."""
        host = RuleCondition("host-header", ("a.com",))
        for rule, found in (
            (self.rule(host), True),
            (self.rule(host, self.ANY_PATH), True),
            (self.rule(host, RuleCondition("path-pattern", ("/api", "*"))), True),
            (self.rule(host, RuleCondition("path-pattern", ("/",))), False),
            (self.rule(host, RuleCondition("http-header", ())), False),
            (self.rule(host, RuleCondition("http-request-method", ("/*",))), False),
        ):
            with self.subTest(rule):
                self.assertIs(takes_all(rule), found)

    def test_a_listener_that_redirects_every_request(self) -> None:
        """By its default action with no rule, or by a first rule that takes every request."""
        to = ("HTTPS", "443", "#{host}", "/#{path}", "#{query}", "HTTP_301")
        redirect = (ListenerAction("redirect", to),)
        first = ListenerRule((self.ANY_PATH,), redirect)
        for default, rules, found in (
            (redirect, (), to),
            (redirect, (self.rule(self.ANY_PATH),), ()),
            (redirect, (self.rule(RuleCondition("host-header", ("a.com",))),), ()),
            (self.FORWARD, (first, self.rule()), to),
            (self.FORWARD, (ListenerRule((), redirect),), to),
            (self.FORWARD, (ListenerRule((RuleCondition("host-header", ("a.com",)),), redirect),), ()),
            (self.FORWARD, (ListenerRule((RuleCondition("path-pattern", ("/old",)),), redirect),), ()),
            (self.FORWARD, (self.rule(), first), ()),
            (self.FORWARD, (), ()),
            ((ListenerAction("authenticate-oidc", ()), *redirect), (), ()),
            ((*redirect, ListenerAction("authenticate-oidc", ())), (), ()),
            ((ListenerAction("fixed-response", ("404", "")),), (), ()),
        ):
            with self.subTest(default=default, rules=rules):
                listener = AppListener("listener-one", 80, "HTTP", (), default)
                self.assertEqual(redirect_of(listener, rules), found)


class SourcesTest(unittest.TestCase):
    """What security groups let in."""

    def test_the_rules_that_take_a_port(self) -> None:
        """TCP's, by its name or its number, and those for every protocol, whose ports are the port or every port."""
        rules = (
            InboundRule("tcp", 443, 443, frozenset(("one",))),
            InboundRule("tcp", 400, 450, frozenset(("range",))),
            InboundRule("6", 443, 443, frozenset(("number",))),
            InboundRule("-1", 0, 65535, frozenset(("all",))),
            InboundRule("tcp", 444, 500, frozenset(("above",))),
            InboundRule("tcp", 80, 442, frozenset(("below",))),
            InboundRule("udp", 443, 443, frozenset(("udp",))),
        )
        groups = [SecurityGroup({}, rules[:3]), SecurityGroup({}, rules[3:])]
        self.assertEqual(let_in(groups, 443), frozenset(("one", "range", "number", "all")))


class LimitsTest(unittest.TestCase):
    """The account's quotas."""

    def test_each_quota_has_its_place(self) -> None:
        """Those of one Application Load Balancer, among the others AWS gives."""
        names = ("listeners", "rules", "certificates", "target-groups", "targets")
        quotas_given = {f"{name}-per-application-load-balancer": index for index, name in enumerate(names, 1)}
        limits = Limits(listeners=1, rules=2, certificates=3, target_groups=4, targets=5)
        self.assertEqual(limits_of({**quotas_given, "rules-per-network-load-balancer": 9}), limits)

    def test_a_quota_that_is_not_given_is_unexpected(self) -> None:
        """Whether a shared load balancer keeps to it can't be known."""
        reason = "^unexpected answer: aws elbv2 describe-account-limits gives no rules-per-application-load-balancer$"
        with self.assertRaisesRegex(UnexpectedResponse, reason):
            limits_of({"listeners-per-application-load-balancer": 50})
