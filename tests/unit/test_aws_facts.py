"""EKS clusters' facts: their labels, and what they pay."""

import unittest
from datetime import datetime, timezone
from typing import Union
from unittest import mock

from tests.replay.fake_cloud import VirtualClock
from tests.unit.records import eks_record
from zoorik.cloud.aws import AwsCli, EksCluster
from zoorik.cloud.cli import Window
from zoorik.environment import Labels
from zoorik.errors import AccessDenied, PriceNotFound
from zoorik.kubernetes.aws_facts import AwsFacts
from zoorik.kubernetes.facts import Facts, Fee, Off
from zoorik.pricing.fees import AwsFees

NOW = datetime(2026, 12, 1, 9, 40, 7, tzinfo=timezone.utc)
TIERS = {"tier-xl": 1.65, "tier-2xl": 3.4, "tier-4xl": 6.9, "tier-8xl": 13.9}
VERSIONS = {"1.35": "STANDARD_SUPPORT", "1.33": "EXTENDED_SUPPORT", "1.30": "UNSUPPORTED"}
EXTENDED = Fee("1.33 is in extended support", 0.5)


class FactsTestCase(unittest.TestCase):
    """A test that reads facts of made-up records."""

    def setUp(self) -> None:
        """Answer with VERSIONS, an empty database, and list prices of 0.10, 0.50 and TIERS."""
        self.cli = mock.create_autospec(AwsCli, instance=True)
        self.cli.cluster_versions.return_value = VERSIONS
        self.cli.database_sizes.return_value = [0.0]
        self.fees = mock.create_autospec(AwsFees, instance=True)
        self.fees.cluster.return_value = 0.1
        self.fees.support.return_value = 0.5
        self.fees.tier.side_effect = lambda region, tier: TIERS[tier]

    def facts(self, record: EksCluster) -> Facts:
        """Give a record's facts, read at 9:40."""
        return AwsFacts(self.cli, self.fees, VirtualClock(NOW)).facts(record)


class RecordTest(FactsTestCase):
    """What a cluster's record alone says."""

    def test_the_levels_are_the_clusters_tags_and_its_name(self) -> None:
        """An account has no name the run reads, and no offer."""
        labels = self.facts(eks_record(tags={"env": "dev", "team": "one"}, name="cluster-one")).labels
        self.assertEqual(labels, Labels((("dev",), ("cluster-one",)), False))

    def test_a_cluster_is_turned_off_by_its_pools(self) -> None:
        """EKS has no stop, so each is scaled to no machines; nothing else than the cluster says what it is."""
        found = self.facts(eks_record())
        self.assertEqual((found.off, found.unheard), (Off.EMPTIED, None))

    def test_a_cluster_is_settled_while_it_is_active(self) -> None:
        """One that is being updated isn't."""
        self.assertIs(self.facts(eks_record()).settled, True)
        self.assertIs(self.facts(eks_record(status="UPDATING")).settled, False)

    def test_a_cluster_that_doesnt_run_has_no_fee_to_take_away(self) -> None:
        """EKS refuses any change to it; one that is being updated can be changed next."""
        for status, tier, support in (
            ("ACTIVE", Fee("tier-xl to standard", 1.65), EXTENDED),
            ("UPDATING", Fee("tier-xl to standard", 1.65), EXTENDED),
            ("CREATING", None, None),
            ("DELETING", None, None),
            ("FAILED", None, None),
        ):
            with self.subTest(status):
                facts = self.facts(eks_record(status=status, tier="tier-xl", version="1.33"))
                self.assertEqual((facts.tier, facts.support), (tier, support))

    def test_a_cluster_on_the_standard_control_plane_asks_no_metric(self) -> None:
        """It has no tier to leave, and pays 0.10 an hour."""
        facts = self.facts(eks_record())
        self.assertEqual((facts.tier, facts.support, facts.hourly), (None, None, 0.1))
        self.cli.database_sizes.assert_not_called()


