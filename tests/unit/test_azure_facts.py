"""AKS clusters' facts: their labels, level by level, and what they pay."""

import unittest
from dataclasses import replace
from typing import Dict, Optional, Tuple, Union
from unittest import mock

from tests.unit.records import aks_record
from zoorik.cloud.azure import AksCluster, AksSku, AzureCli, Container, Holder
from zoorik.environment import Labels
from zoorik.errors import AccessDenied, PriceListUnreachable, PriceNotFound
from zoorik.kubernetes.azure_facts import AzureFacts
from zoorik.kubernetes.facts import Facts, Fee, Off
from zoorik.pricing.fees import AksFee, AzureFees

PRICES = {AksFee.STANDARD: 0.1, AksFee.LONG_TERM: 0.6, AksFee.AUTOMATIC: 0.16}
TO_FREE = Fee("Standard tier to Free", 0.1)
# A subscription and a group that say nothing of production.
SUBSCRIPTION = Container("sub-one", False, "Alpha", {}, "PayAsYouGo_2014-09-01")
GROUP = Container("sub-one", True, "group-one", {}, "")
LONG_TERM = "AKSLongTermSupport"


def held(*containers: Container) -> Dict[Holder, Container]:
    """Give subscriptions and resource groups by what they are, in lowercase."""
    return {(each.subscription.lower(), each.name.lower() if each.group else ""): each for each in containers}


class FactsTestCase(unittest.TestCase):
    """A test that reads facts of made-up records."""

    def setUp(self) -> None:
        """Answer with a subscription and a group that say nothing, and with PRICES."""
        self.cli = mock.create_autospec(AzureCli, instance=True)
        self.cli.readable_subscriptions.side_effect = lambda asked: asked
        self.cli.containers.return_value = held(SUBSCRIPTION, GROUP)
        self.fees = mock.create_autospec(AzureFees, instance=True)
        self.fees.cluster.side_effect = lambda region, fee: PRICES[fee]

    def facts(self, record: AksCluster) -> Facts:
        """Give a record's facts."""
        return AzureFacts(self.cli, ["sub-one"], self.fees).facts(record)


class LabelsTest(FactsTestCase):
    """What says whether a cluster is production."""

    def test_the_levels_go_from_the_cluster_to_its_subscription(self) -> None:
        """Its tags, its name, its group's, its subscription's: each level of tags ahead of its name."""
        self.cli.containers.return_value = held(
            Container("sub-one", False, "Alpha", {"env": "prod"}, "MSDNDevTest_2014-09-01"),
            Container("sub-two", False, "Beta", {"env": "other"}, "PayAsYouGo_2014-09-01"),
            Container("sub-two", True, "group-one", {"env": "other"}, ""),
            Container("SUB-ONE", True, "Group-One", {"env": "qa"}, ""),
        )
        record = aks_record(tags={"env": "dev", "team": "one"}, subscription="Sub-One", resource_group="GROUP-one")
        levels = (("dev",), ("cluster-one",), ("qa",), ("Group-One",), ("prod",), ("Alpha",))
        self.assertEqual(self.facts(record).labels, Labels(levels, True))

    def test_the_offer_is_the_subscriptions_own(self) -> None:
        """Every Dev/Test offer's id holds DevTest in some case; no other does."""
        for offer, test in (
            ("MSDNDevTest_2014-09-01", True),
            ("CSPDEVTEST_2018-05-01", True),
            ("PayAsYouGo_2014-09-01", False),
            ("", False),
        ):
            with self.subTest(offer):
                self.cli.containers.return_value = held(Container("sub-one", False, "Alpha", {}, offer), GROUP)
                self.assertIs(self.facts(aks_record()).labels.test_offer, test)

    def test_what_isnt_listed_says_nothing(self) -> None:
        """A cluster whose group and subscription aren't among those read has its own two levels.

        One whose group alone isn't listed has no more: the group's tags come before the subscription's.
        """
        test = Container("sub-one", False, "Dev", {"env": "dev"}, "MSDNDevTest_2014-09-01")
        for listed in ([], [test]):
            self.cli.containers.return_value = held(*listed)
            self.assertEqual(self.facts(aks_record()).labels, Labels(((), ("cluster-one",)), False))

    def test_the_subscriptions_are_read_together(self) -> None:
        """One read serves the clusters of all of them: of those Resource Graph can read, as in the other parts."""
        self.cli.readable_subscriptions.side_effect = lambda asked: asked[:2]
        AzureFacts(self.cli, ["sub-one", "sub-two", "sub-three"], self.fees).facts(aks_record())
        self.assertEqual(self.cli.readable_subscriptions.mock_calls, [mock.call(("sub-one", "sub-two", "sub-three"))])
        self.assertEqual(self.cli.containers.mock_calls, [mock.call(("sub-one", "sub-two"))])


