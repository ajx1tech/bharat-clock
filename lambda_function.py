"""
Bharat Clock - one Lambda function that serves the website AND the API.

Routes (Lambda Function URL):
  GET    /                 -> the web app (index.html)
  GET    /api/health       -> {"ok": true}
  GET    /api/rules        -> rules stored in DynamoDB (seeded from rules.json on first use)
  POST   /api/calc         -> deterministic calculation (nothing is saved)
  POST   /api/cases        -> validate + save a "clock" for a workspace code
  GET    /api/cases?ws=X   -> list saved clocks with fresh status
  DELETE /api/cases?ws=X&id=Y
Scheduled (EventBridge) event {"action": "reminders"} -> reminder job.

All legal/date maths is plain code. No AI model is used for any decision.
"""
import base64
import json
import logging
import os
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Attr, Key

log = logging.getLogger()
log.setLevel(logging.INFO)

TABLE_NAME = os.environ.get("TABLE_NAME", "BharatClock")
SES_SENDER = os.environ.get("SES_SENDER", "")  # optional; must be verified in SES
HERE = os.path.dirname(os.path.abspath(__file__))
IST = timezone(timedelta(hours=5, minutes=30))

MAX_BODY = 8000
MAX_CASES_PER_WS = 30
WS_RE = re.compile(r"^[A-Za-z0-9_-]{4,24}$")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,200}\.[^@\s]{2,}$")

_table = None


class ApiError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


# --------------------------------------------------------------------------
# Data layer (DynamoDB single table: pk + sk)
#   RULE items : pk="RULE",        sk=<rule id>,  data=<rule json>
#   CASE items : pk="CASE#<ws>",   sk=<case id>
# --------------------------------------------------------------------------
def table():
    global _table
    if _table is None:
        _table = boto3.resource("dynamodb").Table(TABLE_NAME)
    return _table


def to_ddb(obj):
    """DynamoDB does not accept Python floats; convert via Decimal."""
    return json.loads(json.dumps(obj), parse_float=Decimal)


def from_ddb(obj):
    """DynamoDB returns numbers as Decimal; convert back to int/float for normal Python maths."""
    return json.loads(json.dumps(obj, default=default_json))


def load_seed():
    with open(os.path.join(HERE, "rules.json"), encoding="utf-8") as f:
        return json.load(f)


def seed_rules(seed):
    """Replace all RULE items with the contents of rules.json (rules are DATA, versioned)."""
    old = table().query(KeyConditionExpression=Key("pk").eq("RULE")).get("Items", [])
    new_ids = {r["id"] for r in seed["rules"]} | {"_meta"}
    with table().batch_writer() as batch:
        # delete only rules that no longer exist; everything else is overwritten by put_item
        # (a batch must never contain the same key twice)
        for it in old:
            if it["sk"] not in new_ids:
                batch.delete_item(Key={"pk": it["pk"], "sk": it["sk"]})
        for r in seed["rules"]:
            batch.put_item(Item=to_ddb({"pk": "RULE", "sk": r["id"], "data": r}))
        batch.put_item(Item=to_ddb({"pk": "RULE", "sk": "_meta", "data": {
            "appeal_windows": seed["appeal_windows"], "meta": seed["meta"]}}))


def db_get_rules():
    seed = load_seed()
    items = table().query(KeyConditionExpression=Key("pk").eq("RULE")).get("Items", [])
    stored_version = None
    for it in items:
        if it["sk"] == "_meta":
            stored_version = from_ddb(it["data"]).get("meta", {}).get("version")
    # first run, or rules.json was updated (new version) -> reseed automatically
    if not items or stored_version != seed["meta"].get("version"):
        seed_rules(seed)
        items = table().query(KeyConditionExpression=Key("pk").eq("RULE")).get("Items", [])
    rules, extra = [], {}
    for it in items:
        if it["sk"] == "_meta":
            extra = from_ddb(it["data"])
        else:
            rules.append(from_ddb(it["data"]))
    rules.sort(key=lambda r: (r["pack"], 0 if r.get("verification_status") == "OFFICIAL-LISTING" else 1, r["id"]))
    return rules, extra


