import os
import boto3
from datetime import date, timedelta
from decimal import Decimal
from boto3.dynamodb.conditions import Attr

CENTS_PER_DOLLAR = Decimal("100")


def handler(event, context):
    region = os.environ.get("AWS_REGION_VAR", "us-east-1")
    dynamodb = boto3.resource("dynamodb", region_name=region)

    dashboard_table = dynamodb.Table(os.environ["TABLE_NAME"])
    gateway_table = dynamodb.Table(os.environ["LLM_GATEWAY_TABLE_NAME"])

    yesterday = (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")
    today = date.today().strftime("%Y-%m-%d")

    # Scan gateway request log for all records timestamped yesterday.
    # ISO timestamps are lexicographically sortable, so gte/lt on the date prefix works.
    items = []
    scan_kwargs = {
        "FilterExpression": Attr("timestamp").gte(f"{yesterday}T00:00:00")
        & Attr("timestamp").lt(f"{today}T00:00:00"),
        "ProjectionExpression": "#p, estimated_cost_cents, input_tokens, output_tokens, cached",
        "ExpressionAttributeNames": {"#p": "provider"},
    }

    while True:
        response = gateway_table.scan(**scan_kwargs)
        items.extend(response.get("Items", []))
        if "LastEvaluatedKey" not in response:
            break
        scan_kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]

    if not items:
        return {"statusCode": 200, "message": "No LLM requests found", "date": yesterday}

    # Aggregate per provider. Cost alone answers "what did we spend"; unit
    # economics answers "what did we spend per thing", which is the metric that
    # scales with the business instead of the calendar. Requests give cost per
    # inference, tokens give cost per 1k tokens, and the cache hit rate is the
    # one lever that moves both without touching a model.
    def _zero():
        return {
            "cost_cents": Decimal("0"),
            "requests": 0,
            "input_tokens": Decimal("0"),
            "output_tokens": Decimal("0"),
            "cached": 0,
        }

    agg: dict[str, dict] = {}
    for item in items:
        provider = item.get("provider", "unknown")
        a = agg.setdefault(provider, _zero())
        a["cost_cents"] += Decimal(str(item.get("estimated_cost_cents", 0)))
        a["requests"] += 1
        a["input_tokens"] += Decimal(str(item.get("input_tokens", 0)))
        a["output_tokens"] += Decimal(str(item.get("output_tokens", 0)))
        if item.get("cached"):
            a["cached"] += 1

    def q(v, places="0.0001"):
        return Decimal(str(v)).quantize(Decimal(places))

    with dashboard_table.batch_writer() as batch:
        for provider, a in agg.items():
            service_name = f"LLM/{provider.capitalize()}"
            cost_dollars = q(a["cost_cents"] / CENTS_PER_DOLLAR)
            total_tokens = a["input_tokens"] + a["output_tokens"]

            # Existing DAILY record: unchanged, so cost trend/anomaly/forecast
            # keep working exactly as before.
            batch.put_item(Item={
                "pk": "DAILY",
                "sk": f"{yesterday}#{service_name}",
                "date": yesterday,
                "service": service_name,
                "cost": cost_dollars,
            })

            # New UNIT_ECON record: the "per thing" view. Guard the divisions so
            # a provider with cost but zero counted tokens does not blow up.
            cost_per_inference = q(cost_dollars / a["requests"], "0.000001") if a["requests"] else Decimal("0")
            cost_per_1k = q(cost_dollars / (total_tokens / Decimal("1000")), "0.000001") if total_tokens > 0 else Decimal("0")
            cache_hit_rate = q(Decimal(a["cached"]) / a["requests"], "0.0001") if a["requests"] else Decimal("0")

            batch.put_item(Item={
                "pk": "UNIT_ECON",
                "sk": f"{yesterday}#{service_name}",
                "date": yesterday,
                "service": service_name,
                "cost": cost_dollars,
                "requests": a["requests"],
                "input_tokens": int(a["input_tokens"]),
                "output_tokens": int(a["output_tokens"]),
                "total_tokens": int(total_tokens),
                "cost_per_inference_usd": cost_per_inference,
                "cost_per_1k_tokens_usd": cost_per_1k,
                "cache_hit_rate": cache_hit_rate,
            })

    return {
        "statusCode": 200,
        "message": "LLM cost + unit economics ingestion complete",
        "date": yesterday,
        "providers": {p: float(a["cost_cents"] / CENTS_PER_DOLLAR) for p, a in agg.items()},
    }