class UnheardTest(FactsTestCase):
    """Why what may say that a cluster isn't production, or that it is, wasn't read."""

    def test_only_a_cluster_that_says_nothing_itself_needs_what_holds_it(self) -> None:
        """Its group and subscription were read, were refused, or aren't listed."""
        records = [aks_record(tags={"env": value}) for value in ("dev", "prod", "other")]
        self.assertEqual([self.facts(record).unheard for record in records], [None, None, None])
        self.cli.containers.side_effect = AccessDenied("access denied")
        reason = "subscription and resource group tags not readable: access denied"
        self.assertEqual([self.facts(record).unheard for record in records], [None, None, reason])
        self.cli.containers.side_effect = None
        self.cli.containers.return_value = {}
        reason = "subscription and resource group tags not readable: Azure Resource Graph doesn't list them"
        self.assertEqual([self.facts(record).unheard for record in records], [None, None, reason])

    def test_a_group_that_was_read_tells_before_a_subscription_that_wasnt(self) -> None:
        """Nothing is missing where the group says it; where it says nothing, the subscription may."""
        for value, missing in (("dev", False), ("prod", False), ("other", True)):
            self.cli.containers.return_value = held(Container("sub-one", True, "group-one", {"env": value}, ""))
            self.assertIs(self.facts(aks_record()).unheard is not None, missing, value)


class OffTest(FactsTestCase):
    """How a cluster is turned off."""

    def test_a_cluster_that_azure_stops(self) -> None:
        """It stops with its machines; of any other only the apps go off."""
        for stoppable, off in ((True, Off.STOPPED), (False, Off.APPS)):
            self.assertIs(self.facts(aks_record(stoppable=stoppable)).off, off)


