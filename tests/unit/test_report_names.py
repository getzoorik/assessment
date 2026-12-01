"""The names the report shows: each as it is, or under --anonymize as a hash made fresh for each run."""

import unittest

from zoorik.cloud.keys import AWS, AZURE
from zoorik.report.names import Names
from zoorik.savings import Item, Kind, Place

SUBSCRIPTIONS = {"sub-id": "subscription-one"}
PLACE = Place(AZURE, "sub-id", "westeurope", "cluster-one", "shop")


class NamesTest(unittest.TestCase):
    """Names."""

    def test_without_anonymize_every_name_is_as_it_is(self) -> None:
        """Clusters, subscriptions by name, accounts by id and mount points all show as they are."""
        names = Names("0123456789abcdef", anonymize=False)
        self.assertEqual(names.name(Kind.CLUSTER, "cluster-one"), "cluster-one")
        self.assertEqual(names.account(AZURE, "sub-id", SUBSCRIPTIONS), "subscription-one")
        self.assertEqual(names.account(AWS, "123456789012", SUBSCRIPTIONS), "123456789012")
        self.assertEqual(names.mounts("/data is 90% full"), "/data is 90% full")

    def test_a_hash_is_the_kind_and_eight_hex_digits_the_same_all_through_a_run(self) -> None:
        """A name hashes the same way every time in one run, and another way with another run's salt."""
        names = Names("0123456789abcdef", anonymize=True)
        hashed = names.name(Kind.CLUSTER, "cluster-one")
        self.assertRegex(hashed, r"^cluster-[0-9a-f]{8}$")
        self.assertEqual(names.name(Kind.CLUSTER, "cluster-one"), hashed)
        self.assertNotEqual(Names("fedcba9876543210", anonymize=True).name(Kind.CLUSTER, "cluster-one"), hashed)

    def test_a_name_is_hashed_within_what_it_is_unique_in(self) -> None:
        """Two workloads called web in two namespaces get two hashes."""
        names = Names("0123456789abcdef", anonymize=True)
        self.assertNotEqual(names.name(Kind.WORKLOAD, "web", "shop"), names.name(Kind.WORKLOAD, "web", "tools"))

    def test_accounts_are_hashed_as_subscriptions_or_accounts(self) -> None:
        """An Azure subscription hashes its name, and an AWS account its id."""
        names = Names("0123456789abcdef", anonymize=True)
        self.assertEqual(
            names.account(AZURE, "sub-id", SUBSCRIPTIONS), names.name(Kind.SUBSCRIPTION, "subscription-one")
        )
        self.assertRegex(names.account(AWS, "123456789012", SUBSCRIPTIONS), r"^acct-[0-9a-f]{8}$")

    def test_a_subscription_with_no_name_is_given_by_its_id(self) -> None:
        """A resource's id can name a subscription in capitals, or one the run didn't list: its id is shown, or hashed.

        A name that isn't there must not stop the report.
        """
        shown, hidden = (Names("0123456789abcdef", anonymize=anonymize) for anonymize in (False, True))
        self.assertEqual(shown.account(AZURE, "SUB-ID", SUBSCRIPTIONS), "SUB-ID")
        self.assertEqual(hidden.account(AZURE, "SUB-ID", SUBSCRIPTIONS), hidden.name(Kind.SUBSCRIPTION, "SUB-ID"))

    def test_only_the_mount_points_of_a_reason_are_hashed(self) -> None:
        """Mount points become hashes; a machine type and a fraction stay as they are."""
        names = Names("0123456789abcdef", anonymize=True)
        hidden = names.mounts("/data and /var/lib/app are 90% full; m4.xlarge has 1/2 of its slots free")
        mount = r"mount-[0-9a-f]{8}"
        self.assertRegex(hidden, rf"^{mount} and {mount} are 90% full; m4\.xlarge has 1/2 of its slots free$")
        self.assertEqual(names.mounts("/data is full"), f"{names.name(Kind.MOUNT, '/data')} is full")


def item(kind: Kind, name: str, place: Place = PLACE) -> Item:
    """Give an item of kind, in shop on cluster-one unless place says otherwise."""
    return Item(kind, name, place, "", 1.0)


