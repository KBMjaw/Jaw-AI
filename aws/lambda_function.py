"""
aws/lambda_function.py — Jaw Crusher AI cloud sync (AWS Lambda, Python 3.12)

Same pattern as the Offline Stock Sync guide:
    Site device -> HTTPS POST /sync -> API Gateway (HTTP API) -> Lambda -> DynamoDB
    Phone/admin -> HTTPS GET /records, /live, /sites -> API Gateway -> Lambda -> DynamoDB

The cloud is only a MIRROR. There are no control endpoints here: the VFD can
only be changed on site.

Environment variables (Lambda > Configuration > Environment variables):
    TABLE_NAME       DynamoDB table, e.g. CrusherData
    WRITE_TOKEN      used by the site device for POST /sync
    READ_TOKEN       used by the phone / admin dashboard for GET routes
    ALLOWED_SITES    optional, comma separated, e.g. "KBM-1,KBM-2"
    CORS is configured on API Gateway, not here.

DynamoDB table: partition key  pk (String), sort key  sk (String), on-demand.
    History row : pk = "<site>#<kind>"   sk = "<timestamp>#<src_id 10 digits>"
    Live status : pk = "<site>#live"     sk = "latest"
    Summaries   : pk = "<site>#doc"      sk = "analytics_today" | "config" | "camera"
    Site list   : pk = "SITES"           sk = "<site>"
The (pk, sk) of a history row never changes, so re-sending the same row after a
timeout overwrites the same item: no duplicates.
"""

import base64
import hmac
import json
import os
import time
from datetime import datetime, timezone
from decimal import Decimal

KINDS = {"jaw_states", "alerts", "oee_history", "vfd_logs", "shift_reports", "audit_log"}
# Small summaries the app shows as-is (today's runtime/OEE, settings, camera).
DOCS = {"analytics_today", "config", "camera"}
MAX_RECORDS = 100              # per POST /sync, same as the stock guide
MAX_ITEM_BYTES = 350_000       # DynamoDB hard limit is 400 KB
OFFLINE_AFTER_S = int(os.environ.get("OFFLINE_AFTER_S", "300"))

_table = None


def get_table():
    global _table
    if _table is None:
        import boto3   # available in the Lambda runtime; imported lazily for tests
        _table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    return _table


def _json_default(x):
    if isinstance(x, Decimal):
        return int(x) if x == x.to_integral_value() else float(x)
    raise TypeError(type(x).__name__)


def response(status, body):
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json", "cache-control": "no-store"},
        "body": json.dumps(body, default=_json_default),
    }


def _authorized(event, env_name):
    token = os.environ.get(env_name, "")
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    given = str(headers.get("authorization", ""))
    return bool(token) and hmac.compare_digest(given.encode(), ("Bearer " + token).encode())


def _allowed_site(site):
    allowed = [s.strip() for s in os.environ.get("ALLOWED_SITES", "").split(",") if s.strip()]
    return not allowed or site in allowed


def _valid_name(value, max_len=64):
    return (isinstance(value, str) and value.strip() == value and 0 < len(value) <= max_len
            and "#" not in value)


def _to_dynamo(obj):
    """JSON-safe dict -> DynamoDB-safe (floats become Decimal)."""
    return json.loads(json.dumps(obj), parse_float=Decimal)


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── POST /sync ────────────────────────────────────────────────────────────
def handle_sync(event):
    try:
        raw = event.get("body") or ""
        if event.get("isBase64Encoded"):
            raw = base64.b64decode(raw)
        data = json.loads(raw)
    except (ValueError, TypeError):
        return response(400, {"error": "Invalid JSON"})
    if not isinstance(data, dict):
        return response(400, {"error": "Invalid body"})

    site = data.get("site")
    if not _valid_name(site):
        return response(400, {"error": "Invalid site"})
    if not _allowed_site(site):
        return response(403, {"error": "Site not allowed"})

    records = data.get("records", [])
    live = data.get("live")
    if not isinstance(records, list) or len(records) > MAX_RECORDS:
        return response(400, {"error": f"records must be a list of at most {MAX_RECORDS}"})
    if live is not None and not isinstance(live, dict):
        return response(400, {"error": "live must be an object"})
    docs = data.get("docs") or {}
    if not isinstance(docs, dict) or set(docs) - DOCS or \
            any(not isinstance(v, dict) for v in docs.values()):
        return response(400, {"error": f"docs must be an object with keys from {sorted(DOCS)}"})
    for name, doc in docs.items():
        if len(json.dumps(doc)) > MAX_ITEM_BYTES:
            return response(400, {"error": f"Doc too large: {name}"})

    items = []
    for r in records:
        if not (isinstance(r, dict) and r.get("kind") in KINDS
                and isinstance(r.get("src_id"), int) and r["src_id"] >= 0
                and isinstance(r.get("timestamp"), str) and 0 < len(r["timestamp"]) <= 40
                and isinstance(r.get("data"), dict)):
            return response(400, {"error": "Invalid records"})
        rid = f"{site}-{r['kind']}-{r['src_id']}"
        if r.get("id", rid) != rid:
            return response(400, {"error": f"Record id must be {rid}"})
        item = {
            "pk": f"{site}#{r['kind']}",
            "sk": f"{r['timestamp']}#{r['src_id']:010d}",
            "id": rid, "site": site, "kind": r["kind"], "src_id": r["src_id"],
            "timestamp": r["timestamp"], "data": _to_dynamo(r["data"]),
            "received_at": _now_iso(),
        }
        if len(json.dumps(item, default=_json_default)) > MAX_ITEM_BYTES:
            return response(400, {"error": f"Record too large: {rid}"})
        items.append(item)

    now = _now_iso()
    table = get_table()
    with table.batch_writer(overwrite_by_pkeys=["pk", "sk"]) as batch:
        for item in items:
            batch.put_item(Item=item)
    if live is not None:
        table.put_item(Item={"pk": f"{site}#live", "sk": "latest", "site": site,
                             "data": _to_dynamo(live), "received_at": now})
    for name, doc in docs.items():
        table.put_item(Item={"pk": f"{site}#doc", "sk": name, "site": site,
                             "data": _to_dynamo(doc), "received_at": now})
    table.put_item(Item={"pk": "SITES", "sk": site, "site": site, "last_seen": now})

    return response(200, {"synced": len(items), "ids": [i["id"] for i in items],
                          "live": live is not None, "docs": sorted(docs), "server_time": now})


