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
SUPPORTED_LANGS = ("en", "hi", "mr")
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


def norm_lang(lang):
    code = clean(lang, 5).lower()
    return code if code in SUPPORTED_LANGS else "en"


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
def _msme_draft(lang, buyer, me, today_str, inv, amount_str, accepted_str, due_str, allowed, overdue, days_left, bank, annual_pct, interest):
    lang = norm_lang(lang)
    est_str = "{:,.2f}".format(interest) if interest is not None else None
    if lang == "hi":
        if overdue > 0:
            period_line = (
                f"MSMED अधिनियम, 2006 की धारा 15 के अंतर्गत लागू {allowed} दिन की भुगतान अवधि {due_str} को समाप्त हो चुकी है, "
                f"और उक्त तिथि के बाद से यह राशि {overdue} दिन से बकाया है।"
            )
        else:
            period_line = (
                f"MSMED अधिनियम, 2006 की धारा 15 के अंतर्गत लागू {allowed} दिन की भुगतान अवधि {due_str} को पूरी होती है "
                f"(दिनांक {today_str} तक {days_left} दिन शेष हैं)।"
            )
        if bank is not None:
            est_part = f", अब तक अनुमानित ब्याज रु. {est_str}" if est_str and overdue > 0 else ""
            s16_line = (
                f"MSMED अधिनियम, 2006 की धारा 16 के अंतर्गत, देय तिथि के बाद विलंबित भुगतान पर "
                f"आरबीआई बैंक दर के 3 गुना (3 x {bank:g}% = {annual_pct:g}% वार्षिक{est_part}) की दर से "
                f"मासिक चक्रवृद्धि ब्याज लागू हो सकता है।"
            )
        else:
            s16_line = (
                "MSMED अधिनियम, 2006 की धारा 16 के अंतर्गत, देय तिथि के बाद विलंबित भुगतान पर "
                "समय-समय पर अधिसूचित आरबीआई बैंक दर के 3 गुना की दर से मासिक चक्रवृद्धि ब्याज लागू हो सकता है।"
            )
        return (
            f"प्रति: {buyer}\n"
            f"प्रेषक: {me}\n"
            f"दिनांक: {today_str}\n\n"
            f"विषय: बकाया भुगतान हेतु स्मरण/मांग पत्र - बिल क्र. {inv}\n\n"
            f"महोदय/महोदया,\n\n"
            f"हमारा बिल क्र. {inv} (राशि रु. {amount_str}) दिनांक {accepted_str} को स्वीकार किए गए माल/सेवाओं से संबंधित है। "
            f"{period_line}\n\n"
            f"कृपया इस पत्र के 7 दिनों के भीतर भुगतान की व्यवस्था करें। {s16_line} "
            f"कृपया यह भी ध्यान दें कि उद्यम-पंजीकृत सूक्ष्म और लघु उद्यमों के लिए, धारा 15 की समय-सीमा से अधिक "
            f"बकाया रहने वाली राशि पर आयकर अधिनियम, 1961 की धारा 43B(h) के अंतर्गत (जहाँ लागू हो) खरीदार की कर कटौती पर प्रभाव पड़ सकता है।\n\n"
            f"यदि राशि का भुगतान नहीं होता है, तो हम MSMED अधिनियम, 2006 के अंतर्गत उपलब्ध वैधानिक उपायों का सहारा लेने के लिए बाध्य हो सकते हैं। "
            f"कृपया भुगतान की तिथि लिखित रूप में सूचित करें।\n\n"
            f"भवदीय,\n{me}\n\n"
            f"[भारत क्लॉक द्वारा निर्मित मसौदा। यह केवल जानकारी के लिए है, कानूनी सलाह नहीं। "
            f"भेजने से पहले सभी विवरण, उद्यम स्थिति और लागू नियमों की विशेषज्ञ से पुष्टि कर लें।]"
        )

    if lang == "mr":
        if overdue > 0:
            period_line = (
                f"MSMED कायदा, 2006 मधील कलम 15 अंतर्गत लागू {allowed} दिवसांची देयक मुदत {due_str} रोजी संपली असून, "
                f"त्या तारखेनंतर ही रक्कम {overdue} दिवसांपासून थकीत आहे."
            )
        else:
            period_line = (
                f"MSMED कायदा, 2006 मधील कलम 15 अंतर्गत लागू {allowed} दिवसांची देयक मुदत {due_str} रोजी पूर्ण होते "
                f"(दिनांक {today_str} पर्यंत {days_left} दिवस शिल्लक आहेत)."
            )
        if bank is not None:
            est_part = f", आतापर्यंत अंदाजे व्याज रु. {est_str}" if est_str and overdue > 0 else ""
            s16_line = (
                f"MSMED कायदा, 2006 मधील कलम 16 अंतर्गत, देय तारखेनंतरच्या विलंबित देयकावर "
                f"आरबीआय बँक दराच्या 3 पट (3 x {bank:g}% = {annual_pct:g}% वार्षिक{est_part}) दराने "
                f"मासिक चक्रवाढ व्याज लागू होऊ शकते."
            )
        else:
            s16_line = (
                "MSMED कायदा, 2006 मधील कलम 16 अंतर्गत, देय तारखेनंतरच्या विलंबित देयकावर "
                "वेळोवेळी अधिसूचित आरबीआय बँक दराच्या 3 पट दराने मासिक चक्रवाढ व्याज लागू होऊ शकते."
            )
        return (
            f"प्रति: {buyer}\n"
            f"प्रेषक: {me}\n"
            f"दिनांक: {today_str}\n\n"
            f"विषय: थकीत देयकासाठी स्मरण/मागणी पत्र - बिल क्र. {inv}\n\n"
            f"महोदय/महोदया,\n\n"
            f"आमचे बिल क्र. {inv} (रक्कम रु. {amount_str}) दिनांक {accepted_str} रोजी स्वीकारलेल्या माल/सेवांशी संबंधित आहे. "
            f"{period_line}\n\n"
            f"कृपया हे पत्र मिळाल्यापासून 7 दिवसांच्या आत देयक अदा करावे. {s16_line} "
            f"कृपया ही देखील नोंद घ्यावी की उद्यम-नोंदणीकृत सूक्ष्म व लघु उद्योगांसाठी कलम 15 च्या मुदतीनंतर "
            f"थकीत राहिलेल्या रकमेवर आयकर कायदा, 1961 मधील कलम 43B(h) अंतर्गत (जेथे लागू असेल तेथे) खरेदीदाराच्या करवजावटीवर परिणाम होऊ शकतो.\n\n"
            f"रक्कम न मिळाल्यास, आम्ही MSMED कायदा, 2006 अंतर्गत उपलब्ध कायदेशीर उपायांचा वापर करण्यास मोकळे आहोत. "
            f"कृपया देयकाची तारीख लेखी कळवावी.\n\n"
            f"आपला नम्र,\n{me}\n\n"
            f"[भारत क्लॉकद्वारे तयार केलेला मसुदा. ही फक्त माहिती आहे, कायदेशीर सल्ला नाही. "
            f"पाठवण्यापूर्वी सर्व तपशील, उद्यम नोंदणी स्थिती आणि लागू नियमांची तज्ज्ञांकडून खात्री करून घ्या.]"
        )

    if overdue > 0:
        period_line = (
            f"The {allowed}-day payment period under Section 15 of the Micro, Small and Medium Enterprises "
            f"Development (MSMED) Act, 2006 ended on {due_str}, and the amount has remained unpaid for "
            f"{overdue} day(s) beyond that date."
        )
    else:
        period_line = (
            f"Under Section 15 of the Micro, Small and Medium Enterprises Development (MSMED) Act, 2006, "
            f"the applicable {allowed}-day payment period falls due on {due_str} "
            f"({days_left} day(s) remaining as of {today_str})."
        )
    if bank is not None:
        est_part = f", estimated at Rs {est_str} so far" if est_str and overdue > 0 else ""
        s16_line = (
            f"Under Section 16 of the MSMED Act, 2006, delayed payments beyond the due date may attract "
            f"compound interest with monthly rests at 3x the RBI Bank Rate "
            f"(3 x {bank:g}% = {annual_pct:g}% p.a.{est_part})."
        )
    else:
        s16_line = (
            "Under Section 16 of the MSMED Act, 2006, delayed payments beyond the due date may attract "
            "compound interest with monthly rests at 3 times the applicable RBI Bank Rate."
        )
    return (
        f"To: {buyer}\n"
        f"From: {me}\n"
        f"Date: {today_str}\n\n"
        f"Subject: Reminder / Demand Notice for Overdue Payment - Invoice {inv}\n\n"
        f"Dear Sir/Madam,\n\n"
        f"Our invoice {inv} for Rs {amount_str} relates to goods/services accepted on {accepted_str}. "
        f"{period_line}\n\n"
        f"Please arrange payment within 7 days of this letter. {s16_line} "
        f"Please also note that for Udyam-registered micro and small enterprises, amounts remaining unpaid "
        f"beyond the Section 15 limit may have income-tax deduction implications for the buyer under "
        f"Section 43B(h) of the Income-tax Act, 1961 (where applicable).\n\n"
        f"If the amount is not cleared, we intend to rely on the payment-period, interest, and dispute-resolution "
        f"remedies available under the MSMED Act, 2006. Kindly confirm the payment date in writing.\n\n"
        f"Yours faithfully,\n{me}\n\n"
        f"[Draft generated by Bharat Clock. Information only, not legal advice. "
        f"Verify all figures, Udyam status, and portal applicability with a professional before sending.]"
    )


