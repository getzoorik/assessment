"""The README's list of the access the run needs: what the code asks for, each permission once."""

import ast
import os
import re
import unittest
from collections import Counter
from typing import Iterator, List, Sequence, Set, Tuple

from zoorik.kubectl.objects import KINDS, OPTIONAL_KINDS

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# What an AWS service is called in a permission, where it isn't what its command is called.
SERVICES = {"elb": "elasticloadbalancing", "elbv2": "elasticloadbalancing"}
# The permissions of the commands that aren't called what they are, and of those that take several or none.
PERMISSIONS = {
    ("eks", "update-kubeconfig"): ("eks:DescribeCluster",),
    ("sts", "get-caller-identity"): (),
    ("wafv2", "get-web-acl-for-resource"): (
        "wafv2:GetWebACLForResource",
        "wafv2:GetWebACL",
        "elasticloadbalancing:GetLoadBalancerWebACL",
    ),
}
COMMAND = re.compile(r"(describe|list|get|send|update)-[a-z-]+")
PERMISSION = re.compile(r"\b[a-z0-9]+:[A-Z][A-Za-z]+\b")
AZURE_PERMISSION = re.compile(r"\bMicrosoft(?:\.\w+)(?:/\w+)+/(?:read|action)\b")


def readme() -> str:
    """Give the README."""
    with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as text:
        return text.read()


def written(words: Sequence[ast.expr]) -> List[str]:
    """Give the words of a command, with "" for each that isn't written out."""
    return [word.value if isinstance(word, ast.Constant) and isinstance(word.value, str) else "" for word in words]


def commands(tree: ast.AST) -> Iterator[Tuple[str, str]]:
    """Give each service and command that stand side by side in a list, a tuple or a call."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)):
            words = written(node.elts)
        elif isinstance(node, ast.Call):
            words = written(node.args)
        else:
            continue
        for service, command in zip(words, words[1:]):
            if service.isalnum() and COMMAND.fullmatch(command):
                yield service, command


def permissions(service: str, command: str) -> Tuple[str, ...]:
    """Give the permissions an AWS command takes: ec2 describe-nat-gateways takes ec2:DescribeNatGateways."""
    name = "".join(word.capitalize() for word in command.split("-"))
    return PERMISSIONS.get((service, command), (f"{SERVICES.get(service, service)}:{name}",))


class AccessTest(unittest.TestCase):
    """Access it needs."""

    def test_each_aws_permission_is_listed_once(self) -> None:
        """Those of the commands that the AWS client builds, and no other."""
        with open(os.path.join(ROOT, "zoorik", "cloud", "aws.py"), encoding="utf-8") as source:
            tree = ast.parse(source.read())
        needed: Set[str] = {each for command in commands(tree) for each in permissions(*command)}
        self.assertEqual(Counter(PERMISSION.findall(readme())), Counter(needed))

    def test_each_azure_permission_is_listed_once(self) -> None:
        """Reader has the others."""
        listed = Counter(AZURE_PERMISSION.findall(readme()))
        self.assertEqual(
            listed,
            Counter(
                [
                    "Microsoft.Security/pricings/read",
                    "Microsoft.ContainerService/managedClusters/runcommand/action",
                    "Microsoft.ContainerService/managedClusters/commandResults/read",
                    "Microsoft.Compute/virtualMachines/runCommand/action",
                ]
            ),
        )

    def test_every_kind_the_run_lists_is_in_the_one_role(self) -> None:
        """And the usage that metrics-server gives."""
        roles = re.findall(r"kubectl create clusterrole zoorik-assess-read --verb=get,list --resource=(\S+)", readme())
        kinds = [kind.resource for kind in (*KINDS, *OPTIONAL_KINDS)]
        self.assertEqual([role.split(",") for role in roles], [[*kinds, "pods.metrics.k8s.io"]])
