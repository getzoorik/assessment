"""The Azure Retail Prices API, which every Azure price list reads: the items for a filter, every page followed.

Where a price changes, the list holds the old one beside the new one for some days, and one that was replaced before it
took effect too. They end, so of a meter's prices the one that holds the longest counts.
"""

import urllib.parse
from typing import Dict, List, Optional, Sequence

from zoorik.cloud.fields import Record
from zoorik.errors import UnexpectedResponse
from zoorik.system.http import HttpClient

RETAIL_PRICES_URL = "https://prices.azure.com/api/retail/prices"
# What two prices of one thing share, besides the use they start at.
METER_FIELDS = ("meterId", "armSkuName", "type", "reservationTerm")
# The end of a price that gives none, later than any other.
NO_END = "9999"


def retail_items(http: HttpClient, query: str) -> List[Record]:
    """Read every item the Azure Retail Prices API gives for an OData filter, but the prices that others replace."""
    url: Optional[str] = RETAIL_PRICES_URL + "?" + urllib.parse.urlencode({"$filter": query})
    items: List[Record] = []
    # The last page's link is null, or an empty text.
    while url:
        page = Record(http.get_json(url), "the Azure Retail Prices API")
        items.extend(page.records("Items"))
        url = page.optional_text("NextPageLink")
    return lasting(items)


def lasting(items: Sequence[Record]) -> List[Record]:
    """Give of each meter's prices those that hold the longest."""
    meters = list(map(meter, items))
    ends = [item.known_text("effectiveEndDate") or NO_END for item in items]
    last: Dict[str, str] = {}
    for each, end in zip(meters, ends):
        last[each] = max(end, last.get(each, end))
    return [item for item, each, end in zip(items, meters, ends) if end == last[each]]


def meter(item: Record) -> str:
    """Name what an item prices: its meter, its machine type, how it is bought, and the use the price starts at."""
    try:
        start = item.optional_number("tierMinimumUnits")
    except UnexpectedResponse:
        start = None
    return " ".join([*map(item.known_text, METER_FIELDS), str(start)])
