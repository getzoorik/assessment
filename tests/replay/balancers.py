"""Made-up load balancers of an EKS cluster's Ingresses, and the answers their reads get.

Each serves one Ingress of cluster-eks over HTTPS, with one rule, for a host of its own, so one load balancer can serve
them all.
"""

import json
from typing import Dict, List, Sequence, Tuple

from tests.replay.kubernetes import price_list
from tests.replay.recording import Call
from tests.replay.scenarios import ACCOUNT, EU, Json, aws_call
from zoorik.cloud.aws import METRIC_TOTALS
from zoorik.kubernetes.aws_balancers import REQUEST_METRICS
from zoorik.pricing.balancer_prices import APP_BALANCERS
from zoorik.pricing.price_list import ELB_PRICES

# The tags the controller gives what it makes for a cluster, and for an Ingress.
CLUSTER_TAG, STACK_TAG = "elbv2.k8s.aws/cluster", "ingress.k8s.aws/stack"
CLUSTER = "cluster-eks"
NOT_FOUND = {"Type": "fixed-response", "FixedResponseConfig": {"ContentType": "text/plain", "StatusCode": "404"}}
QUOTAS = ("listeners", "rules", "certificates", "target-groups", "targets")
# The 14 whole days before the run.
FROM, TO = "2025-12-22T00:00:00Z", "2026-01-05T00:00:00Z"


def elb(*args: str) -> List[str]:
    """Give the arguments of an Elastic Load Balancing command in the region."""
    return ["elbv2", *args, "--region", EU]


def arn(name: str) -> str:
    """Give a load balancer's ARN."""
    return f"arn:aws:elasticloadbalancing:{EU}:{ACCOUNT}:loadbalancer/app/{name}/1"


def ingress_balancer(name: str) -> Json:
    """Make the Application Load Balancer of the Ingress shop/<name>, made months before the run."""
    return {
        "LoadBalancerArn": arn(name),
        "LoadBalancerName": f"balancer-{name}",
        "Type": "application",
        "State": {"Code": "active"},
        "Scheme": "internet-facing",
        "VpcId": "vpc-one",
        "IpAddressType": "ipv4",
        "AvailabilityZones": [{"ZoneName": f"{EU}a"}, {"ZoneName": f"{EU}b"}],
        "SecurityGroups": [f"sg-{name}"],
        "CreatedTime": "2025-06-01T08:00:00.000000+00:00",
    }


def balancer_list(*balancers: Json) -> Call:
    """Make the region's load balancers."""
    return aws_call(elb("describe-load-balancers"), {"LoadBalancers": list(balancers)})


def tags_of(tags: Dict[str, str]) -> List[Json]:
    """Write tags as AWS does."""
    return [{"Key": key, "Value": value} for key, value in tags.items()]


def listed_price(name: str, unit: str, price: str) -> str:
    """Make one product of the Price List in the region: its usage type, its unit and its price."""
    dimension = {"unit": unit, "pricePerUnit": {"USD": price}}
    terms = {"OnDemand": {"term": {"priceDimensions": {"rate": dimension}}}}
    return json.dumps({"product": {"attributes": {"usagetype": f"EU-{name}"}}, "terms": terms})


def balancer_prices() -> Call:
    """Make the prices of an Application Load Balancer: $0.0252 an hour, and $0.008 a capacity unit's hour."""
    products = [listed_price("LoadBalancerUsage", "Hrs", "0.0252"), listed_price("LCUUsage", "LCU-Hrs", "0.008")]
    return price_list(ELB_PRICES, (("regionCode", EU), *APP_BALANCERS), products)


def requests_call(names: Sequence[str]) -> Call:
    """Make CloudWatch's answer on the requests of load balancers over the 14 days: none."""
    series = [(name, metric) for name in names for metric in REQUEST_METRICS]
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
        for index, (name, metric) in enumerate(series)
    ]
    asked = ["--metric-data-queries", json.dumps(queries, separators=(",", ":"))]
    window = ["--start-time", FROM, "--end-time", TO]
    args = ["cloudwatch", "get-metric-data", *window, *asked, "--query", METRIC_TOTALS, "--region", EU]
    results = [
        {"Id": f"m{index}", "StatusCode": "Complete", "Periods": 0, "Sum": 0.0, "Least": None}
        for index in range(len(series))
    ]
    return aws_call(args, {"MetricDataResults": results})


def own_reads(name: str) -> List[Call]:
    """Make the answers to the reads of one load balancer: its listener, rule, certificate, web ACL and targets."""
    listener = {
        "ListenerArn": f"listener-{name}",
        "Port": 443,
        "Protocol": "HTTPS",
        "MutualAuthentication": {"Mode": "off"},
        "DefaultActions": [NOT_FOUND],
    }
    conditions: Tuple[Json, ...] = (
        {"Field": "host-header", "HostHeaderConfig": {"Values": [f"{name}.example.test"]}},
        {"Field": "path-pattern", "PathPatternConfig": {"Values": ["/*"]}},
    )
    forward = {"Type": "forward", "TargetGroupArn": f"group-{name}"}
    rule = {"Priority": "1", "IsDefault": False, "Conditions": list(conditions), "Actions": [forward]}
    firewall = ["wafv2", "get-web-acl-for-resource", "--resource-arn", arn(name), "--query", "{acl: WebACL.ARN}"]
    return [
        aws_call([*firewall, "--region", EU], {"acl": None}),
        aws_call(elb("describe-listeners", "--load-balancer-arn", arn(name)), {"Listeners": [listener]}),
        aws_call(elb("describe-rules", "--listener-arn", f"listener-{name}"), {"Rules": [rule]}),
        aws_call(
            elb("describe-listener-certificates", "--listener-arn", f"listener-{name}"),
            {"Certificates": [{"CertificateArn": f"cert-{name}", "IsDefault": False}]},
        ),
        aws_call(
            elb("describe-target-health", "--target-group-arn", f"group-{name}"),
            {"TargetHealthDescriptions": [{"Target": {"Id": "10.0.0.1"}}]},
        ),
    ]


def tags_read(names: Sequence[str]) -> Call:
    """Make the tags of load balancers: those its controller gives each."""
    described = [
        {"ResourceArn": arn(name), "Tags": tags_of({CLUSTER_TAG: CLUSTER, STACK_TAG: f"shop/{name}"})} for name in names
    ]
    return aws_call(elb("describe-tags", "--resource-arns", *map(arn, names)), {"TagDescriptions": described})


def shared_reads(names: Sequence[str]) -> List[Call]:
    """Make the answers to the reads of load balancers that can share, besides their list: their Ingresses are names."""
    opened = {"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}
    security = [
        {"GroupId": f"sg-{name}", "Tags": tags_of({CLUSTER_TAG: CLUSTER}), "IpPermissions": [opened]} for name in names
    ]
    groups = [{"TargetGroupArn": f"group-{name}", "LoadBalancerArns": [arn(name)]} for name in names]
    limits = [{"Name": f"{each}-per-application-load-balancer", "Max": "50"} for each in QUOTAS]
    return [
        tags_read(names),
        aws_call(elb("describe-target-groups"), {"TargetGroups": groups}),
        aws_call(["ec2", "describe-security-groups", "--region", EU], {"SecurityGroups": security}),
        requests_call(names),
        aws_call(elb("describe-account-limits"), {"Limits": limits}),
        balancer_prices(),
        *(each for name in names for each in own_reads(name)),
    ]