def db_list_cases(ws):
    resp = table().query(KeyConditionExpression=Key("pk").eq("CASE#" + ws))
    return resp.get("Items", [])


def db_put_case(item):
    table().put_item(Item=to_ddb(item))


def db_delete_case(ws, cid):
    table().delete_item(Key={"pk": "CASE#" + ws, "sk": cid})


def db_scan_cases():
    items, kwargs = [], {"FilterExpression": Attr("pk").begins_with("CASE#")}
    while True:
        resp = table().scan(**kwargs)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


# --------------------------------------------------------------------------
# Validation helpers
# --------------------------------------------------------------------------
def today_ist():
    return datetime.now(IST).date()


def clean(s, n):
    return str(s if s is not None else "").strip()[:n]


def parse_date(s, field):
    s = clean(s, 10)
    try:
        if len(s) != 10:
            raise ValueError
        return date.fromisoformat(s)
    except ValueError:
        raise ApiError("Invalid date for '%s' (use YYYY-MM-DD)." % field)


def to_number(v, field, lo, hi, required=True):
    if v in (None, ""):
        if required:
            raise ApiError("'%s' is required." % field)
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise ApiError("'%s' must be a number." % field)
    if not (lo <= x <= hi):
        raise ApiError("'%s' must be between %s and %s." % (field, lo, hi))
    return x


def fmt(d):
    return d.isoformat()


# --------------------------------------------------------------------------
# Calculation: status shared by both packs
# --------------------------------------------------------------------------
def status_for(due, today):
    left = (due - today).days
    if left < 0:
        return "overdue"
    if left <= 7:
        return "soon"
    return "ok"


def est_interest(principal, annual_pct, days_overdue):
    """ESTIMATE ONLY: monthly compounding on whole 30-day months, simple on the remainder."""
    if days_overdue <= 0:
        return 0.0
    r = annual_pct / 100.0 / 12.0
    months, rem = divmod(days_overdue, 30)
    amt = principal * ((1 + r) ** months)
    amt += amt * r * (rem / 30.0)
    return round(amt - principal, 2)


# --------------------------------------------------------------------------
# Pack 1: MSME delayed payment
# --------------------------------------------------------------------------
def calc_msme(inp, rule, today):
    accepted = parse_date(inp.get("acceptance_date"), "acceptance_date")
    if accepted > today:
        raise ApiError("Acceptance date cannot be in the future.")
    amount = to_number(inp.get("amount"), "amount", 1, 1e10)
    agreed = to_number(inp.get("agreed_days"), "agreed_days", 0, 3650, required=False)
    bank = to_number(inp.get("bank_rate"), "bank_rate", 0.01, 30, required=False)
    udyam = bool(inp.get("udyam"))

    capped = False
    if not agreed:
        allowed = rule["days_no_agreement"]
    else:
        allowed = int(agreed)
        if allowed > rule["days_max_with_agreement"]:
            allowed, capped = rule["days_max_with_agreement"], True
    due = accepted + timedelta(days=allowed)
    overdue = max(0, (today - due).days)
    status = status_for(due, today)

    interest = None
    if bank is not None and overdue > 0:
        interest = est_interest(amount, rule["interest_multiplier"] * bank, overdue)

    buyer = clean(inp.get("buyer"), 80) or "[Buyer name]"
    inv = clean(inp.get("invoice"), 40) or "[Invoice no.]"
    me = clean(inp.get("your_name"), 80) or "[Your business name]"
    notice = (
        "To: %s\n"
        "From: %s\n"
        "Date: %s\n\n"
        "Subject: Reminder for overdue payment - Invoice %s\n\n"
        "Dear Sir/Madam,\n\n"
        "Our invoice %s for Rs %s relates to goods/services accepted on %s. "
        "The payment period applicable to our transaction ended on %s, and the amount "
        "has remained unpaid for %d day(s) beyond that date.\n\n"
        "Please arrange payment within 7 days of this letter. We are an enterprise that "
        "intends to rely on the payment-period and interest provisions of the "
        "Micro, Small and Medium Enterprises Development Act, 2006, and on any remedies "
        "available under it, if the amount is not cleared.\n\n"
        "Kindly confirm the payment date in writing.\n\n"
        "Yours faithfully,\n%s\n\n"
        "[Draft generated by Bharat Clock. Information only, not legal advice. "
        "Check the details with a professional before sending.]"
    ) % (buyer, me, fmt(today), inv, inv, "{:,.2f}".format(amount), fmt(accepted), fmt(due), overdue, me)

    steps = ["notice", "portal", "council"] if status == "overdue" else ["wait_msme"]
    steps.append("ca_43bh")
    return {
        "pack": "msme", "rule_id": rule["id"], "status": status,
        "as_of": fmt(today), "accepted_on": fmt(accepted), "days_allowed": allowed,
        "agreement_capped": capped, "due_date": fmt(due),
        "days_left": max(0, (due - today).days), "days_overdue": overdue,
        "amount": amount, "interest_estimate": interest,
        "interest_annual_pct": (rule["interest_multiplier"] * bank) if bank is not None else None,
        "udyam": udyam, "steps": steps, "draft": notice,
        "verification_status": rule["verification_status"],
    }


