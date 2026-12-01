"""Cluster fees and support fees."""

import unittest
from typing import List, Sequence, Tuple, Union

from zoorik.cloud.keys import AWS, AZURE
from zoorik.environment import Labels
from zoorik.kubernetes.facts import Facts, Fee, Off
from zoorik.kubernetes.fees import cluster_fees, support_fees
from zoorik.kubernetes.model import ClusterId
from zoorik.savings import Item, Kind, Place, Saving


def aks(name: str) -> ClusterId:
    """Name an AKS cluster."""
    return ClusterId(AZURE, "sub-one", "westeurope", name)


def eks(name: str) -> ClusterId:
    """Name an EKS cluster."""
    return ClusterId(AWS, "111122223333", "eu-west-1", name)


def known(tier: Union[Fee, str, None] = None, support: Union[Fee, str, None] = None) -> Facts:
    """Make a cluster's facts from what its tier and its support could save."""
    return Facts(Labels((), False), tier, support, 0.0, True, None, Off.APPS)


TO_FREE = Fee("Standard tier to Free", 0.1)
EXTENDED = Fee("1.33 is in extended support", 0.5)


def month(saving: Saving) -> List[Tuple[str, float]]:
    """Give each item's name and dollars a month, to the cent."""
    return [(item.name, round(item.dollars, 2)) for item in saving.items]


class ClusterFeesTest(unittest.TestCase):
    """Row 29."""

    def test_each_fee_is_paid_730_hours_a_month(self) -> None:
        """0.10 x 730 = 73; 1.65 x 730 = 1,204.50; 3.40 x 730 = 2,482; 6.90 x 730 = 5,037; 13.90 x 730 = 10,147.

        73 + 1,204.50 + 2,482 + 5,037 + 10,147 = 18,943.50, which is $18,944.
        """
        tiers = (("xl", 1.65), ("2xl", 3.4), ("4xl", 6.9), ("8xl", 13.9))
        clusters = [(aks("dev"), known(TO_FREE))]
        clusters += [(eks(name), known(Fee(f"tier-{name} to standard", price))) for name, price in tiers]
        saving = cluster_fees(clusters)
        self.assertEqual(
            month(saving), [("8xl", 10147.0), ("4xl", 5037.0), ("2xl", 2482.0), ("xl", 1204.5), ("dev", 73.0)]
        )
        self.assertEqual(saving.month, 18944)

    def test_the_row_says_what_it_is_what_it_assumes_and_what_to_do(self) -> None:
        """An item is a cluster, in its subscription or account, with the change that saves its fee."""
        saving = cluster_fees([(aks("dev"), known(TO_FREE))])
        place = Place(AZURE, "sub-one", "westeurope")
        self.assertEqual(saving.items, (Item(Kind.CLUSTER, "dev", place, "Standard tier to Free", 73.0),))
        self.assertEqual(
            (saving.row, saving.assumption, saving.todo, saving.unread),
            (
                "Cluster fees",
                "the standard or Free control plane is enough",
                "Change the cluster's pricing tier (AKS: first turn cost analysis off, if it is on).",
                (),
            ),
        )

    def test_a_fee_that_isnt_known_is_named_once(self) -> None:
        """Two clusters lack the same reading, a third another; a cluster with no such fee is left out."""
        size = "control plane database size not read"
        clusters: Sequence[Tuple[ClusterId, Facts]] = [
            (eks("one"), known(size)),
            (eks("two"), known("no list price for AmazonEKS 16XL-ProvisionedTier in eu-west-1")),
            (eks("three"), known(size)),
            (eks("four"), known()),
        ]
        saving = cluster_fees(clusters)
        self.assertEqual(saving.items, ())
        self.assertEqual(saving.unread, (size, "no list price for AmazonEKS 16XL-ProvisionedTier in eu-west-1"))


class SupportFeesTest(unittest.TestCase):
    """Row 9."""

    def test_each_fee_is_paid_730_hours_a_month(self) -> None:
        """0.50 x 730 = 365 each, so $730."""
        saving = support_fees(
            [(aks("old"), known(None, Fee("Premium tier to Standard", 0.5))), (eks("a"), known(None, EXTENDED))]
        )
        self.assertEqual(month(saving), [("a", 365.0), ("old", 365.0)])
        self.assertEqual(saving.month, 730)

    def test_the_row_says_what_it_is_and_what_to_do(self) -> None:
        """It assumes nothing: each item says why its cluster pays the fee."""
        saving = support_fees([(eks("a"), known(None, EXTENDED))])
        place = Place(AWS, "111122223333", "eu-west-1")
        self.assertEqual(saving.items, (Item(Kind.CLUSTER, "a", place, "1.33 is in extended support", 365.0),))
        self.assertEqual((saving.row, saving.assumption, saving.unread), ("Support fees", "", ()))
        self.assertEqual(
            saving.todo,
            "Upgrade Kubernetes to a version in standard support (AKS: then leave long-term support).",
        )

    def test_a_support_that_isnt_known_is_named(self) -> None:
        """It isn't in the cluster fees, and its tier isn't here."""
        clusters = [(eks("a"), known(TO_FREE, "Kubernetes versions not readable for eu-west-1: access denied"))]
        self.assertEqual(
            support_fees(clusters).unread, ("Kubernetes versions not readable for eu-west-1: access denied",)
        )
        self.assertEqual((support_fees(clusters).items, cluster_fees(clusters).unread), ((), ()))

    def test_one_cluster_may_pay_both(self) -> None:
        """A 2XL control plane on 1.33: 2,482 for its tier and 365 for its support, two fees."""
        clusters = [(eks("a"), known(Fee("tier-2xl to standard", 3.4), EXTENDED))]
        self.assertEqual((cluster_fees(clusters).month, support_fees(clusters).month), (2482, 365))
