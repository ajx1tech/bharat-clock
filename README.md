# Bharat Clock

Bharat Clock helps small suppliers and Maharashtra residents find a statutory deadline, see their next steps, and prepare a letter. Built for Demo Day at the Campus to Cloud Hackathon sponsored by AWS, Techfest, IIT Bombay.

| Demo Day | Details |
| --- | --- |
| Team | **noskills** (`TM-489EDD1DD7B`) |
| Team leader | **Ajit Sharma** (`@ajx1tech`) |
| Live demo | [Open Bharat Clock](https://2g32y7s6zghotihhpjvohtvpdy0fxlvu.lambda-url.ap-southeast-2.on.aws/) |
| AWS region | Prototype deployed in `ap-southeast-2` (Sydney). Production target is `ap-south-1` (Mumbai). |

> Information only, not legal advice. Use made-up data in the demo. Keep Aadhaar, bank details, and other sensitive information out of demo inputs.

## What to show at Demo Day

Open either clock and select **Try Demo Scenario**.

- **Business payments** displays the payment due date, days overdue, estimated interest when a bank rate is supplied, and escalation steps. Overdue results include an editable demand letter.
- **Government certificates** displays the Maharashtra service deadline, officers and appeal steps, and an editable letter. An optional scholarship or admission deadline shows when to apply.
- Switch between **English, हिन्दी, and मराठी** to see the interface and editable draft in the selected language. The statutory timeline shows the clock at a glance, and the evidence checklist tracks which documents are ready.
- Download an **`.ics` calendar event** with a seven-day reminder, share a summary on **WhatsApp**, **Print / Save PDF**, or use **Listen** for a voice readout on supported browsers. The WhatsApp summary excludes reminder email addresses.

## Architecture

One AWS Lambda serves the vanilla single-file UI and JSON API through a Function URL. The `BharatClock` DynamoDB table stores rules and saved clocks. EventBridge and SES support optional email reminders. The project targets the AWS Free plan.

The deterministic rules-as-data engine uses [rules.json](rules.json) version `2026-12-14`. The seed includes source links and verification statuses and is reloaded when its version changes. The engine computes due dates and estimates without AI. The **Rules & sources** tab shows each rule’s verification status. Verify sources marked for review before relying on them.

## Run locally

Use Python 3.12, the same version used by CI.

```bash
python -m pip install boto3 moto pytest
python tools/local_demo.py
```

Open [http://127.0.0.1:8080](http://127.0.0.1:8080). The local server runs the Lambda handler with a mocked DynamoDB table and seeded rules, so it requires no live AWS resources.

## Test and build

```bash
pytest -q
python scripts/build_lambda_zip.py
```

The build runs the backend and frontend tests before writing `bharat-clock-lambda-v2.zip`. The archive contains `lambda_function.py`, `rules.json`, and `index.html` at its root. The build prints its SHA-256 checksum.