# --------------------------------------------------------------------------
# Pack 2: Maharashtra certificates (Right to Public Services Act)
# --------------------------------------------------------------------------
def calc_cert(inp, rule, today):
    applied = parse_date(inp.get("application_date"), "application_date")
    if applied > today:
        raise ApiError("Application date cannot be in the future.")
    days = rule.get("days")
    custom = to_number(inp.get("custom_days"), "custom_days", 1, 365, required=False)
    if days is None:
        if custom is None:
            raise ApiError("This service has no confirmed time limit yet. Enter the days from the official list.")
        days = int(custom)
    elif custom:
        days = int(custom)  # user override, e.g. after checking the official list
    due = applied + timedelta(days=days)
    overdue = max(0, (today - due).days)
    status = status_for(due, today)

    plan = None
    if inp.get("target_deadline"):
        target = parse_date(inp.get("target_deadline"), "target_deadline")
        buffer_days = int(to_number(inp.get("buffer_days"), "buffer_days", 0, 60, required=False) or 7)
        latest_apply = target - timedelta(days=days + buffer_days)
        plan = {
            "target_deadline": fmt(target), "buffer_days": buffer_days,
            "latest_apply": fmt(latest_apply),
            "days_to_apply": (latest_apply - today).days,
            # honest risk flag: even if the office meets the legal limit, the certificate
            # would arrive with less than the buffer before the target deadline
            "at_risk": (due + timedelta(days=buffer_days)) > target,
        }

    appno = clean(inp.get("application_no"), 40) or "[Application no.]"
    me = clean(inp.get("your_name"), 80) or "[Your name]"
    first = rule.get("first_appellate") or "[First Appellate Officer]"
    designated = rule.get("designated_officer") or "[Designated Officer]"
    name_en = rule["name"]["en"]
    appeal = (
        "To,\nThe %s (First Appellate Officer)\n\n"
        "Subject: First appeal under the Maharashtra Right to Public Services Act, 2015 - %s\n\n"
        "Respected Sir/Madam,\n\n"
        "I, %s, applied for the service '%s' on %s (Application no. %s). "
        "The notified time limit for this service is %d day(s), so the service was due by %s. "
        "As of %s the service has not been delivered, and %d day(s) have passed beyond the due date. "
        "I have not received a written reason for the delay from the Designated Officer (%s).\n\n"
        "I request that you direct the Designated Officer to deliver the service without further delay, "
        "or to state in writing the reasons for the delay.\n\n"
        "Enclosures: copy of application receipt, proof of date of application.\n\n"
        "Yours faithfully,\n%s\n\n"
        "[Draft generated by Bharat Clock. Information only, not legal advice. Check the current "
        "form/format and filing deadline on the Aaple Sarkar portal before filing.]"
    ) % (first, name_en, me, name_en, fmt(applied), appno, days, fmt(due), fmt(today), overdue, designated, me)

    steps = ["c_contact", "c_first", "c_second", "c_comm"] if status == "overdue" else ["c_wait"]
    return {
        "pack": "cert", "rule_id": rule["id"], "status": status, "as_of": fmt(today),
        "applied_on": fmt(applied), "days_allowed": days, "due_date": fmt(due),
        "days_left": max(0, (due - today).days), "days_overdue": overdue,
        "plan": plan,
        "officers": {"designated": rule.get("designated_officer"),
                     "first": rule.get("first_appellate"),
                     "second": rule.get("second_appellate")},
        "steps": steps, "draft": appeal,
        "verification_status": rule["verification_status"],
    }