def calc_msme(inp, rule, today, lang="en"):
    lang = norm_lang(lang)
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
    days_left = max(0, (due - today).days)
    overdue = max(0, (today - due).days)
    status = status_for(due, today)

    annual_pct = (rule["interest_multiplier"] * bank) if bank is not None else None
    interest = None
    if bank is not None and overdue > 0:
        interest = est_interest(amount, annual_pct, overdue)

    placeholders = {
        "en": ("[Buyer name]", "[Invoice no.]", "[Your business name]"),
        "hi": ("[खरीदार का नाम]", "[बिल/इनवॉइस क्र.]", "[आपका व्यवसाय नाम]"),
        "mr": ("[खरेदीदाराचे नाव]", "[बिल/इनव्हॉइस क्र.]", "[तुमच्या व्यवसायाचे नाव]"),
    }[lang]
    buyer = clean(inp.get("buyer"), 80) or placeholders[0]
    inv = clean(inp.get("invoice"), 40) or placeholders[1]
    me = clean(inp.get("your_name"), 80) or placeholders[2]
    notice = _msme_draft(
        lang, buyer, me, fmt(today), inv, "{:,.2f}".format(amount),
        fmt(accepted), fmt(due), allowed, overdue, days_left, bank, annual_pct, interest
    )

    steps = ["notice", "portal", "council"] if status == "overdue" else ["wait_msme"]
    steps.append("ca_43bh")
    return {
        "pack": "msme", "rule_id": rule["id"], "lang": lang, "status": status,
        "as_of": fmt(today), "accepted_on": fmt(accepted), "days_allowed": allowed,
        "agreement_capped": capped, "due_date": fmt(due),
        "days_left": days_left, "days_overdue": overdue,
        "amount": amount, "interest_estimate": interest,
        "interest_annual_pct": annual_pct,
        "udyam": udyam, "steps": steps, "draft": notice,
        "timeline": {
            "start_date": fmt(accepted),
            "due_date": fmt(due),
            "as_of": fmt(today),
        },
        "evidence_checklist": [
            "udyam_certificate",
            "purchase_order_agreement",
            "tax_invoice",
            "delivery_acceptance_proof",
            "demand_notice_proof",
        ],
        "verification_status": rule["verification_status"],
    }


