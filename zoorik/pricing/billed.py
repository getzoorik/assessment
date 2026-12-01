"""List prices by the name a bill gives what it charges for: an Azure meter's id, or an AWS usage type."""

from typing import Dict, Hashable, Mapping, Set, TypeVar

Price = TypeVar("Price", bound=Hashable)


def one_price(found: Mapping[str, Set[Price]]) -> Dict[str, Price]:
    """Give the price of each name that has one; a name with several, such as a graduated meter's, has none."""
    return {name: next(iter(prices)) for name, prices in found.items() if len(prices) == 1}
