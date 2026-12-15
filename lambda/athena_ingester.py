"""Landing zone mode ingester: reads the org-wide CUR 2.0 table in the finops
account through Athena and writes the same single-table records the standalone
Cost Explorer ingester does, plus the views only the CUR can answer (spend by
account, by CostCenter, by workload tag, data transfer, untagged spend).

lambda/analyzer.py reads the DAILY partition and is reused unchanged.
"""
import csv
import io
import json
import re
import os
import time
from datetime import date, timedelta
from decimal import Decimal

import boto3

WORKGROUP = os.environ.get("ATHENA_WORKGROUP", "finops")
DATABASE = os.environ.get("GLUE_DATABASE", "finops")
TABLE = os.environ.get("CUR_TABLE", "cur2")
WORKLOAD_TAG = os.environ.get("WORKLOAD_TAG", "Project")
REQUIRED_TAGS = json.loads(os.environ.get("REQUIRED_TAGS", '["Environment", "Project", "ManagedBy", "CostCenter"]'))
COST_CATEGORY = os.environ.get("COST_CATEGORY", "cost-center")
REPORT_BUCKET = os.environ.get("REPORT_BUCKET", "")
LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS", "30"))
POLL_SECONDS = 2
MAX_WAIT_SECONDS = 240

PARTITION = {
    "account": "DAILY_ACCOUNT", "cost_center": "DAILY_CC", "workload": "DAILY_TAG",
    "data_transfer": "DATA_TRANSFER", "untagged": "UNTAGGED", "tag_compliance": "TAG_ISSUE",
}


def tag_expr(key):
    """CUR 2.0 keeps user tags in the resource_tags map under a user_ prefix. The
    key part is not guaranteed to keep its case, and Data Exports writes it in
    snake_case (CostCenter arrives as user_cost_center), so read the tag as
    written, in lowercase and in snake_case, and treat an empty string as missing."""
    snake = re.sub(r"(?<!^)(?=[A-Z])", "_", key).lower()
    keys = list(dict.fromkeys([f"user_{key}", f"user_{key.lower()}", f"user_{snake}"]))
    parts = ", ".join(f"NULLIF(element_at(resource_tags, '{k}'), '')" for k in keys)
    return f"coalesce({parts})"


def _period_filter(start):
    """Limit the scan to the billing-period partitions the window touches."""
    first = date.fromisoformat(start).strftime("%Y-%m")
    return f"billing_period >= '{first}'"


def _where(start):
    return (
        f"{_period_filter(start)} "
        f"AND date(line_item_usage_start_date) >= date '{start}'"
    )


def build_queries(start):
    """One query per view. Returned as {name: sql}; every query groups by day."""
    day = "date_format(line_item_usage_start_date, '%Y-%m-%d')"
    cc = f"coalesce({tag_expr('CostCenter')}, element_at(cost_category, '{COST_CATEGORY}'), 'unallocated')"
    workload = tag_expr(WORKLOAD_TAG)
    service = "coalesce(element_at(product, 'product_name'), line_item_product_code)"
    base = f"FROM {DATABASE}.{TABLE} WHERE {_where(start)}"
    cost = "sum(line_item_unblended_cost)"

    present = ", ".join(
        f"({tag_expr(t)} IS NOT NULL) AS has_{t.lower()}" for t in REQUIRED_TAGS
    )
    missing_filter = " OR ".join(f"{tag_expr(t)} IS NULL" for t in REQUIRED_TAGS)

    return {
        "service": f"SELECT {day} AS day, {service} AS service, {cost} AS cost {base} GROUP BY 1, 2",
        "account": (
            f"SELECT {day} AS day, line_item_usage_account_id AS account, "
            f"max(line_item_usage_account_name) AS account_name, {cost} AS cost {base} GROUP BY 1, 2"
        ),
        "cost_center": f"SELECT {day} AS day, {cc} AS cost_center, {cost} AS cost {base} GROUP BY 1, 2",
        "workload": f"SELECT {day} AS day, coalesce({workload}, 'No {WORKLOAD_TAG}') AS workload, {cost} AS cost {base} GROUP BY 1, 2",
        "data_transfer": (
            f"SELECT {day} AS day, line_item_usage_account_id AS account, "
            "CASE WHEN line_item_usage_type LIKE '%NatGateway-Bytes%' THEN 'NAT gateway' "
            "WHEN line_item_usage_type LIKE '%TransitGateway-Bytes%' THEN 'Transit Gateway' "
            "ELSE 'Data transfer' END AS kind, "
            f"{cost} AS cost, sum(line_item_usage_amount) AS gb {base} "
            "AND (line_item_usage_type LIKE '%NatGateway-Bytes%' "
            "OR line_item_usage_type LIKE '%TransitGateway-Bytes%' "
            "OR line_item_usage_type LIKE '%DataTransfer%') GROUP BY 1, 2, 3"
        ),
        "untagged": (
            f"SELECT {day} AS day, line_item_usage_account_id AS account, {service} AS service, "
            f"{cost} AS cost {base} AND {workload} IS NULL GROUP BY 1, 2, 3 HAVING {cost} > 0"
        ),
        "tag_compliance": (
            f"SELECT line_item_usage_account_id AS account, line_item_resource_id AS resource, "
            f"{cost} AS cost, {present} {base} "
            "AND line_item_resource_id <> '' AND line_item_line_item_type = 'Usage' "
            f"AND ({missing_filter}) GROUP BY 1, 2, {', '.join(str(i) for i in range(4, 4 + len(REQUIRED_TAGS)))}"
        ),
    }