class TierTest(FactsTestCase):
    """The Standard tier's fee."""

    def tier(self, record: AksCluster) -> Union[Fee, str, None]:
        """Give what a record's tier could save."""
        return self.facts(record).tier

    def test_a_non_production_cluster_on_the_standard_tier_could_be_free(self) -> None:
        """Its own tags say so, or its group's name, or the offer of its subscription."""
        self.assertEqual(self.tier(aks_record("Standard", tags={"env": "dev"})), TO_FREE)
        self.cli.containers.return_value = held(SUBSCRIPTION, Container("sub-one", True, "group-one-test", {}, ""))
        self.assertEqual(self.tier(aks_record("Standard", resource_group="group-one-test")), TO_FREE)
        test = Container("sub-one", False, "Alpha", {}, "MSDNDevTest_2014-09-01")
        self.cli.containers.return_value = held(test, GROUP)
        self.assertEqual(self.tier(aks_record("Standard")), TO_FREE)

    def test_a_production_cluster_keeps_its_tier(self) -> None:
        """One that says so, one that says nothing, and one whose group says so below a subscription that doesn't."""
        self.assertIsNone(self.tier(aks_record("Standard", tags={"env": "prod"})))
        self.assertIsNone(self.tier(aks_record("Standard")))
        self.cli.containers.return_value = held(
            Container("sub-one", False, "Dev", {}, "MSDNDevTest_2014-09-01"),
            Container("sub-one", True, "group-one", {"env": "prod"}, ""),
        )
        self.assertIsNone(self.tier(aks_record("Standard")))

    def test_only_a_base_cluster_on_the_standard_tier_could_be_free(self) -> None:
        """Free pays nothing, Premium holds long-term support, and Automatic can't be Free."""
        dev = {"env": "dev"}
        for sku in (AksSku("Base", "Free"), AksSku("Base", "Premium"), AksSku("Automatic", "Standard")):
            with self.subTest(sku):
                self.assertIsNone(self.tier(aks_record(sku=sku, tags=dev)))

    def test_the_free_tier_takes_at_most_1000_machines(self) -> None:
        """A cluster of 1,000 could be free, and one of 1,001 couldn't."""
        self.assertEqual(self.tier(aks_record("Standard", tags={"env": "dev"}, machines=1000)), TO_FREE)
        self.assertIsNone(self.tier(aks_record("Standard", tags={"env": "dev"}, machines=1001)))

    def test_tags_that_cant_be_read_are_named_where_they_could_tell(self) -> None:
        """A cluster that says it is either itself needs none; one that says nothing is named, if it isn't free."""
        self.cli.containers.side_effect = AccessDenied("access denied")
        reason = "subscription and resource group tags not readable: access denied"
        self.assertEqual(self.tier(aks_record("Standard", tags={"env": "dev"})), TO_FREE)
        self.assertIsNone(self.tier(aks_record("Standard", tags={"env": "prod"})))
        self.assertEqual(self.tier(aks_record("Standard")), reason)
        self.assertIsNone(self.tier(aks_record("Free")))

    def test_tags_that_arent_listed_are_named_where_they_could_tell(self) -> None:
        """A group that isn't, a subscription that isn't; what the levels nearer than it say is heard."""
        reason = "subscription and resource group tags not readable: Azure Resource Graph doesn't list them"
        test = Container("sub-one", False, "Dev", {"env": "dev"}, "MSDNDevTest_2014-09-01")
        for listed in ([], [test], [GROUP]):
            with self.subTest(listed):
                self.cli.containers.return_value = held(*listed)
                self.assertEqual(self.tier(aks_record("Standard")), reason)
                self.assertEqual(self.tier(aks_record("Standard", tags={"env": "dev"})), TO_FREE)
                self.assertIsNone(self.tier(aks_record("Standard", tags={"env": "prod"})))
        for value, found in (("dev", TO_FREE), ("prod", None)):
            self.cli.containers.return_value = held(Container("sub-one", True, "group-one", {"env": value}, ""))
            self.assertEqual(self.tier(aks_record("Standard")), found, value)

    def test_the_name_of_a_group_whose_tags_werent_read_says_nothing(self) -> None:
        """Its tags come before its name, and may say production."""
        self.cli.containers.side_effect = AccessDenied("access denied")
        self.assertIsInstance(self.tier(aks_record("Standard", resource_group="group-dev")), str)

    def test_a_fee_with_no_price_is_named(self) -> None:
        """A meter that isn't listed, and a list that can't be read."""
        dev = aks_record("Standard", tags={"env": "dev"})
        self.fees.cluster.side_effect = PriceNotFound("no list price for Standard Uptime SLA in westeurope")
        self.assertEqual(self.tier(dev), "no list price for Standard Uptime SLA in westeurope")
        self.fees.cluster.side_effect = PriceListUnreachable("the public price list is not reachable")
        reason = "cluster fees not readable for westeurope: the public price list is not reachable"
        self.assertEqual(self.tier(dev), reason)


class SupportTest(FactsTestCase):
    """Long-term support's fee."""

    def support(self, record: AksCluster) -> Union[Fee, str, None]:
        """Give what a record's support could save."""
        return self.facts(record).support

    def test_long_term_support_costs_what_premium_costs_above_standard(self) -> None:
        """0.60 - 0.10 = 0.50 an hour, on production too; a non-production one counts here and not in its tier."""
        for tags in ({}, {"env": "prod"}, {"env": "dev"}):
            with self.subTest(tags):
                facts = self.facts(aks_record("Premium", support_plan=LONG_TERM, tags=tags))
                self.assertEqual((facts.tier, facts.support), (None, Fee("Premium tier to Standard", 0.5)))

    def test_only_a_premium_cluster_with_long_term_support_pays_it(self) -> None:
        """Azure turns the two on and off together, so either alone isn't known to pay it; nor is an Automatic one."""
        for record in (
            aks_record("Standard", support_plan=LONG_TERM),
            aks_record("Premium", support_plan="KubernetesOfficial"),
            aks_record(sku=AksSku("Automatic", "Premium"), support_plan=LONG_TERM),
        ):
            with self.subTest(record.sku):
                self.assertIsNone(self.support(record))

    def test_a_missing_meter_is_named(self) -> None:
        """Each of the two prices it needs is named when it isn't listed."""
        record = aks_record("Premium", support_plan=LONG_TERM)
        for missing in (AksFee.LONG_TERM, AksFee.STANDARD):

            def cluster(region: str, fee: AksFee, missing: AksFee = missing) -> float:
                if fee is missing:
                    raise PriceNotFound(f"no list price for {fee.value[1]} in {region}")
                return PRICES[fee]

            self.fees.cluster.side_effect = cluster
            with self.subTest(missing):
                self.assertEqual(self.support(record), f"no list price for {missing.value[1]} in westeurope")


