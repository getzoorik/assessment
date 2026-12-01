"""EKS clusters' facts: from each one's record, EKS's versions, its control plane's database and EKS's list prices."""

from datetime import timedelta
from typing import Callable, Union

from zoorik.cloud.aws import RUNNING_EKS, STANDARD_TIER, AwsCli, EksCluster
from zoorik.cloud.cli import Window
from zoorik.environment import Labels, tag_texts
from zoorik.errors import AssessmentError
from zoorik.kubernetes.facts import Facts, Fee, Off, fee_price
from zoorik.metrics.model import METRIC_DAYS
from zoorik.pricing.fees import AwsFees
from zoorik.system.clock import Clock

SETTLED = "ACTIVE"
# The upgrade policy of a cluster that EKS upgrades at the end of its version's standard support, and of one that stays
# on its version past it, for a fee.
STANDARD = "STANDARD"
EXTENDED = "EXTENDED"
# The support EKS lists a version with.
EXTENDED_SUPPORT = "EXTENDED_SUPPORT"
STANDARD_SUPPORT = "STANDARD_SUPPORT"
# A control plane goes back to standard only while its database (etcd) holds no more than this (8 GB).
STANDARD_DATABASE = 8_000_000_000
NO_POLICY = "EKS doesn't give the cluster's upgrade policy"
NO_DATABASE_SIZE = "control plane database size not read"


class AwsFacts:
    """The facts of an account's clusters."""

    def __init__(self, cli: AwsCli, fees: AwsFees, clock: Clock) -> None:
        """Read the versions and the databases through cli, for the days up to clock's time, and price with fees."""
        self._cli = cli
        self._fees = fees
        self._clock = clock

    def facts(self, record: EksCluster) -> Facts:
        """Give one cluster's facts; EKS refuses any change to one that doesn't run."""
        running = record.status in RUNNING_EKS
        support = self._support(record) if running else None
        return Facts(
            labels=Labels((tag_texts(record.tags), (record.name,)), False),
            tier=self._tier(record) if running else None,
            support=support,
            hourly=self._hourly(record, support),
            settled=record.status == SETTLED,
            unheard=None,
            off=Off.EMPTIED,
        )

    def _tier(self, record: EksCluster) -> Union[Fee, str, None]:
        """Give the fee of a provisioned control plane that EKS would move back to standard."""
        if record.tier == STANDARD_TIER:
            return None
        size = self._database(record)
        if isinstance(size, str):
            return size
        if size > STANDARD_DATABASE:
            return None
        price = self._tier_price(record)
        return price if isinstance(price, str) else Fee(f"{record.tier} to standard", price)

    def _database(self, record: EksCluster) -> Union[float, str]:
        """Give the most bytes a control plane's database held in the last days, or why that wasn't read."""
        end = self._clock.now().replace(minute=0, second=0, microsecond=0)
        try:
            sizes = self._cli.database_sizes(record.region, record.name, Window(end - timedelta(days=METRIC_DAYS), end))
        except AssessmentError as error:
            return f"{NO_DATABASE_SIZE}: {error}"
        return max(sizes) if sizes else NO_DATABASE_SIZE

    def _support(self, record: EksCluster) -> Union[Fee, str, None]:
        """Give the fee of a cluster whose version is in extended support, as EKS lists its versions today."""
        if record.support == STANDARD:
            return None
        try:
            support = self._cli.cluster_versions(record.region).get(record.version)
        except AssessmentError as error:
            return f"Kubernetes versions not readable for {record.region}: {error}"
        if support == STANDARD_SUPPORT:
            return None
        if support != EXTENDED_SUPPORT:
            return f"EKS doesn't list the support of Kubernetes {record.version}"
        if record.support != EXTENDED:
            return NO_POLICY
        price = self._price(record, self._fees.support)
        return price if isinstance(price, str) else Fee(f"{record.version} is in extended support", price)

    def _hourly(self, record: EksCluster, support: Union[Fee, str, None]) -> Union[float, str]:
        """Give what a cluster pays for itself: each cluster's fee, its support where it is known, and its tier."""
        cluster = self._price(record, self._fees.cluster)
        tier = 0.0 if record.tier == STANDARD_TIER else self._tier_price(record)
        if isinstance(cluster, str):
            return cluster
        if isinstance(tier, str):
            return tier
        return cluster + tier + (support.hourly if isinstance(support, Fee) else 0.0)

    def _tier_price(self, record: EksCluster) -> Union[float, str]:
        """Give the price of a cluster's provisioned tier, or why it has none."""
        return fee_price(lambda: self._fees.tier(record.region, record.tier), record.region)

    def _price(self, record: EksCluster, read: Callable[[str], float]) -> Union[float, str]:
        """Give a fee's price in a cluster's region, or why it has none."""
        return fee_price(lambda: read(record.region), record.region)
