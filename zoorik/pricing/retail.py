"""The Azure Retail Prices API, which both Azure price lists read: the items for a filter, every page followed."""

import urllib.parse
from typing import List, Optional

from zoorik.cloud.fields import Record
from zoorik.system.http import HttpClient

RETAIL_PRICES_URL = "https://prices.azure.com/api/retail/prices"


def retail_items(http: HttpClient, query: str) -> List[Record]:
    """Read every item the Azure Retail Prices API gives for an OData filter, following its pages."""
    url: Optional[str] = RETAIL_PRICES_URL + "?" + urllib.parse.urlencode({"$filter": query})
    items: List[Record] = []
    # The last page's link is null, or an empty text.
    while url:
        page = Record(http.get_json(url), "the Azure Retail Prices API")
        items.extend(page.records("Items"))
        url = page.optional_text("NextPageLink")
    return items