# --------------------------------------------------------------------------
# Pack 2: Maharashtra certificates (Right to Public Services Act)
# --------------------------------------------------------------------------
def _cert_draft(lang, first, designated, service_name, me, applied_str, appno, days, due_str, today_str, overdue):
    lang = norm_lang(lang)
    if lang == "hi":
        if overdue > 0:
            delay_line = (
                f"दिनांक {today_str} तक सेवा प्राप्त नहीं हुई है (देय तिथि से {overdue} दिन अधिक बीत चुके हैं), "
                f"और नामित अधिकारी ({designated}) से देरी का कोई लिखित कारण प्राप्त नहीं हुआ है।"
            )
        else:
            delay_line = (
                f"दिनांक {today_str} तक सेवा की अपेक्षित अंतिम तिथि {due_str} अभी शेष है "
                f"(यदि {due_str} के बाद भी नामित अधिकारी {designated} से सेवा न मिले तो यह प्रारूप उपयोग करें)।"
            )
        return (
            f"प्रति,\n{first} (प्रथम अपीलीय प्राधिकारी)\n\n"
            f"विषय: महाराष्ट्र लोक सेवा अधिकार अधिनियम, 2015 की धारा 9 के अंतर्गत प्रथम अपील - {service_name}\n\n"
            f"महोदय/महोदया,\n\n"
            f"मैंने, {me}, दिनांक {applied_str} को सेवा '{service_name}' के लिए आवेदन किया था (आवेदन क्र. {appno})। "
            f"महाराष्ट्र लोक सेवा अधिकार अधिनियम, 2015 के अंतर्गत इस सेवा के लिए अधिसूचित समय-सीमा {days} दिन है, "
            f"जिसके अनुसार यह सेवा {due_str} तक मिलनी अपेक्षित थी। {delay_line}\n\n"
            f"महाराष्ट्र लोक सेवा अधिकार अधिनियम, 2015 की धारा 9 के अंतर्गत अनुरोध है कि कृपया नामित अधिकारी को "
            f"बिना अतिरिक्त विलंब सेवा प्रदान करने अथवा अधिनियम के अनुसार देरी के लिखित कारण स्पष्ट करने का निर्देश दें।\n\n"
            f"संलग्नक: आवेदन रसीद/पावती की प्रति, आवेदन तिथि का प्रमाण।\n\n"
            f"भवदीय,\n{me}\n\n"
            f"[भारत क्लॉक द्वारा निर्मित मसौदा। यह केवल जानकारी के लिए है, कानूनी सलाह नहीं। "
            f"दाखिल करने से पहले आपले सरकार पोर्टल पर वर्तमान प्रारूप और समय-सीमा की जांच अवश्य करें।]"
        )

    if lang == "mr":
        if overdue > 0:
            delay_line = (
                f"दिनांक {today_str} पर्यंत सेवा मिळालेली नाही (देय तारखेनंतर {overdue} दिवस उलटून गेले आहेत), "
                f"तसेच नियुक्त अधिकारी ({designated}) यांच्याकडून विलंबाचे कोणतेही लेखी कारण प्राप्त झालेले नाही."
            )
        else:
            delay_line = (
                f"दिनांक {today_str} पर्यंत सेवेची अपेक्षित अंतिम तारीख {due_str} अजून शिल्लक आहे "
                f"({due_str} नंतरही नियुक्त अधिकारी {designated} यांच्याकडून सेवा न मिळाल्यास हा मसुदा वापरावा)."
            )
        return (
            f"प्रति,\nमा. {first} (प्रथम अपिलीय प्राधिकारी)\n\n"
            f"विषय: महाराष्ट्र लोकसेवा हक्क अधिनियम, 2015 च्या कलम 9 अंतर्गत प्रथम अपील - {service_name}\n\n"
            f"महोदय/महोदया,\n\n"
            f"मी, {me}, दिनांक {applied_str} रोजी '{service_name}' या सेवेसाठी अर्ज केला होता (अर्ज क्र. {appno}). "
            f"महाराष्ट्र लोकसेवा हक्क अधिनियम, 2015 अंतर्गत या सेवेसाठी अधिसूचित मुदत {days} दिवस असून "
            f"ही सेवा {due_str} पर्यंत मिळणे अपेक्षित होते. {delay_line}\n\n"
            f"महाराष्ट्र लोकसेवा हक्क अधिनियम, 2015 च्या कलम 9 अंतर्गत विनंती आहे की, कृपया नियुक्त अधिकाऱ्यास "
            f"अधिक विलंब न करता सेवा देण्याचे किंवा अधिनियमानुसार विलंबाची लेखी कारणे देण्याचे निर्देश द्यावेत.\n\n"
            f"सोबत: अर्जाच्या पावतीची प्रत, अर्ज केल्याच्या तारखेचा पुरावा.\n\n"
            f"आपला नम्र,\n{me}\n\n"
            f"[भारत क्लॉकद्वारे तयार केलेला मसुदा. ही फक्त माहिती आहे, कायदेशीर सल्ला नाही. "
            f"अर्ज दाखल करण्यापूर्वी आपले सरकार पोर्टलवर सध्याचा नमुना व मुदत तपासून घ्या.]"
        )

    if overdue > 0:
        delay_line = (
            f"As of {today_str}, the service has not been delivered, and {overdue} day(s) have passed "
            f"beyond the due date. I have not received a written reason for the delay from the Designated Officer ({designated})."
        )
    else:
        delay_line = (
            f"As of {today_str}, the due date ({due_str}) has not yet passed "
            f"(use this draft only if the service remains undelivered by the Designated Officer ({designated}) after {due_str})."
        )
    return (
        f"To,\nThe {first} (First Appellate Authority)\n\n"
        f"Subject: First appeal under Section 9 of the Maharashtra Right to Public Services Act, 2015 - {service_name}\n\n"
        f"Respected Sir/Madam,\n\n"
        f"I, {me}, applied for the service '{service_name}' on {applied_str} (Application no. {appno}). "
        f"Under the Maharashtra Right to Public Services Act, 2015, the notified time limit for this service "
        f"is {days} day(s), so the service was due by {due_str}. {delay_line}\n\n"
        f"Pursuant to Section 9 of the Maharashtra Right to Public Services Act, 2015, I respectfully request "
        f"that you direct the Designated Officer to deliver the service without further delay, or to state in "
        f"writing the reasons for the delay.\n\n"
        f"Enclosures: copy of application acknowledgement/receipt, proof of date of application.\n\n"
        f"Yours faithfully,\n{me}\n\n"
        f"[Draft generated by Bharat Clock. Information only, not legal advice. Check the current "
        f"form/format and filing deadline on the Aaple Sarkar portal before filing.]"
    )


