"""The clusters each cloud lists, and how each is read, decided from its settings."""

from typing import Dict, Sequence

from tests.replay.scenarios import AZURE_SCOPE, SUB
from tests.unit.clis import CloudTestCase, answer, az
from zoorik.cloud.azure import AzureCli
from zoorik.cloud.keys import AZURE
from zoorik.cloud.started import StartedCommands
from zoorik.kubectl.direct import DirectKubeApi
from zoorik.kubectl.invoke import InvokeKubeApi
from zoorik.kubernetes.discovery import STOPPED_REASON, AksDirect, AksSource, Found, Readers
from zoorik.kubernetes.model import NotAssessed


def record(name: str, **changes: object) -> Dict[str, object]:
    """Make one record of az aks list, with changes."""
    return {
        "name": name,
        "resourceGroup": "group-one",
        "location": "westeurope",
        "powerState": {"code": "Running"},
        **changes,
    }


def ignore(done: int, total: int) -> None:
    """Take a read's progress, which these tests don't check."""


class AksSourceTest(CloudTestCase):
    """AksSource."""

    def found(self, records: Sequence[Dict[str, object]]) -> Found:
        """List the clusters of the one subscription from records."""
        host, _ = self.host([answer(az("aks", "list", "--subscription", SUB), list(records))])
        azure = AzureCli(host, StartedCommands())
        readers = Readers(lambda config: DirectKubeApi(host, config), lambda cluster: InvokeKubeApi(azure, cluster))
        return AksSource(azure, AZURE_SCOPE, readers, False).clusters(ignore)

    def test_only_a_stopped_cluster_is_left_unread_for_its_power(self) -> None:
        """A cluster whose power Azure doesn't report, or reports as anything but Stopped, is read as a running one."""
        found = self.found(
            [
                record("cluster-running"),
                record("cluster-silent", powerState=None),
                record("cluster-starting", powerState={"code": "Starting"}),
                record("cluster-stopped", powerState={"code": "Stopped"}),
            ]
        )
        self.assertTrue(all(isinstance(target, AksDirect) for target in found.targets))
        self.assertEqual(
            [target.cluster.name for target in found.targets],
            ["cluster-running", "cluster-silent", "cluster-starting"],
        )
        self.assertEqual(
            found.not_assessed, (NotAssessed(AZURE, SUB, "westeurope", "cluster-stopped", STOPPED_REASON),)
        )