class ItemNamesTest(unittest.TestCase):
    """An item's name, where it is, and the names inside its texts."""

    def test_a_place_goes_from_the_account_to_the_namespace(self) -> None:
        """The subscription's name, the region, the cluster and the namespace; what there is none of is left out."""
        names = Names("0123456789abcdef", anonymize=False)
        everything = names.place(item(Kind.WORKLOAD, "web"), SUBSCRIPTIONS)
        self.assertEqual(everything, "subscription-one \xb7 westeurope \xb7 cluster-one \xb7 shop")
        account = names.place(item(Kind.RESOURCE, "ip-1", Place(AWS, "123456789012", "")), SUBSCRIPTIONS)
        self.assertEqual(account, "123456789012")

    def test_a_cluster_or_a_namespace_is_not_in_itself(self) -> None:
        """A cluster's place ends at its region, and a namespace's at its cluster."""
        names = Names("0123456789abcdef", anonymize=False)
        cluster = item(Kind.CLUSTER, "cluster-one", Place(AZURE, "sub-id", "westeurope", "cluster-one"))
        self.assertEqual(names.place(cluster, SUBSCRIPTIONS), "subscription-one \xb7 westeurope")
        namespace = names.place(item(Kind.NAMESPACE, "shop"), SUBSCRIPTIONS)
        self.assertEqual(namespace, "subscription-one \xb7 westeurope \xb7 cluster-one")

    def test_machines_of_any_account_are_in_a_region(self) -> None:
        """They have no account to show, and none to hide."""
        for anonymize in (False, True):
            names = Names("0123456789abcdef", anonymize=anonymize)
            for cloud in (AWS, AZURE):
                machines = item(Kind.TYPE, "5 \xd7 m5.large", Place(cloud, "", "eu-west-1"))
                self.assertEqual(names.place(machines, SUBSCRIPTIONS), "eu-west-1")

    def test_an_item_hashes_as_it_does_on_the_other_pages(self) -> None:
        """A node pool is hashed in its cluster, a workload in its namespace, and a VM alone, as on their own pages."""
        names = Names("0123456789abcdef", anonymize=True)
        self.assertEqual(names.item(item(Kind.POOL, "apps")), names.name(Kind.POOL, "apps", "cluster-one"))
        self.assertEqual(names.item(item(Kind.WORKLOAD, "web")), names.name(Kind.WORKLOAD, "web", "shop"))
        self.assertEqual(names.item(item(Kind.VM, "vm-one")), names.name(Kind.VM, "vm-one"))

    def test_a_place_is_hidden_but_its_region(self) -> None:
        """Under --anonymize the subscription, the cluster and the namespace are hashes."""
        place = Names("0123456789abcdef", anonymize=True).place(item(Kind.WORKLOAD, "web"), SUBSCRIPTIONS)
        hashed = "[0-9a-f]{8}"
        dot = " \xb7 "
        self.assertRegex(place, rf"^sub-{hashed}{dot}westeurope{dot}cluster-{hashed}{dot}ns-{hashed}$")

    def test_what_an_item_is_not_in_is_not_hashed(self) -> None:
        """An address is in no cluster and no namespace: its place ends at its region, with no hash of nothing."""
        address = item(Kind.RESOURCE, "ip-1", Place(AWS, "123456789012", "eu-west-1"))
        place = Names("0123456789abcdef", anonymize=True).place(address, SUBSCRIPTIONS)
        self.assertRegex(place, r"^acct-[0-9a-f]{8} \xb7 eu-west-1$")

    def test_a_machine_type_is_never_hidden(self) -> None:
        """A commitment's line names a type of the cloud's, which says nothing of the customer."""
        names = Names("0123456789abcdef", anonymize=True)
        self.assertEqual(names.item(item(Kind.TYPE, "3 \xd7 D4s v5")), "3 \xd7 D4s v5")

    def test_the_names_in_a_text_are_hidden(self) -> None:
        """What stands in double quotes and a volume claim's namespace and name are hashes; the rest stays."""
        names = Names("0123456789abcdef", anonymize=True)
        self.assertRegex(
            names.text('made for the volume claim shop/data-db-0, last on "vm one" (P30, 1/2 used)'),
            r"^made for the volume claim res-[0-9a-f]{8}, last on res-[0-9a-f]{8} \(P30, 1/2 used\)$",
        )
        self.assertEqual(names.text("metrics of eu-west-1 not read"), "metrics of eu-west-1 not read")

    def test_a_name_in_a_text_hashes_as_its_item_does(self) -> None:
        """A resource's name in a text and in its row are one hash, so a reader can match them."""
        names = Names("0123456789abcdef", anonymize=True)
        row = names.item(item(Kind.RESOURCE, "shop-web"))
        self.assertEqual(names.text('rules of "shop-web" not read'), f"rules of {row} not read")

    def test_a_text_is_as_it_is_without_anonymize(self) -> None:
        """Its quotes stay too."""
        text = 'made for the volume claim shop/data-db-0, last on "vm one"'
        self.assertEqual(Names("0123456789abcdef", anonymize=False).text(text), text)
