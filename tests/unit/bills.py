"""Made-up bills for the tests: the calls that read them, over 14 October to 12 November, and their answers."""

import json
from datetime import datetime, timezone
from typing import Dict, List, Sequence, Tuple, Union

from tests.unit.clis import aws, az
from zoorik.cloud.cli import Window

DAYS = Window(datetime(2026, 10, 14, tzinfo=timezone.utc), datetime(2026, 11, 13, tzinfo=timezone.utc))

COST_QUERY: Dict[str, object] = {
    "type": "AmortizedCost",
    "timeframe": "Custom",
    "timePeriod": {"from": "2026-10-14T00:00:00Z", "to": "2026-11-12T23:59:59Z"},
    "dataset": {
        "granularity": "None",
        "aggregation": {
            "CostUSD": {"name": "CostUSD", "function": "Sum"},
            "UsageQuantity": {"name": "UsageQuantity", "function": "Sum"},
        },
        "grouping": [{"type": "Dimension", "name": "PricingModel"}, {"type": "Dimension", "name": "ResourceGuid"}],
        "filter": {
            "and": [
                {"dimensions": {"name": "MeterCategory", "operator": "In", "values": ["Virtual Machines", "Storage"]}},
                {"dimensions": {"name": "ChargeType", "operator": "In", "values": ["Usage"]}},
            ]
        },
    },
}
COSTS_URL = "/subscriptions/sub-one/providers/Microsoft.CostManagement/query?api-version=2023-11-01"
COMPUTE = "Amazon Elastic Compute Cloud - Compute"

# A row of a subscription's bill: what is paid, the quantity, the pricing model and the meter.
Row = Sequence[Union[float, str, None]]
# A group of an account's bill: its keys, its quantity, the quantity's unit and what is paid.
Group = Tuple[Sequence[str], str, str, str]


def cost_query(url: str) -> List[str]:
    """Give the Cost Management call that reads a page of a subscription's bill."""
    return az("rest", "--method", "post", "--url", url, "--body", json.dumps(COST_QUERY))


def cost_page(rows: Sequence[Row], following: str = "") -> Dict[str, object]:
    """Make a page of a subscription's bill, with the URL of the page that follows it."""
    columns = [
        {"name": "CostUSD", "type": "Number"},
        {"name": "UsageQuantity", "type": "Number"},
        {"name": "PricingModel", "type": "String"},
        {"name": "ResourceGuid", "type": "String"},
        {"name": "Currency", "type": "String"},
    ]
    full = [[*row, "USD"] for row in rows]
    return {"id": "page-one", "properties": {"nextLink": following or None, "columns": columns, "rows": full}}


def cost_and_usage(service: str, record_types: Sequence[str], groups: Sequence[str], token: str = "") -> List[str]:
    """Give the Cost Explorer call that reads a page of an account's lines of one service and kind."""
    terms = (("LINKED_ACCOUNT", ["account-one"]), ("SERVICE", [service]), ("RECORD_TYPE", list(record_types)))
    expression = {"And": [{"Dimensions": {"Key": key, "Values": values}} for key, values in terms]}
    argv = ["ce", "get-cost-and-usage", "--time-period", "Start=2026-10-14,End=2026-11-13", "--granularity", "MONTHLY"]
    argv += ["--metrics", "NetAmortizedCost", "UsageQuantity", "--filter", json.dumps(expression)]
    argv += ["--group-by", *(f"Type=DIMENSION,Key={group}" for group in groups), "--region", "us-east-1"]
    return aws(*argv, *(["--next-page-token", token] if token else []))


def cost_month(groups: Sequence[Group]) -> Dict[str, object]:
    """Make what an account's lines come to in a month, or in a part of one."""
    listed = [
        {
            "Keys": list(keys),
            "Metrics": {
                "NetAmortizedCost": {"Amount": paid, "Unit": "USD"},
                "UsageQuantity": {"Amount": quantity, "Unit": unit},
            },
        }
        for keys, quantity, unit, paid in groups
    ]
    return {"TimePeriod": {"Start": "2026-10-14", "End": "2026-11-01"}, "Total": {}, "Groups": listed}
