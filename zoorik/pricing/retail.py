"""The Azure Retail Prices API, which every Azure price list reads: the items for a filter, every page followed."""

import urllib.parse
from dataclasses import dataclass
from typing import Dict, List, Optional

from zoorik.cloud.fields import Record, listed
from zoorik.system.http import HttpClient

RETAIL_PRICES_URL = "https://prices.azure.com/api/retail/prices"
# The version of the API whose items say what they cost on a savings plan: no other one does.
SAVINGS_PLAN_API = "2023-01-01-preview"
# How an item says that it is charged by the hour; memory is by the GiB and the hour.
HOUR_UNITS = ("1 Hour", "1/Hour", "1 GiB Hour")


@dataclass(frozen=True)
class HourlyItem:
    """One meter's price by the hour, in US dollars."""

    # Consumption, or DevTestConsumption for a subscription for development and testing.
    kind: str
    service: str
    product: str
    meter: str
    sku: str
    usd: float


def retail_items(http: HttpClient, query: str) -> List[Record]:
    """Read every item the Azure Retail Prices API gives for an OData filter, following its pages."""
    return _items(http, {"$filter": query})


def savings_plan_items(http: HttpClient, query: str) -> List[Record]:
    """Read the items for an OData filter, each with its savings plans' prices."""
    return _items(http, {"api-version": SAVINGS_PLAN_API, "$filter": query})


def hourly_items(http: HttpClient, query: str) -> List[HourlyItem]:
    """Read the items for an OData filter that cost something an hour; one that can't be read costs nothing."""
    return [item for item in listed(retail_items(http, query), _hourly_item).read if item.usd > 0]


def _hourly_item(record: Record) -> HourlyItem:
    """Read one item; one that isn't charged by the hour costs nothing an hour."""
    by_hour = record.text("unitOfMeasure") in HOUR_UNITS
    return HourlyItem(
        kind=record.text("type"),
        service=record.text("serviceName"),
        product=record.text("productName"),
        meter=record.text("meterName"),
        sku=record.text("skuName"),
        usd=record.number("unitPrice") if by_hour else 0.0,
    )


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