def run_query(athena, sql):
    """Run one query to completion and return rows as a list of dicts."""
    qid = athena.start_query_execution(
        QueryString=sql,
        WorkGroup=WORKGROUP,
        QueryExecutionContext={"Database": DATABASE},
    )["QueryExecutionId"]
    deadline = time.monotonic() + MAX_WAIT_SECONDS
    while True:
        state = athena.get_query_execution(QueryExecutionId=qid)["QueryExecution"]["Status"]
        if state["State"] == "SUCCEEDED":
            break
        if state["State"] in ("FAILED", "CANCELLED"):
            raise RuntimeError(f"athena {qid} {state['State']}: {state.get('StateChangeReason', '')}")
        if time.monotonic() > deadline:
            athena.stop_query_execution(QueryExecutionId=qid)
            raise TimeoutError(f"athena {qid} still running after {MAX_WAIT_SECONDS}s")
        time.sleep(POLL_SECONDS)

    rows, header = [], None
    for page in athena.get_paginator("get_query_results").paginate(QueryExecutionId=qid):
        for raw in page["ResultSet"]["Rows"]:
            cells = [c.get("VarCharValue") for c in raw["Data"]]
            if header is None:
                header = cells
                continue
            rows.append(dict(zip(header, cells)))
    return rows


def dec(value):
    return Decimal(str(round(float(value or 0), 6)))


def _clear_partition(table, pk):
    from boto3.dynamodb.conditions import Key
    kwargs = {"KeyConditionExpression": Key("pk").eq(pk), "ProjectionExpression": "pk, sk"}
    with table.batch_writer() as batch:
        while True:
            resp = table.query(**kwargs)
            for item in resp.get("Items", []):
                batch.delete_item(Key={"pk": item["pk"], "sk": item["sk"]})
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def to_items(name, rows):
    """Map query rows to single-table items. Pure, so it is unit tested."""
    items = []
    for r in rows:
        cost = dec(r.get("cost"))
        if name != "tag_compliance" and cost <= 0:
            continue
        day = r.get("day")
        if name == "service":
            items.append({"pk": "DAILY", "sk": f"{day}#{r['service']}", "date": day,
                          "service": r["service"], "cost": cost})
        elif name == "account":
            items.append({"pk": "DAILY_ACCOUNT", "sk": f"{day}#{r['account']}", "date": day,
                          "account": r["account"], "account_name": r.get("account_name") or "",
                          "cost": cost})
        elif name == "cost_center":
            items.append({"pk": "DAILY_CC", "sk": f"{day}#{r['cost_center']}", "date": day,
                          "cost_center": r["cost_center"], "cost": cost})
        elif name == "workload":
            items.append({"pk": "DAILY_TAG", "sk": f"{day}#{r['workload']}", "date": day,
                          "tag_key": WORKLOAD_TAG, "tag_value": r["workload"], "cost": cost})
        elif name == "data_transfer":
            items.append({"pk": "DATA_TRANSFER", "sk": f"{day}#{r['account']}#{r['kind']}",
                          "date": day, "account": r["account"], "kind": r["kind"],
                          "cost": cost, "gb": dec(r.get("gb"))})
        elif name == "untagged":
            items.append({"pk": "UNTAGGED", "sk": f"{day}#{r['account']}#{r['service']}",
                          "date": day, "account": r["account"], "service": r["service"], "cost": cost})
        elif name == "tag_compliance":
            missing = [t for t in REQUIRED_TAGS if str(r.get(f"has_{t.lower()}")).lower() != "true"]
            if missing:
                items.append({"pk": "TAG_ISSUE", "sk": f"{r['account']}#{r['resource']}",
                              "arn": r["resource"], "account": r["account"],
                              "missing_tags": missing, "cost": cost})
    return items


def write_report(s3, rows_items, today):
    """Tag compliance report as CSV in the finops bucket (the F2 deliverable)."""
    if not REPORT_BUCKET:
        return None
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["account", "resource", "missing_tags", "cost_window_usd"])
    for i in rows_items:
        w.writerow([i["account"], i["arn"], ";".join(i["missing_tags"]), f"{float(i['cost']):.4f}"])
    key = f"reports/tag-compliance/date={today}/report.csv"
    s3.put_object(Bucket=REPORT_BUCKET, Key=key, Body=buf.getvalue().encode(),
                  ContentType="text/csv", ServerSideEncryption="AES256")
    return key


def handler(event, context):
    athena = boto3.client("athena")
    s3 = boto3.client("s3")
    table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])

    today = date.today().isoformat()
    start = (date.today() - timedelta(days=LOOKBACK_DAYS)).isoformat()

    counts = {}
    report_items = []
    for name, sql in build_queries(start).items():
        items = to_items(name, run_query(athena, sql))
        # Re-ingest replaces the window. DAILY is overwritten in place by key;
        # the other views are cleared first so a re-tagged resource drops out.
        if name in PARTITION:
            _clear_partition(table, PARTITION[name])
        with table.batch_writer(overwrite_by_pkeys=["pk", "sk"]) as batch:
            for it in items:
                batch.put_item(Item=it)
        counts[name] = len(items)
        if name == "tag_compliance":
            report_items = items

    report_key = write_report(s3, report_items, today)
    return {"statusCode": 200, "message": "LZ ingestion complete", "period": f"{start} -> {today}",
            "counts": counts, "report": report_key}