def compute(pack, rule_id, inputs, today, rules):
    by_id = {r["id"]: r for r in rules}
    if pack == "msme":
        rule = by_id.get("msme-delayed-payment")
        if not rule:
            raise ApiError("Rule not found.", 404)
        return calc_msme(inputs, rule, today)
    if pack == "cert":
        rule = by_id.get(clean(rule_id, 60))
        if not rule or rule["pack"] != "cert":
            raise ApiError("Unknown certificate service.")
        return calc_cert(inputs, rule, today)
    raise ApiError("Unknown pack.")


# --------------------------------------------------------------------------
# HTTP plumbing
# --------------------------------------------------------------------------
def default_json(o):
    if isinstance(o, Decimal):
        return int(o) if o == o.to_integral_value() else float(o)
    raise TypeError(type(o))


SEC_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def respond(status, body, ctype="application/json"):
    headers = dict(SEC_HEADERS)
    headers["Content-Type"] = ctype + "; charset=utf-8"
    if ctype == "text/html":
        headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
            "img-src data:; connect-src 'self'; frame-ancestors 'none'")
    if not isinstance(body, str):
        body = json.dumps(body, default=default_json, ensure_ascii=False)
    return {"statusCode": status, "headers": headers, "body": body}


def read_json_body(event):
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8", "replace")
    if len(raw) > MAX_BODY:
        raise ApiError("Request too large.", 413)
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        raise ApiError("Body must be valid JSON.")
    if not isinstance(data, dict):
        raise ApiError("Body must be a JSON object.")
    return data


def get_ws(value):
    ws = clean(value, 24)
    if not WS_RE.match(ws):
        raise ApiError("Workspace code must be 4-24 letters, digits, - or _.")
    return ws


def public_case(item, rules, today):
    out = {"id": item["sk"], "pack": item["pack"], "rule_id": item.get("rule_id"),
           "label": item.get("label", ""), "created_at": item.get("created_at")}
    try:
        out["result"] = compute(item["pack"], item.get("rule_id"), from_ddb(item.get("inputs", {})), today, rules)
    except ApiError as e:
        out["error"] = e.message
    return out


