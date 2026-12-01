"""AKS clusters' facts: from each one's record, its subscription's and resource group's tags, and AKS's list prices."""

from typing import Optional, Sequence, Tuple, Union

from zoorik.cloud.azure import ENDED, STOPPED, AksCluster, AksSku, AzureCli
from zoorik.environment import Labels, may_not_be_production, non_production, tag_texts
from zoorik.errors import AssessmentError
from zoorik.kubernetes.facts import Facts, Fee, Off, fee_price
from zoorik.pricing.fees import AksFee, AzureFees

# What a cluster pays, by its SKU. A Base cluster on the Premium tier pays for long-term support, when its plan has it.
FREE = AksSku("Base", "Free")
STANDARD = AksSku("Base", "Standard")
PREMIUM = AksSku("Base", "Premium")
LONG_TERM_PLAN = "AKSLongTermSupport"
# The most machines a cluster on the Free tier may have.
FREE_TIER_MACHINES = 1000
# What Azure says of a cluster that it is taking away.
DELETING = "Deleting"
NOT_LISTED = "subscription and resource group tags not readable: Azure Resource Graph doesn't list them"
NO_TIER = "cluster fees not known: no known pricing tier"


def long_term(record: AksCluster) -> bool:
    """Tell whether a cluster is on the Premium tier with long-term support, which Azure turns on and off together."""
    return record.sku == PREMIUM and record.support_plan == LONG_TERM_PLAN


class AzureFacts:
    """The facts of some subscriptions' clusters."""

    def __init__(self, cli: AzureCli, subscriptions: Sequence[str], fees: AzureFees) -> None:
        """Read the tags of subscriptions and of their resource groups through cli, and price fees with fees."""
        self._cli = cli
        self._fees = fees
        self._subscriptions = tuple(subscriptions)

    def facts(self, record: AksCluster) -> Facts:
        """Give one cluster's facts; Azure refuses any change to a stopped one, or to one that it is taking away."""
        labels, unread = self._labels(record)
        silent = may_not_be_production(labels) and not non_production(labels)
        unheard = unread if silent else None
        refused = record.power == STOPPED or record.states[:1] == (DELETING,)
        return Facts(
            labels=labels,
            tier=None if refused else self._tier(record, labels, unheard),
            support=None if refused else self._support(record),
            hourly=self._hourly(record),
            settled=all(state in ENDED for state in record.states),
            unheard=unheard,
            off=Off.STOPPED if record.stoppable else Off.APPS,
        )

    def _labels(self, record: AksCluster) -> Tuple[Labels, Optional[str]]:
        """Give what says whether a cluster is production, and why what holds it says nothing when it wasn't read."""
        levels = [tag_texts(record.tags), (record.name,)]
        subscription = record.subscription.lower()
        try:
            holders = self._cli.containers(self._cli.readable_subscriptions(self._subscriptions))
        except AssessmentError as error:
            return Labels(tuple(levels), False), f"subscription and resource group tags not readable: {error}"
        test_offer = False
        for name in (record.resource_group.lower(), ""):
            holder = holders.get((subscription, name))
            if holder is None:
                # A level that isn't there may say either, so nothing beyond it is heard.
                return Labels(tuple(levels), False), NOT_LISTED
            levels += [tag_texts(holder.tags), (holder.name,)]
            test_offer = holder.test_offer
        return Labels(tuple(levels), test_offer), None

    def _tier(self, record: AksCluster, labels: Labels, unheard: Optional[str]) -> Union[Fee, str, None]:
        """Give the Standard tier's fee of a non-production cluster, which the Free tier doesn't charge.

        The Premium tier holds long-term support, so it stays, and an Automatic cluster can't be on the Free tier.
        """
        if record.sku != STANDARD or record.machines > FREE_TIER_MACHINES:
            return None
        if non_production(labels):
            price = self._price(record, AksFee.STANDARD)
            return price if isinstance(price, str) else Fee("Standard tier to Free", price)
        # A cluster that says nothing itself may still be non-production, by the tags that weren't read.
        return unheard

    def _support(self, record: AksCluster) -> Union[Fee, str, None]:
        """Give what long-term support costs above the Standard tier, whatever the cluster's version."""
        if not long_term(record):
            return None
        today, standard = self._price(record, AksFee.LONG_TERM), self._price(record, AksFee.STANDARD)
        if isinstance(today, str):
            return today
        return standard if isinstance(standard, str) else Fee("Premium tier to Standard", today - standard)

    def _hourly(self, record: AksCluster) -> Union[float, str]:
        """Give what a cluster pays for itself; the Free tier pays nothing."""
        if record.sku == FREE:
            return 0.0
        if long_term(record):
            return self._price(record, AksFee.LONG_TERM)
        if record.automatic:
            return self._price(record, AksFee.AUTOMATIC)
        if record.sku in (STANDARD, PREMIUM):
            return self._price(record, AksFee.STANDARD)
        return NO_TIER

    def _price(self, record: AksCluster, fee: AksFee) -> Union[float, str]:
        """Give a fee's price in a cluster's region, or why it has none."""
        return fee_price(lambda: self._fees.cluster(record.location, fee), record.location)
