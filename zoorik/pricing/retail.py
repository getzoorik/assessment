"""The Azure Retail Prices API, which both Azure price lists read: the items for a filter, every page followed."""

import urllib.parse
from typing import Dict, List, Optional

from zoorik.cloud.fields import Record
from zoorik.system.http import HttpClient

RETAIL_PRICES_URL = "https://prices.azure.com/api/retail/prices"
# The version of the API whose items say what they cost on a savings plan: no other one does.
SAVINGS_PLAN_API = "2023-01-01-preview"


def retail_items(http: HttpClient, query: str) -> List[Record]:
    """Read every item the Azure Retail Prices API gives for an OData filter, following its pages."""
    return _items(http, {"$filter": query})


def savings_plan_items(http: HttpClient, query: str) -> List[Record]:
    """Read the items for an OData filter, each with its savings plans' prices."""
    return _items(http, {"api-version": SAVINGS_PLAN_API, "$filter": query})


def _items(http: HttpClient, parameters: Dict[str, str]) -> List[Record]:
    """Read the items of every page of one read."""
    url: Optional[str] = RETAIL_PRICES_URL + "?" + urllib.parse.urlencode(parameters)
    items: List[Record] = []
    # The last page's link is null, or an empty text.
    while url:
        page = Record(http.get_json(url), "the Azure Retail Prices API")
        items.extend(page.records("Items"))
        url = page.optional_text("NextPageLink")
    return items