class StoppedTest(FactsTestCase):
    """A stopped cluster."""

    def test_a_stopped_clusters_fees_stay(self) -> None:
        """It can only be started or deleted, so it can't leave its tier or long-term support; a running one can."""
        dev, held = {"env": "dev"}, aks_record("Premium", support_plan=LONG_TERM)
        for power, tier, support in (
            ("Stopped", None, None),
            ("Running", TO_FREE, Fee("Premium tier to Standard", 0.5)),
            (None, TO_FREE, Fee("Premium tier to Standard", 0.5)),
        ):
            with self.subTest(power):
                self.assertEqual(self.facts(aks_record("Standard", tags=dev, power=power)).tier, tier)
                self.assertEqual(self.facts(replace(held, power=power)).support, support)

    def test_a_cluster_that_is_being_deleted_keeps_its_fees_too(self) -> None:
        """Azure refuses any change to it. A cluster with a pool that is being deleted isn't one."""
        dev = {"env": "dev"}
        for states, tier in ((("Deleting", "Succeeded"), None), (("Succeeded", "Deleting"), TO_FREE), ((), TO_FREE)):
            with self.subTest(states):
                self.assertEqual(self.facts(aks_record("Standard", tags=dev, states=states)).tier, tier)
        facts = self.facts(aks_record("Premium", support_plan=LONG_TERM, states=("Deleting",)))
        self.assertIsNone(facts.support)


class HourlyTest(FactsTestCase):
    """All a cluster pays an hour for itself."""

    def test_each_kind_of_cluster_pays_its_own_fee(self) -> None:
        """Premium without long-term support is counted at the Standard tier's fee, the least it can pay."""
        cases: Tuple[Tuple[AksSku, Optional[str], float], ...] = (
            (AksSku("Base", "Free"), None, 0.0),
            (AksSku("Base", "Standard"), None, 0.1),
            (AksSku("Base", "Premium"), LONG_TERM, 0.6),
            (AksSku("Base", "Premium"), None, 0.1),
            (AksSku("Automatic", "Standard"), None, 0.16),
            (AksSku("Automatic", "Premium"), LONG_TERM, 0.16),
        )
        for sku, plan, hourly in cases:
            with self.subTest(sku, plan=plan):
                record = aks_record(sku=sku, support_plan=plan or "KubernetesOfficial")
                self.assertEqual(self.facts(record).hourly, hourly)

    def test_a_tier_the_run_doesnt_know_is_named(self) -> None:
        """A record that gives no tier, or a new one."""
        for sku in (AksSku("", ""), AksSku("Base", "Ultimate")):
            with self.subTest(sku):
                self.assertEqual(
                    self.facts(aks_record(sku=sku)).hourly, "cluster fees not known: no known pricing tier"
                )


class SettledTest(FactsTestCase):
    """Whether a change is running on a cluster."""

    def test_a_cluster_is_settled_once_every_change_has_ended(self) -> None:
        """However it ended, on the cluster and on each of its pools; a state that isn't given may be any."""
        for states, settled in (
            (("Succeeded", "Succeeded"), True),
            (("Succeeded", "Failed"), True),
            (("Canceled", "Succeeded"), True),
            (("Updating", "Succeeded"), False),
            (("Succeeded", "Upgrading"), False),
            (("Succeeded", ""), False),
        ):
            with self.subTest(states):
                self.assertIs(self.facts(aks_record(states=states)).settled, settled)
