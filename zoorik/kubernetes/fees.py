"""What clusters pay for themselves and could do without: a control plane's tier, and longer support for a version."""

from typing import List, Sequence, Tuple, Union

from zoorik.kubernetes.facts import Facts, Fee
from zoorik.kubernetes.model import ClusterId
from zoorik.pricing.machines import HOURS_PER_MONTH
from zoorik.savings import Item, Kind, Place, Saving, counted

CLUSTER_FEES = "Cluster fees"
SMALLER_CONTROL_PLANE = "the standard or Free control plane is enough"
CHANGE_TIER = "Change the cluster's pricing tier (AKS: first turn cost analysis off, if it is on)."
SUPPORT_FEES = "Support fees"
UPGRADE = "Upgrade Kubernetes to a version in standard support (AKS: then leave long-term support)."

# A cluster, and the fee it could do without, why that couldn't be known, or None for no such fee.
Found = Tuple[ClusterId, Union[Fee, str, None]]


def cluster_item(cluster: ClusterId, change: str, dollars: float) -> Item:
    """Give a saving's item for a whole cluster."""
    return Item(Kind.CLUSTER, cluster.name, Place(cluster.cloud, cluster.account, cluster.region), change, dollars)


def fees(row: str, assumption: str, todo: str, found: Sequence[Found]) -> Saving:
    """Give the saving of the clusters whose fee is known, and why the others' isn't, each reason once."""
    items: List[Item] = []
    unread: List[str] = []
    for cluster, fee in found:
        if isinstance(fee, Fee):
            items.append(cluster_item(cluster, fee.change, fee.hourly * HOURS_PER_MONTH))
        elif fee is not None and fee not in unread:
            unread.append(fee)
    return Saving(row, assumption, todo, counted(items), tuple(unread))


def cluster_fees(clusters: Sequence[Tuple[ClusterId, Facts]]) -> Saving:
    """Count the control planes that could be on a cheaper tier."""
    found = [(cluster, facts.tier) for cluster, facts in clusters]
    return fees(CLUSTER_FEES, SMALLER_CONTROL_PLANE, CHANGE_TIER, found)


def support_fees(clusters: Sequence[Tuple[ClusterId, Facts]]) -> Saving:
    """Count the clusters that pay for longer support of their Kubernetes version."""
    found = [(cluster, facts.support) for cluster, facts in clusters]
    return fees(SUPPORT_FEES, "", UPGRADE, found)
