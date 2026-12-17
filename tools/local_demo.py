"""Zero-internet local HTTP server running lambda_function.py against moto mock DynamoDB.

Usage:
  python tools/local_demo.py
  python tools/local_demo.py --host 127.0.0.1 --port 8080
"""
import argparse
import os
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

os.environ.setdefault("AWS_DEFAULT_REGION", "ap-south-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "demo")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "demo")
os.environ.setdefault("TABLE_NAME", "BharatClock")

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402
import lambda_function as lf  # noqa: E402


class LambdaHandler(BaseHTTPRequestHandler):
    def _dispatch(self):
        parsed = urllib.parse.urlsplit(self.path)
        qs = {
            k: v[-1]
            for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()
        }
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8", "replace") if length > 0 else None
        event = {
            "requestContext": {"http": {"method": self.command}},
            "rawPath": parsed.path,
            "queryStringParameters": qs or None,
            "body": body,
            "isBase64Encoded": False,
        }
        resp = lf.lambda_handler(event, None)
        status = int(resp.get("statusCode", 200))
        payload = (resp.get("body") or "").encode("utf-8")

        self.send_response(status)
        for k, v in (resp.get("headers") or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def do_GET(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def do_DELETE(self):
        self._dispatch()

    def do_HEAD(self):
        self._dispatch()


def init_mock_db():
    ddb = boto3.client("dynamodb", region_name=os.environ["AWS_DEFAULT_REGION"])
    ddb.create_table(
        TableName=lf.TABLE_NAME,
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    lf._table = None
    rules, extra = lf.db_get_rules()
    print(f"Mock DynamoDB ready: {len(rules)} rules seeded (version={extra.get('meta', {}).get('version')}).")


def main():
    parser = argparse.ArgumentParser(description="Bharat Clock offline local demo server (moto + lambda_function.py)")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="Bind port (default: 8080)")
    args = parser.parse_args()

    with mock_aws():
        init_mock_db()
        server = ThreadingHTTPServer((args.host, args.port), LambdaHandler)
        print(f"Bharat Clock offline demo running at http://{args.host}:{args.port} (Ctrl+C to stop)")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down.")
        finally:
            server.server_close()


if __name__ == "__main__":
    main()
