# Bharat Clock

**Know when you are owed something, and what to do next.**
A rules-driven deadline-and-escalation engine for Indian citizens and small businesses, built for the *Campus to Cloud Hackathon sponsored by AWS* (Techfest, IIT Bombay).

> Information only, not legal advice. The live demo uses made-up data. Never enter Aadhaar or bank details.

## The problem
- **Small suppliers wait too long to be paid.** Indian law already limits how long a buyer can take to pay a micro or small enterprise (15 days with no agreement, up to 45 days with a written agreement, under the MSMED Act). Reports put the money stuck in delayed payments at lakhs of crores of rupees, but a small shopkeeper or manufacturer rarely knows the exact due date, the interest they can claim, or the next step.
- **Citizens wait on government certificates.** Maharashtra's Right to Public Services Act sets time limits and a three-level appeal route (for example 15 days for an income certificate). Students need these certificates for scholarships and admissions, but most people never see the clock or the ladder.

## What it does
| Pack | You enter | You get |
|---|---|---|
| **Business payments** | invoice, acceptance date, agreed credit days | legal due date, days overdue, interest **estimate** (you supply the RBI Bank Rate), Section 43B(h) note, escalation steps, a ready demand-notice draft |
| **Govt certificates (Maharashtra)** | service + application date (+ optional scholarship/admission deadline) | due date, countdown, designated/appellate officers, **back-planner** ("apply by this date"), first-appeal draft |

Extras: English / Hindi / Marathi UI, saved "clocks" per workspace code, optional email reminders, and a **Rules & sources** tab that shows every rule with its source and a verification badge.

## Why it is different
1. **Rules are data, not code.** Every rule lives in DynamoDB with its source URL and a status (`OFFICIAL-LISTING`, `SECONDARY`, `VERIFY-NEEDED`). Adding a new service or state means adding a record. Bumping `meta.version` in `rules.json` re-seeds the table automatically.
2. **No AI decides a date or a legal number.** All calculations are deterministic and unit-tested.
3. **Honest by design.** Unverified rules are labelled as such in the UI.

## Architecture
![architecture](docs/architecture.png)

One AWS Lambda function serves the web app and the JSON API through a **Lambda Function URL**. **DynamoDB** (single table) stores rules and saved clocks. **EventBridge** triggers a daily reminder job; **SES** sends optional emails. **CloudWatch** holds logs. Everything runs on the AWS Free plan in one region.
Deliberately **not** used: Textract, Transcribe, Translate (Paid-plan only).

## Files
| File | Purpose |
|---|---|
| `lambda_function.py` | Web app host + API + clock engine + reminders |
| `index.html` | Single-page app (EN/HI/MR) |
| `rules.json` | Seed rules with sources and verification status |
| `tests/test_local.py` | 17 automated tests using moto (mock AWS) |

## Run the tests
```bash
pip install boto3 moto pytest
python -m pytest -q tests/test_local.py
```

## Deploy (AWS console, about 30 minutes)
1. DynamoDB: create table `BharatClock`, partition key `pk` (String), sort key `sk` (String), on-demand.
2. Lambda: create function (Python 3.12), upload `bharat-clock-lambda.zip` (files at the zip root), handler `lambda_function.lambda_handler`, env var `TABLE_NAME=BharatClock`, timeout 10 s, memory 256 MB.
3. Add an inline IAM policy allowing `dynamodb:GetItem, PutItem, DeleteItem, Query, Scan, BatchWriteItem` on the table.
4. Enable a **Function URL** with auth type `NONE`, then open it.
5. Optional reminders: EventBridge schedule with input `{"action":"reminders"}`, set `SES_SENDER` to a verified SES address.

## Known limits
- Some legal values are secondary-source and flagged `VERIFY-NEEDED` until checked against the official Act, Rules or notified list.
- Interest is an estimate, and the user supplies the current RBI Bank Rate.
- The workspace code is a demo convenience, not real authentication. Use synthetic data only.
- The app does not connect to any government portal and cannot file complaints for you.
