"""What an EKS machine costs besides its price."""

from dataclasses import dataclass
from typing import Mapping, Optional, Tuple

from zoorik.kubernetes.catalogue import MachineType
from zoorik.kubernetes.extras import Extra
from zoorik.kubernetes.model import ClusterId, ClusterRead, ClusterState, Machine


@dataclass(frozen=True)
class EksExtras:
    """What the machines of one EKS cluster cost besides their price: nothing the run reads."""

    notes: Tuple[str, ...] = ()

    def machine(self, machine: Machine) -> Extra:
        """Give what goes when a machine goes."""
        return Extra()

    def new(self, pool: str, kind: MachineType) -> Optional[Extra]:
        """Give what a new machine of a type would cost in a pool."""
        return Extra()


class AwsExtras:
    """Reads what EKS machines cost besides their price."""

    def read(
        self, cluster: ClusterId, source: ClusterRead, state: ClusterState, types: Mapping[str, MachineType]
    ) -> EksExtras:
        """Read it for one cluster."""
        return EksExtras()
