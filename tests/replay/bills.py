"""Made-up bills for the tests: the calls that read them, over 30 days, and their answers."""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Sequence, Tuple, Union

from zoorik.cloud.aws import AWS
from zoorik.cloud.azure import AZURE
from zoorik.cloud.cli import Window

# 14 October to 12 November.
DAYS = Window(datetime(2026, 10, 14, tzinfo=timezone.utc), datetime(2026, 11, 13, tzinfo=timezone.utc))

# What is asked of a subscription's bill.
COST_DATASET: Dict[str, object] = {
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
}
COSTS_URL = "/subscriptions/sub-one/providers/Microsoft.CostManagement/query?api-version=2023-11-01"
COMPUTE = "Amazon Elastic Compute Cloud - Compute"

# A row of a subscription's bill: what is paid, the quantity, the pricing model and the meter.
Row = Sequence[Union[float, str, None]]
# A group of an account's bill: its keys, its quantity, the quantity's unit and what is paid.
Group = Tuple[Sequence[str], str, str, str]


@dataclass(frozen=True)
class AccountBill:
    """An account's bill over some days."""

    account: str
    days: Window


BILL = AccountBill("account-one", DAYS)


def cost_query(url: str, days: Window = DAYS) -> List[str]:
    """Give the Cost Management call that reads a page of a subscription's bill."""
    last = days.end - timedelta(seconds=1)
    period = {"from": f"{days.start:%Y-%m-%dT%H:%M:%SZ}", "to": f"{last:%Y-%m-%dT%H:%M:%SZ}"}
    asked = {"type": "AmortizedCost", "timeframe": "Custom", "timePeriod": period, "dataset": COST_DATASET}
    return ["az", "rest", "--method", "post", "--url", url, "--body", json.dumps(asked), *AZURE.output]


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


def cost_and_usage(
    service: str, record_types: Sequence[str], groups: Sequence[str], token: str = "", bill: AccountBill = BILL
) -> List[str]:
    """Give the Cost Explorer call that reads a page of an account's lines of one service and kind."""
    terms = (("LINKED_ACCOUNT", [bill.account]), ("SERVICE", [service]), ("RECORD_TYPE", list(record_types)))
    expression = {"And": [{"Dimensions": {"Key": key, "Values": values}} for key, values in terms]}
    period = f"Start={bill.days.start:%Y-%m-%d},End={bill.days.end:%Y-%m-%d}"
    argv = ["aws", "ce", "get-cost-and-usage", "--time-period", period, "--granularity", "MONTHLY"]
    argv += ["--metrics", "NetAmortizedCost", "UsageQuantity", "--filter", json.dumps(expression)]
    argv += ["--group-by", *(f"Type=DIMENSION,Key={group}" for group in groups), "--region", "us-east-1"]
    return [*argv, *(["--next-page-token", token] if token else []), *AWS.output]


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
