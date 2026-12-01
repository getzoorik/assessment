"""The names the report shows: each one as it is, or under --anonymize as a short hash made fresh for each run.

A hash is a prefix for the kind of name, then 8 hex digits of SHA-256 over the run's salt, the kind and the name. The
same name gives the same hash all through one report, and a new one in the next run. Every name the customer chose is
hidden: subscriptions, accounts, clusters, node pools, namespaces, workloads, VMs, disks, other resources, the mount
points their reasons name, and the names a text holds. Machine types, disk types and regions stay. The console keeps
the real names: it is the user's own terminal.
"""

import hashlib
import re
from typing import Mapping

from zoorik.cloud.keys import AZURE
from zoorik.report.figures import DOT
from zoorik.savings import Item, Kind

DIGITS = 8
# A mount point inside a reason, such as /data: a slash that starts a word, up to a space or a mark that ends it.
MOUNT_POINT = re.compile(r"(?<![\w.])/[^\s,;()]+")
# A name inside a text: what stands in double quotes, or the namespace and name of a volume claim.
NAMED = re.compile(r'"[^"]+"|(?<=volume claim )[^\s,;()]+')


class Names:
    """Gives each name as the report shows it: the name itself, or under --anonymize its hash."""

    def __init__(self, salt: str, *, anonymize: bool) -> None:
        """Hash with salt when anonymize is on; otherwise show every name as it is."""
        self._salt = salt
        self._anonymize = anonymize

    def name(self, kind: Kind, value: str, within: str = "") -> str:
        """Give value, a name of kind, as the report shows it; within is what it is unique in, such as a namespace."""
        if not self._anonymize or kind is Kind.TYPE:
            return value
        identity = f"{self._salt}\0{kind.value}\0{within}\0{value}"
        return f"{kind.value}{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:DIGITS]}"

    def account(self, cloud: str, account: str, subscriptions: Mapping[str, str]) -> str:
        """Give a subscription by its name, or by its id where subscriptions has none, or an AWS account by its id."""
        if cloud == AZURE:
            return self.name(Kind.SUBSCRIPTION, subscriptions.get(account, account))
        return self.name(Kind.ACCOUNT, account)

    def item(self, item: Item) -> str:
        """Give an item's name: a node pool's is unique in its cluster, and a workload's in its namespace."""
        within = {Kind.POOL: item.place.cluster, Kind.WORKLOAD: item.place.namespace}
        return self.name(item.kind, item.name, within.get(item.kind, ""))

    def place(self, item: Item, subscriptions: Mapping[str, str]) -> str:
        """Give where an item is: its subscription or account, its region, and the cluster and namespace it is in."""
        place = item.place
        inside = ((Kind.CLUSTER, place.cluster), (Kind.NAMESPACE, place.namespace))
        # A cluster or a namespace isn't said to be in itself.
        names = [self.name(kind, value) for kind, value in inside if value and kind is not item.kind]
        # A commitment is in no account: it is for machines of any of them.
        account = self.account(place.cloud, place.account, subscriptions) if place.account else ""
        return DOT.join(filter(None, [account, place.region, *names]))

    def text(self, text: str) -> str:
        """Give a text as the report shows it: under --anonymize, each name in it hidden."""
        if not self._anonymize:
            return text
        return NAMED.sub(lambda found: self.name(Kind.RESOURCE, found.group(0).strip('"')), text)

    def mounts(self, reason: str) -> str:
        """Give a VM's reason as the report shows it: under --anonymize, each mount point it names hidden."""
        if not self._anonymize:
            return reason
        return MOUNT_POINT.sub(lambda point: self.name(Kind.MOUNT, point.group(0)), reason)