# ── GET routes ────────────────────────────────────────────────────────────
def _site_view(item):
    last = item.get("last_seen") or item.get("received_at")
    age = None
    if last:
        age = time.time() - datetime.fromisoformat(last).timestamp()
    return {"site": item["site"], "last_seen": last,
            "seconds_since_seen": round(age) if age is not None else None,
            "online": age is not None and age < OFFLINE_AFTER_S}


def handle_sites(_params):
    page = get_table().query(KeyConditionExpression="pk = :pk",
                             ExpressionAttributeValues={":pk": "SITES"})
    return response(200, {"sites": [_site_view(i) for i in page.get("Items", [])]})


def handle_live(params):
    site = params.get("site")
    if not _valid_name(site):
        return response(400, {"error": "site is required"})
    table = get_table()
    item = table.get_item(Key={"pk": f"{site}#live", "sk": "latest"}).get("Item")
    if not item:
        return response(404, {"error": "No data from this site yet"})
    site_row = table.get_item(Key={"pk": "SITES", "sk": site}).get("Item") or item
    docs = table.query(KeyConditionExpression="pk = :pk",
                       ExpressionAttributeValues={":pk": f"{site}#doc"}).get("Items", [])
    return response(200, {
        **_site_view(site_row), "live": item["data"], "live_received_at": item["received_at"],
        "docs": {d["sk"]: {**d["data"], "_received_at": d["received_at"]} for d in docs},
    })


def handle_records(params):
    site, kind = params.get("site"), params.get("kind")
    if not _valid_name(site) or kind not in KINDS:
        return response(400, {"error": "site and kind are required",
                              "kinds": sorted(KINDS)})
    try:
        limit = max(1, min(int(params.get("limit", 500)), 2000))
    except ValueError:
        return response(400, {"error": "Invalid limit"})

    cond, values = "pk = :pk", {":pk": f"{site}#{kind}"}
    if params.get("since"):
        cond, values[":since"] = cond + " AND sk >= :since", params["since"]
    query = {"KeyConditionExpression": cond, "ExpressionAttributeValues": values, "Limit": limit,
             "ScanIndexForward": params.get("order", "asc") != "desc"}
    if params.get("next"):
        try:
            query["ExclusiveStartKey"] = json.loads(base64.urlsafe_b64decode(params["next"]))
        except (ValueError, TypeError):
            return response(400, {"error": "Invalid next"})
    page = get_table().query(**query)
    records = [{"id": i["id"], "src_id": i["src_id"], "timestamp": i["timestamp"], **i["data"]}
               for i in page.get("Items", [])]
    nxt = page.get("LastEvaluatedKey")
    return response(200, {
        "records": records,
        "next": base64.urlsafe_b64encode(json.dumps(nxt).encode()).decode() if nxt else None,
    })


GET_ROUTES = {"GET /records": handle_records, "GET /live": handle_live, "GET /sites": handle_sites}


def lambda_handler(event, context):
    route = event.get("routeKey")
    if route != "POST /sync" and route not in GET_ROUTES:
        return response(404, {"error": "Not found"})
    if not _authorized(event, "WRITE_TOKEN" if route == "POST /sync" else "READ_TOKEN"):
        return response(401, {"error": "Unauthorized"})
    try:
        if route == "POST /sync":
            return handle_sync(event)
        return GET_ROUTES[route](event.get("queryStringParameters") or {})
    except Exception as error:   # never leak internals to the caller
        print(type(error).__name__, str(error))
        return response(500, {"error": "Storage operation failed"})