def calc_cert(inp, rule, today, lang="en"):
    lang = norm_lang(lang)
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
    days_left = max(0, (due - today).days)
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

    placeholders = {
        "en": ("[Application no.]", "[Your name]", "[First Appellate Officer]", "[Designated Officer]"),
        "hi": ("[आवेदन क्र.]", "[आपका नाम]", "[प्रथम अपीलीय अधिकारी]", "[नामित अधिकारी]"),
        "mr": ("[अर्ज क्र.]", "[तुमचे नाव]", "[प्रथम अपिलीय अधिकारी]", "[नियुक्त अधिकारी]"),
    }[lang]
    appno = clean(inp.get("application_no"), 40) or placeholders[0]
    me = clean(inp.get("your_name"), 80) or placeholders[1]
    first = rule.get("first_appellate") or placeholders[2]
    designated = rule.get("designated_officer") or placeholders[3]
    service_name = rule["name"].get(lang) or rule["name"]["en"]
    appeal = _cert_draft(
        lang, first, designated, service_name, me,
        fmt(applied), appno, days, fmt(due), fmt(today), overdue
    )

    steps = ["c_contact", "c_first", "c_second", "c_comm"] if status == "overdue" else ["c_wait"]
    return {
        "pack": "cert", "rule_id": rule["id"], "lang": lang, "status": status, "as_of": fmt(today),
        "applied_on": fmt(applied), "days_allowed": days, "due_date": fmt(due),
        "days_left": days_left, "days_overdue": overdue,
        "plan": plan,
        "officers": {"designated": rule.get("designated_officer"),
                     "first": rule.get("first_appellate"),
                     "second": rule.get("second_appellate")},
        "steps": steps, "draft": appeal,
        "timeline": {
            "start_date": fmt(applied),
            "due_date": fmt(due),
            "as_of": fmt(today),
            "first_appeal_deadline": fmt(due + timedelta(days=30)) if status == "overdue" else None,
        },
        "evidence_checklist": [
            "application_receipt",
            "submission_date_verified",
            "statutory_limit_passed",
            "designated_officer_reminder",
            "identity_supporting_proof",
        ],
        "verification_status": rule["verification_status"],
    }