class TierTest(FactsTestCase):
    """A provisioned control plane's fee."""

    def tier(self, record: EksCluster) -> Union[Fee, str, None]:
        """Give what a record's tier could save."""
        return self.facts(record).tier

    def test_each_tier_could_be_standard(self) -> None:
        """On production too: the fee is on top of the cluster's own 0.10, which it pays all the same."""
        for tier, price in TIERS.items():
            with self.subTest(tier):
                facts = self.facts(eks_record(tier=tier, tags={"env": "prod"}))
                self.assertEqual(facts.tier, Fee(f"{tier} to standard", price))
                self.assertEqual(facts.hourly, 0.1 + price)

    def test_the_database_is_read_over_14_days_to_this_hour(self) -> None:
        """At 9:40 on 1 December: from 9:00 on 17 November to 9:00 today."""
        self.tier(eks_record(tier="tier-xl"))
        start, end = datetime(2026, 11, 17, 9, tzinfo=timezone.utc), datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
        self.cli.database_sizes.assert_called_once_with("eu-west-1", "cluster-one", Window(start, end))

    def test_eks_takes_a_database_of_8_gb_back_to_standard(self) -> None:
        """8 x 10^9 bytes go back, and a byte more at any hour doesn't: AWS refuses, so there is nothing to name."""
        self.cli.database_sizes.return_value = [8_000_000_000.0, 7_000_000_000.0]
        self.assertEqual(self.tier(eks_record(tier="tier-xl")), Fee("tier-xl to standard", 1.65))
        self.cli.database_sizes.return_value = [7_000_000_000.0, 8_000_000_001.0, 7_000_000_000.0]
        self.assertIsNone(self.tier(eks_record(tier="tier-xl")))

    def test_a_database_that_wasnt_read_is_named(self) -> None:
        """No hour of it, or no permission."""
        self.cli.database_sizes.return_value = []
        self.assertEqual(self.tier(eks_record(tier="tier-xl")), "control plane database size not read")
        self.cli.database_sizes.side_effect = AccessDenied("access denied")
        self.assertEqual(self.tier(eks_record(tier="tier-xl")), "control plane database size not read: access denied")

    def test_a_tier_with_no_price_is_named(self) -> None:
        """What the cluster pays isn't known either."""
        reason = "no list price for AmazonEKS 16XL-ProvisionedTier in eu-west-1"
        self.fees.tier.side_effect = PriceNotFound(reason)
        facts = self.facts(eks_record(tier="tier-16xl"))
        self.assertEqual((facts.tier, facts.hourly), (reason, reason))


class SupportTest(FactsTestCase):
    """Extended support's fee."""

    def support(self, record: EksCluster) -> Union[Fee, str, None]:
        """Give what a record's support could save."""
        return self.facts(record).support

    def test_a_version_in_extended_support_costs_050_an_hour(self) -> None:
        """EKS lists it as such today, and the cluster's policy keeps it there: 0.10 + 0.50 an hour in all."""
        facts = self.facts(eks_record(version="1.33"))
        self.assertEqual((facts.support, facts.hourly), (EXTENDED, 0.1 + 0.5))

    def test_a_version_in_standard_support_costs_nothing_more(self) -> None:
        """Whatever the cluster's policy."""
        self.assertIsNone(self.support(eks_record(version="1.35")))

    def test_a_cluster_eks_upgrades_by_itself_pays_nothing_more(self) -> None:
        """Its policy is STANDARD: its versions aren't even read."""
        self.assertIsNone(self.support(eks_record(version="1.33", support="STANDARD")))
        self.cli.cluster_versions.assert_not_called()

    def test_a_cluster_whose_policy_isnt_given_is_named_on_a_version_in_extended_support(self) -> None:
        """It may pay for it, which an AWS CLI from before the policy doesn't say; on any other version it can't."""
        for policy in ("", "NEW"):
            with self.subTest(policy):
                facts = self.facts(eks_record(version="1.33", support=policy))
                self.assertEqual((facts.support, facts.hourly), ("EKS doesn't give the cluster's upgrade policy", 0.1))
                self.assertIsNone(self.support(eks_record(version="1.35", support=policy)))

    def test_a_version_eks_gives_no_such_support_is_named(self) -> None:
        """One it doesn't list, and one it lists as past both."""
        for version in ("1.29", "1.30"):
            with self.subTest(version):
                reason = f"EKS doesn't list the support of Kubernetes {version}"
                self.assertEqual(self.support(eks_record(version=version)), reason)

    def test_versions_that_cant_be_read_are_named(self) -> None:
        """What is known of the cluster's fees still counts: its own 0.10."""
        self.cli.cluster_versions.side_effect = AccessDenied("access denied")
        facts = self.facts(eks_record(version="1.33"))
        reason = "Kubernetes versions not readable for eu-west-1: access denied"
        self.assertEqual((facts.support, facts.hourly), (reason, 0.1))

    def test_a_support_with_no_price_is_named(self) -> None:
        """The region's list has no price for it, or can't be read."""
        self.fees.support.side_effect = AccessDenied("access denied")
        reason = "cluster fees not readable for eu-west-1: access denied"
        self.assertEqual(self.support(eks_record(version="1.33")), reason)

    def test_the_support_and_the_tier_add_up(self) -> None:
        """A 2XL control plane on 1.33: 0.10 + 3.40 + 0.50 = 4.00 an hour."""
        facts = self.facts(eks_record(version="1.33", tier="tier-2xl"))
        self.assertEqual((facts.support, facts.tier), (EXTENDED, Fee("tier-2xl to standard", 3.4)))
        self.assertAlmostEqual(facts.hourly if isinstance(facts.hourly, float) else 0.0, 4.0)

    def test_a_cluster_with_no_price_of_its_own_is_named(self) -> None:
        """What it pays in all can't be known."""
        self.fees.cluster.side_effect = PriceNotFound("no list price for AmazonEKS perCluster in eu-west-1")
        self.assertEqual(self.facts(eks_record()).hourly, "no list price for AmazonEKS perCluster in eu-west-1")