def route(event):
    http = event.get("requestContext", {}).get("http", {})
    method = http.get("method", "GET").upper()
    path = event.get("rawPath", "/")
    qs = event.get("queryStringParameters") or {}

    if method == "GET" and path in ("/", "/index.html"):
        with open(os.path.join(HERE, "index.html"), encoding="utf-8") as f:
            return respond(200, f.read(), "text/html")
    if method == "GET" and path == "/api/health":
        return respond(200, {"ok": True, "date": fmt(today_ist())})
    if method == "GET" and path == "/api/rules":
        rules, extra = db_get_rules()
        return respond(200, {"rules": rules, "appeal_windows": extra.get("appeal_windows"), "meta": extra.get("meta")})

    if method == "POST" and path == "/api/calc":
        data = read_json_body(event)
        rules, _ = db_get_rules()
        today = today_ist()
        return respond(200, compute(clean(data.get("pack"), 10), data.get("rule_id"), data.get("inputs") or {}, today, rules))

    if path == "/api/cases":
        if method == "POST":
            data = read_json_body(event)
            ws = get_ws(data.get("ws"))
            rules, _ = db_get_rules()
            pack, rule_id = clean(data.get("pack"), 10), clean(data.get("rule_id"), 60)
            inputs = data.get("inputs") or {}
            compute(pack, rule_id, inputs, today_ist(), rules)  # validate before saving
            existing = db_list_cases(ws)
            if len(existing) >= MAX_CASES_PER_WS:
                raise ApiError("Limit of %d saved clocks per workspace reached." % MAX_CASES_PER_WS)
            email = clean(data.get("notify_email"), 120)
            if email and not EMAIL_RE.match(email):
                raise ApiError("Invalid email address.")
            keep = {k: inputs.get(k) for k in (
                "buyer", "invoice", "amount", "acceptance_date", "agreed_days", "udyam", "bank_rate",
                "application_date", "application_no", "custom_days", "target_deadline", "buffer_days", "your_name")
                if k in inputs}
            item = {"pk": "CASE#" + ws, "sk": uuid.uuid4().hex[:12], "pack": pack, "rule_id": rule_id,
                    "label": clean(data.get("label"), 80), "inputs": keep,
                    "created_at": datetime.now(IST).isoformat(timespec="seconds")}
            if email:
                item["notify_email"] = email
            db_put_case(item)
            return respond(201, {"id": item["sk"]})
        if method == "GET":
            ws = get_ws(qs.get("ws"))
            rules, _ = db_get_rules()
            today = today_ist()
            cases = [public_case(i, rules, today) for i in db_list_cases(ws)]
            cases.sort(key=lambda c: (c.get("result", {}).get("due_date") or "9999"))
            return respond(200, {"cases": cases})
        if method == "DELETE":
            ws = get_ws(qs.get("ws"))
            cid = clean(qs.get("id"), 24)
            if not re.match(r"^[a-f0-9]{6,24}$", cid):
                raise ApiError("Invalid id.")
            db_delete_case(ws, cid)
            return respond(200, {"deleted": cid})

    raise ApiError("Not found.", 404)


# --------------------------------------------------------------------------
# Reminders (EventBridge schedule -> this same function)
# --------------------------------------------------------------------------
def run_reminders():
    rules, _ = db_get_rules()
    today = today_ist()
    sent, flagged = 0, 0
    ses = boto3.client("ses") if SES_SENDER else None
    for item in db_scan_cases():
        res = public_case(item, rules, today).get("result")
        if not res or res["status"] == "ok":
            continue
        flagged += 1
        email = item.get("notify_email")
        if not email or item.get("last_reminded") == fmt(today):
            continue
        subject = "Bharat Clock: '%s' is %s" % (item.get("label") or item["pack"],
                                                 "OVERDUE" if res["status"] == "overdue" else "due soon")
        body = ("Due date: %s\nDays overdue: %s\nDays left: %s\n\nOpen your Bharat Clock to see next steps.\n"
                "(Information only, not legal advice.)") % (res["due_date"], res["days_overdue"], res["days_left"])
        log.info("REMINDER %s -> %s", subject, "[email on file]")
        if ses:
            try:
                ses.send_email(Source=SES_SENDER, Destination={"ToAddresses": [email]},
                               Message={"Subject": {"Data": subject}, "Body": {"Text": {"Data": body}}})
                sent += 1
                item["last_reminded"] = fmt(today)
                db_put_case(item)
            except Exception as e:  # SES sandbox / unverified address etc.
                log.warning("SES send failed: %s", e)
    log.info("Reminders done: flagged=%d sent=%d", flagged, sent)
    return {"flagged": flagged, "sent": sent}


def lambda_handler(event, context):
    try:
        if event.get("action") == "reminders" or event.get("source") == "aws.events":
            return run_reminders()
        return route(event)
    except ApiError as e:
        return respond(e.status, {"error": e.message})
    except Exception:
        log.exception("Unhandled error")
        return respond(500, {"error": "Internal error. Please try again."})