def compute(pack, rule_id, inputs, today, rules, lang="en"):
    lang = norm_lang(lang)
    by_id = {r["id"]: r for r in rules}
    if pack == "msme":
        rule = by_id.get("msme-delayed-payment")
        if not rule:
            raise ApiError("Rule not found.", 404)
        return calc_msme(inputs, rule, today, lang=lang)
    if pack == "cert":
        rule = by_id.get(clean(rule_id, 60))
        if not rule or rule["pack"] != "cert":
            raise ApiError("Unknown certificate service.")
        return calc_cert(inputs, rule, today, lang=lang)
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
        seed = load_seed()
        return respond(200, {"ok": True, "date": fmt(today_ist()), "version": seed["meta"]["version"]})
    if method == "GET" and path == "/api/rules":
        rules, extra = db_get_rules()
        return respond(200, {"rules": rules, "appeal_windows": extra.get("appeal_windows"), "meta": extra.get("meta")})

    if method == "POST" and path == "/api/calc":
        data = read_json_body(event)
        inputs = data.get("inputs")
        if inputs is None:
            inputs = {}
        elif not isinstance(inputs, dict):
            raise ApiError("'inputs' must be a JSON object.")
        rules, _ = db_get_rules()
        today = today_ist()
        lang = data.get("lang") or inputs.get("lang")
        return respond(200, compute(clean(data.get("pack"), 10), data.get("rule_id"), inputs, today, rules, lang=lang))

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
