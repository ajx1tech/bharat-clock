"""Run:  pip install moto boto3 pytest  &&  python -m pytest -q tests/test_local.py"""
import json
import os
import sys
from datetime import date, timedelta

import boto3
import pytest
from moto import mock_aws

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-south-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
import lambda_function as lf  # noqa: E402


@pytest.fixture()
def aws():
    with mock_aws():
        ddb = boto3.client("dynamodb", region_name="ap-south-1")
        ddb.create_table(
            TableName="BharatClock",
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "sk", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        lf._table = None
        yield


def ev(method, path, body=None, qs=None):
    return {"requestContext": {"http": {"method": method}}, "rawPath": path,
            "queryStringParameters": qs, "body": json.dumps(body) if body is not None else None}


def call(method, path, body=None, qs=None):
    r = lf.lambda_handler(ev(method, path, body, qs), None)
    ctype = r["headers"]["Content-Type"]
    return r["statusCode"], (json.loads(r["body"]) if "json" in ctype else r["body"])


RULES = lf.load_seed()["rules"]
MSME = [r for r in RULES if r["id"] == "msme-delayed-payment"][0]
INC = [r for r in RULES if r["id"] == "mh-income-certificate"][0]
NCL = [r for r in RULES if r["id"] == "mh-ncl-certificate"][0]
T = date(2026, 11, 17)


# ---------- pure calculation tests (no AWS) ----------
def test_msme_no_agreement_is_15_days():
    r = lf.calc_msme({"acceptance_date": "2026-09-01", "amount": 100000}, MSME, T)
    assert r["days_allowed"] == 15 and r["due_date"] == "2026-09-16"
    assert r["days_overdue"] == (T - date(2026, 9, 16)).days == 62 and r["status"] == "overdue"
    assert r["interest_estimate"] is None  # no bank rate entered -> no invented number


def test_msme_agreement_capped_at_45():
    r = lf.calc_msme({"acceptance_date": "2026-10-01", "amount": 5000, "agreed_days": 90}, MSME, T)
    assert r["days_allowed"] == 45 and r["agreement_capped"] is True and r["due_date"] == "2026-11-15"


def test_msme_not_due_and_soon():
    ok = lf.calc_msme({"acceptance_date": "2026-11-10", "amount": 1000, "agreed_days": 45}, MSME, T)
    assert ok["status"] == "ok" and ok["days_overdue"] == 0
    soon = lf.calc_msme({"acceptance_date": "2026-10-10", "amount": 1000, "agreed_days": 30}, MSME, T)
    assert soon["due_date"] == "2026-11-09" and soon["status"] == "overdue"
    soon2 = lf.calc_msme({"acceptance_date": "2026-10-25", "amount": 1000, "agreed_days": 30}, MSME, T)
    assert soon2["due_date"] == "2026-11-24" and soon2["status"] == "soon"


def test_interest_estimate_known_value():
    # Rs 1,00,000, bank rate 6.5% -> 3x = 19.5% p.a.; 60 days = 2 whole months compounding
    v = lf.est_interest(100000, 19.5, 60)
    assert abs(v - 3276.41) < 0.5
    assert lf.est_interest(100000, 19.5, 0) == 0.0
    # 75 days = 2 months compounding + 15 days simple on the grown amount
    assert lf.est_interest(100000, 19.5, 75) > v


def test_msme_with_bank_rate():
    r = lf.calc_msme({"acceptance_date": "2026-09-01", "amount": 100000, "bank_rate": 6.5}, MSME, T)
    assert r["interest_estimate"] > 0 and r["interest_annual_pct"] == 19.5


def test_validation_errors():
    for bad in ({"acceptance_date": "17-11-2026", "amount": 10},
                {"acceptance_date": "2026-12-31", "amount": 10},
                {"acceptance_date": "2026-09-01", "amount": -5},
                {"acceptance_date": "2026-09-01", "amount": "abc"}):
        with pytest.raises(lf.ApiError):
            lf.calc_msme(bad, MSME, T)


def test_cert_income_and_backplan():
    r = lf.calc_cert({"application_date": "2026-11-05", "target_deadline": "2026-12-15"}, INC, T)
    assert r["due_date"] == "2026-11-20" and r["status"] == "soon"
    assert r["plan"]["latest_apply"] == "2026-11-23" and r["plan"]["at_risk"] is False  # 20 Nov + 7 < 15 Dec
    risky = lf.calc_cert({"application_date": "2026-11-05", "target_deadline": "2026-11-24"}, INC, T)
    assert risky["plan"]["at_risk"] is True  # 20 Nov + 7 days buffer > 24 Nov


def test_cert_overdue_has_appeal_ladder():
    r = lf.calc_cert({"application_date": "2026-10-01", "your_name": "Test Student"}, INC, T)
    assert r["status"] == "overdue" and r["days_overdue"] == 32  # due 16 Oct, today 17 Nov
    assert r["steps"][:2] == ["c_contact", "c_first"] and "Tahsildar" in r["draft"]
    assert r["officers"]["second"] == "Sub Divisional Officer"


def test_cert_unknown_days_requires_input():
    unknown_rule = dict(NCL, days=None, verification_status="VERIFY-NEEDED")
    with pytest.raises(lf.ApiError):
        lf.calc_cert({"application_date": "2026-10-01"}, unknown_rule, T)
    r = lf.calc_cert({"application_date": "2026-10-01", "custom_days": 21}, unknown_rule, T)
    assert r["days_allowed"] == 21 and r["verification_status"] == "VERIFY-NEEDED"


def test_ncl_default_21_and_custom_days_override():
    r_def = lf.calc_cert({"application_date": "2026-10-01"}, NCL, T)
    assert r_def["days_allowed"] == 21
    assert r_def["due_date"] == "2026-10-22"
    assert r_def["verification_status"] == "SECONDARY"
    assert r_def["officers"]["designated"] == "Sub-Divisional Officer (SDO)"
    assert r_def["officers"]["first"] == "Additional Collector"
    assert r_def["officers"]["second"] == "Collector"

    r_ovr = lf.calc_cert({"application_date": "2026-10-01", "custom_days": 30}, NCL, T)
    assert r_ovr["days_allowed"] == 30
    assert r_ovr["due_date"] == "2026-10-31"


# ---------- route tests with mocked DynamoDB ----------
def test_health_and_html(aws):
    code, health = call("GET", "/api/health")
    assert code == 200 and health["ok"] is True and health["version"] == "2026-12-14"
    code, html = call("GET", "/")
    assert code == 200 and "Bharat Clock" in html


def test_rules_seeded_once(aws):
    code, body = call("GET", "/api/rules")
    assert code == 200 and len(body["rules"]) == 5
    assert body["meta"]["version"] == "2026-12-14"
    assert body["appeal_windows"]["verification_status"] == "OFFICIAL-LISTING"
    assert "second_appeal" in body["appeal_windows"]
    code, body2 = call("GET", "/api/rules")
    assert len(body2["rules"]) == 5  # no duplicates


def test_calc_route(aws):
    code, body = call("POST", "/api/calc", {"pack": "msme", "inputs": {"acceptance_date": "2020-01-01", "amount": 1000}})
    assert code == 200 and body["status"] == "overdue"
    code, body = call("POST", "/api/calc", {"pack": "cert", "rule_id": "nope", "inputs": {}})
    assert code == 400


def test_cases_lifecycle(aws):
    ws = "demo_ws1"
    acc = (lf.today_ist() - timedelta(days=70)).isoformat()
    code, body = call("POST", "/api/cases", {"ws": ws, "pack": "msme", "label": "Demo buyer",
                      "inputs": {"acceptance_date": acc, "amount": 50000, "agreed_days": 30, "bank_rate": 6.5, "buyer": "<b>x</b>"}})
    assert code == 201
    cid = body["id"]
    code, body = call("GET", "/api/cases", qs={"ws": ws})
    assert code == 200 and len(body["cases"]) == 1
    c = body["cases"][0]
    assert c["result"]["status"] == "overdue" and c["result"]["days_overdue"] == 40
    assert c["result"]["interest_estimate"] > 0
    assert call("GET", "/api/cases", qs={"ws": "other_ws"})[1]["cases"] == []  # isolation
    assert call("DELETE", "/api/cases", qs={"ws": ws, "id": cid})[0] == 200
    assert call("GET", "/api/cases", qs={"ws": ws})[1]["cases"] == []


def test_bad_inputs_rejected(aws):
    assert call("GET", "/api/cases", qs={"ws": "x"})[0] == 400          # bad workspace
    assert call("GET", "/api/cases")[0] == 400
    assert call("POST", "/api/cases", {"ws": "good_ws", "pack": "msme", "inputs": {"amount": 1}})[0] == 400
    assert call("DELETE", "/api/cases", qs={"ws": "good_ws", "id": "../../x"})[0] == 400
    assert call("GET", "/nothing")[0] == 404
    big = {"x": "a" * 9000}
    assert call("POST", "/api/calc", big)[0] == 413
    r = lf.lambda_handler({"requestContext": {"http": {"method": "POST"}}, "rawPath": "/api/calc", "body": "{bad"}, None)
    assert r["statusCode"] == 400


def test_case_limit(aws):
    acc = (lf.today_ist() - timedelta(days=5)).isoformat()
    for _ in range(lf.MAX_CASES_PER_WS):
        assert call("POST", "/api/cases", {"ws": "limit_ws", "pack": "msme", "inputs": {"acceptance_date": acc, "amount": 10}})[0] == 201
    assert call("POST", "/api/cases", {"ws": "limit_ws", "pack": "msme", "inputs": {"acceptance_date": acc, "amount": 10}})[0] == 400


def test_reminders_without_ses(aws):
    acc = (lf.today_ist() - timedelta(days=100)).isoformat()
    call("POST", "/api/cases", {"ws": "rem_ws1", "pack": "msme", "notify_email": "a@example.com",
                                "inputs": {"acceptance_date": acc, "amount": 10}})
    out = lf.lambda_handler({"action": "reminders"}, None)
    assert out["flagged"] == 1 and out["sent"] == 0  # SES not configured -> logged only
    out = lf.lambda_handler({"source": "aws.events", "detail-type": "Scheduled Event"}, None)
    assert out["flagged"] == 1


def test_rules_reseed_when_version_changes(aws, monkeypatch):
    call("GET", "/api/rules")
    seed = lf.load_seed()
    seed["meta"]["version"] = "9999-test"
    seed["rules"] = [r for r in seed["rules"] if r["id"] != "mh-caste-certificate"]  # a rule removed + one edited
    for r in seed["rules"]:
        if r["id"] == "mh-income-certificate":
            r["days"] = 21
    monkeypatch.setattr(lf, "load_seed", lambda: seed)
    code, body = call("GET", "/api/rules")
    ids = [r["id"] for r in body["rules"]]
    assert "mh-caste-certificate" not in ids and len(ids) == 4
    assert [r for r in body["rules"] if r["id"] == "mh-income-certificate"][0]["days"] == 21
    assert body["meta"]["version"] == "9999-test"


def test_auto_reseed_to_2026_12_14(aws):
    stale_seed = {
        "meta": {"version": "2026-11-17", "note": "old"},
        "rules": [{"id": "msme-delayed-payment", "pack": "msme", "name": {"en": "Old"}, "verification_status": "SECONDARY"}],
        "appeal_windows": {"first_appeal": "old", "commission_appeal": "old", "verification_status": "VERIFY-NEEDED"},
    }
    lf.seed_rules(stale_seed)
    code, body = call("GET", "/api/rules")
    assert code == 200
    assert body["meta"]["version"] == "2026-12-14"
    by_id = {r["id"]: r for r in body["rules"]}
    assert by_id["msme-delayed-payment"]["verification_status"] == "OFFICIAL-LISTING"
    assert by_id["mh-ncl-certificate"]["days"] == 21
    assert by_id["mh-caste-certificate"]["days"] == 45
    assert body["appeal_windows"]["verification_status"] == "OFFICIAL-LISTING"


def test_msme_multilingual_drafts_and_timeline(aws):
    inputs = {
        "acceptance_date": "2026-09-01",
        "amount": 100000,
        "bank_rate": 6.25,
        "udyam": True,
        "buyer": "Acme Buyer",
        "invoice": "INV-42",
        "your_name": "Mini Supplier",
    }
    en = lf.calc_msme(inputs, MSME, T, lang="en")
    assert "Section 15" in en["draft"] and "Section 16" in en["draft"]
    assert "18.75%" in en["draft"] and "Section 43B(h)" in en["draft"]
    assert en["timeline"] == {"start_date": "2026-09-01", "due_date": "2026-09-16", "as_of": "2026-11-17"}
    assert "udyam_certificate" in en["evidence_checklist"]

    code_hi, hi = call("POST", "/api/calc", {"pack": "msme", "lang": "hi", "inputs": inputs})
    assert code_hi == 200 and hi["lang"] == "hi"
    assert "धारा 15" in hi["draft"] and "धारा 16" in hi["draft"]
    assert "18.75%" in hi["draft"] and "धारा 43B(h)" in hi["draft"]
    assert hi["timeline"]["start_date"] == "2026-09-01" and hi["timeline"]["due_date"] == "2026-09-16"

    code_mr, mr = call("POST", "/api/calc", {"pack": "msme", "lang": "mr", "inputs": inputs})
    assert code_mr == 200 and mr["lang"] == "mr"
    assert "कलम 15" in mr["draft"] and "कलम 16" in mr["draft"]
    assert "18.75%" in mr["draft"] and "कलम 43B(h)" in mr["draft"]
    assert len(mr["evidence_checklist"]) >= 4


def test_cert_multilingual_drafts_and_timeline(aws):
    overdue_inputs = {"application_date": "2026-10-01", "application_no": "APP-99", "your_name": "Asha"}
    en = lf.calc_cert(overdue_inputs, INC, T, lang="en")
    assert "Section 9" in en["draft"] and "Tahsildar" in en["draft"]
    assert en["timeline"] == {
        "start_date": "2026-10-01",
        "due_date": "2026-10-16",
        "as_of": "2026-11-17",
        "first_appeal_deadline": "2026-11-15",
    }
    assert "application_receipt" in en["evidence_checklist"]

    code_hi, hi = call("POST", "/api/calc", {"pack": "cert", "rule_id": "mh-income-certificate", "lang": "hi", "inputs": overdue_inputs})
    assert code_hi == 200 and hi["lang"] == "hi"
    assert "धारा 9" in hi["draft"] and "आय प्रमाणपत्र" in hi["draft"] and "Tahsildar" in hi["draft"]

    code_mr, mr = call("POST", "/api/calc", {"pack": "cert", "rule_id": "mh-income-certificate", "lang": "mr", "inputs": overdue_inputs})
    assert code_mr == 200 and mr["lang"] == "mr"
    assert "कलम 9" in mr["draft"] and "उत्पन्न प्रमाणपत्र" in mr["draft"] and "Tahsildar" in mr["draft"]

    on_time = lf.calc_cert({"application_date": "2026-11-10"}, INC, T, lang="en")
    assert on_time["status"] == "ok"
    assert on_time["timeline"]["first_appeal_deadline"] is None
