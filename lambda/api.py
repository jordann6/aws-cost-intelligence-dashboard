import json
import os
import boto3
from decimal import Decimal
from datetime import date, timedelta
from boto3.dynamodb.conditions import Key

CORS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type",
    "Access-Control-Allow-Methods": "GET,OPTIONS",
}


class _Enc(json.JSONEncoder):
    def default(self, o):
        return float(o) if isinstance(o, Decimal) else super().default(o)


def ok(data):
    return {
        "statusCode": 200,
        "headers": {**CORS, "Content-Type": "application/json"},
        "body": json.dumps(data, cls=_Enc),
    }


# --- FOCUS normalization -----------------------------------------------------
# FOCUS (FinOps Open Cost & Usage Specification) is the open schema that lets AWS,
# Azure, GCP, and SaaS cost data share one shape, so chargeback and unit economics
# work across providers instead of per-provider. Here the DAILY records are mapped
# to a FOCUS-conformant row at read time; the same column set is emitted by the
# Azure dashboard, so the two clouds join on one schema.
_FOCUS_CATEGORY = {
    "elastic compute cloud": "Compute",
    "lambda": "Compute",
    "fargate": "Compute",
    "simple storage service": "Storage",
    "elastic block store": "Storage",
    "dynamodb": "Databases",
    "relational database": "Databases",
    "elasticache": "Databases",
    "cloudfront": "Networking",
    "api gateway": "Networking",
    "route 53": "Networking",
    "key management": "Security",
    "cloudwatch": "Management and Governance",
}


def _focus_category(service):
    s = service.lower()
    if service.startswith("LLM/"):
        return "AI and Machine Learning"
    for needle, cat in _FOCUS_CATEGORY.items():
        if needle in s:
            return cat
    return "Other"


def _focus_row(item):
    service = item["service"]
    day = item["date"]
    end = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    if service.startswith("LLM/"):
        provider = service.split("/", 1)[1]
        service_name = f"{provider} API"
    else:
        provider = "AWS"
        service_name = service
    return {
        "ProviderName": provider,
        "BillingCurrency": "USD",
        "ChargePeriodStart": f"{day}T00:00:00Z",
        "ChargePeriodEnd": f"{end}T00:00:00Z",
        "ChargeCategory": "Usage",
        "ServiceName": service_name,
        "ServiceCategory": _focus_category(service),
        "BilledCost": item["cost"],
        "EffectiveCost": item["cost"],
    }


def handler(event, context):
    if event.get("requestContext", {}).get("http", {}).get("method") == "OPTIONS":
        return {"statusCode": 200, "headers": CORS, "body": ""}

    table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    path = event.get("rawPath", "/")

    if path == "/costs":
        today = date.today().strftime("%Y-%m-%d")
        start = (date.today() - timedelta(days=30)).strftime("%Y-%m-%d")
        resp = table.query(
            KeyConditionExpression=Key("pk").eq("DAILY") & Key("sk").between(f"{start}#", f"{today}#~")
        )
        return ok(resp.get("Items", []))

    if path == "/anomalies":
        today = date.today().strftime("%Y-%m-%d")
        start = (date.today() - timedelta(days=7)).strftime("%Y-%m-%d")
        resp = table.query(
            KeyConditionExpression=Key("pk").eq("ANOMALY") & Key("sk").between(f"{start}#", f"{today}#~")
        )
        return ok(resp.get("Items", []))

    if path == "/forecast":
        resp = table.query(
            KeyConditionExpression=Key("pk").eq("FORECAST")
        )
        return ok(resp.get("Items", []))

    if path == "/tags":
        resp = table.query(
            KeyConditionExpression=Key("pk").eq("TAG_ISSUE"),
            Limit=100,
        )
        return ok(resp.get("Items", []))

    if path == "/costs-by-tag":
        today = date.today().strftime("%Y-%m-%d")
        start = (date.today() - timedelta(days=30)).strftime("%Y-%m-%d")
        resp = table.query(
            KeyConditionExpression=Key("pk").eq("DAILY_TAG") & Key("sk").between(f"{start}#", f"{today}#~")
        )
        return ok(resp.get("Items", []))

    if path == "/coverage":
        resp = table.query(KeyConditionExpression=Key("pk").eq("COVERAGE"))
        return ok(resp.get("Items", []))

    if path == "/waste":
        resp = table.query(KeyConditionExpression=Key("pk").eq("WASTE"), Limit=100)
        return ok(resp.get("Items", []))

    if path == "/unit-economics":
        today = date.today().strftime("%Y-%m-%d")
        start = (date.today() - timedelta(days=30)).strftime("%Y-%m-%d")
        resp = table.query(
            KeyConditionExpression=Key("pk").eq("UNIT_ECON") & Key("sk").between(f"{start}#", f"{today}#~")
        )
        return ok(resp.get("Items", []))

    # Landing zone views, populated only by the Athena ingester over the org CUR.
    lz_views = {
        "/costs-by-account": "DAILY_ACCOUNT",
        "/costs-by-cost-center": "DAILY_CC",
        "/data-transfer": "DATA_TRANSFER",
        "/untagged": "UNTAGGED",
    }
    if path in lz_views:
        today = date.today().strftime("%Y-%m-%d")
        start = (date.today() - timedelta(days=30)).strftime("%Y-%m-%d")
        resp = table.query(
            KeyConditionExpression=Key("pk").eq(lz_views[path]) & Key("sk").between(f"{start}#", f"{today}#~")
        )
        return ok(resp.get("Items", []))

    if path == "/focus":
        today = date.today().strftime("%Y-%m-%d")
        start = (date.today() - timedelta(days=30)).strftime("%Y-%m-%d")
        resp = table.query(
            KeyConditionExpression=Key("pk").eq("DAILY") & Key("sk").between(f"{start}#", f"{today}#~")
        )
        return ok([_focus_row(i) for i in resp.get("Items", [])])

    return {
        "statusCode": 404,
        "headers": {**CORS, "Content-Type": "application/json"},
        "body": json.dumps({"error": "not found"}),
    }
