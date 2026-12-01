"""Made-up cluster records, as the cloud readers give them."""

from dataclasses import replace
from typing import Any

from tests.replay.clusters import AKS
from zoorik.cloud.aws import STANDARD_TIER, EksCluster
from zoorik.cloud.azure import AksCluster, AksSku

EKS = EksCluster(
    region="eu-west-1",
    name="cluster-one",
    status="ACTIVE",
    public_endpoint=True,
    version="1.35",
    support="EXTENDED",
    tier=STANDARD_TIER,
    tags={},
)


def aks_record(tier: str = "Free", **changes: Any) -> AksCluster:
    """Make a Base AKS cluster on a pricing tier, with changes; nothing says whether it is production."""
    return replace(AKS, **{"sku": AksSku("Base", tier), **changes})


def eks_record(**changes: Any) -> EksCluster:
    """Make an EKS cluster on a version in standard support, with changes; nothing says whether it is production."""
    return replace(EKS, **changes)
