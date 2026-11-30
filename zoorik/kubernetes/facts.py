"""What the run knows of a cluster beside its objects: what it pays for itself, and what its cloud's record says.

A fee that a change would take away is a Fee, or why it couldn't be known, or None where there is none to take away.
"""

from dataclasses import dataclass
from typing import Callable, Union

from zoorik.environment import Labels
from zoorik.errors import AssessmentError, PriceNotFound


@dataclass(frozen=True)
class Fee:
    """A fee an hour that a change to the cluster takes away, and that change."""

    change: str
    hourly: float


@dataclass(frozen=True)
class Facts:
    """One cluster's facts."""

    # What says whether it is production.
    labels: Labels
    # What its control plane's pricing tier costs above the one it could have.
    tier: Union[Fee, str, None]
    # What its Kubernetes version's longer support costs.
    support: Union[Fee, str, None]
    # All it pays an hour for itself, or why that couldn't be known.
    hourly: Union[float, str]
    # Whether no change is running on it or its pools.
    settled: bool


def fee_price(read: Callable[[], float], region: str) -> Union[float, str]:
    """Give the price that read gives for a fee in a region, or why there is none."""
    try:
        return read()
    except PriceNotFound as error:
        return str(error)
    except AssessmentError as error:
        return f"cluster fees not readable for {region}: {error}"
