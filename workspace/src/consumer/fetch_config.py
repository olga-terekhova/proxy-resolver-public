#!/usr/bin/env python3
"""
test-aws-consumer.py

Simulates the full external consumer flow using proxy-config-consumer credentials:
  1. Invoke the Lambda function (synchronous)
  2. Verify the response contains a valid assembled config (compressed, base64-encoded)
  3. Fetch config.json.gz from S3 and decompress
  4. Write both to tests/actual/ for downstream validation

Usage:
    python test-aws-consumer.py

Required environment variables:
    AWS_ACCESS_KEY_ID       proxy-config-consumer access key
    AWS_SECRET_ACCESS_KEY   proxy-config-consumer secret key
    AWS_DEFAULT_REGION      e.g. ap-east-1
    LAMBDA_FUNCTION_NAME    name of the deployed Lambda function
    OUTPUT_S3_BUCKET        bucket name
    OUTPUT_S3_KEY           object key (default: config.json.gz)

Output files:
    tests/actual/aws_lambda_response.json   raw Lambda response
    tests/actual/aws_s3_config.json         config fetched from S3 and decompressed
"""

import base64
import gzip
import json
import os
import sys
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError


# ---------------------------------------------------------------------------
# Config from environment
# ---------------------------------------------------------------------------

def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        print(f"ERROR: environment variable {name} is not set.", file=sys.stderr)
        sys.exit(1)
    return value


AWS_ACCESS_KEY_ID     = require_env("AWS_ACCESS_KEY_ID")
AWS_SECRET_ACCESS_KEY = require_env("AWS_SECRET_ACCESS_KEY")
AWS_REGION            = require_env("AWS_DEFAULT_REGION")
FUNCTION_NAME         = require_env("LAMBDA_FUNCTION_NAME")
BUCKET                = require_env("OUTPUT_S3_BUCKET")
KEY                   = os.environ.get("OUTPUT_S3_KEY", "config.json.gz").strip()

OUT_DIR = Path("tests/actual")
OUT_DIR.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# AWS session — uses proxy-config-consumer credentials explicitly
# ---------------------------------------------------------------------------

session = boto3.Session(
    aws_access_key_id=AWS_ACCESS_KEY_ID,
    aws_secret_access_key=AWS_SECRET_ACCESS_KEY,
    region_name=AWS_REGION,
)


# ---------------------------------------------------------------------------
# Step 1 — Invoke the Lambda
# ---------------------------------------------------------------------------

print(f"[1/3] Invoking Lambda: {FUNCTION_NAME} ...")

lam = session.client("lambda")

try:
    response = lam.invoke(
        FunctionName=FUNCTION_NAME,
        InvocationType="RequestResponse",  # synchronous
        Payload=b"{}",
    )
except (BotoCoreError, ClientError) as exc:
    print(f"ERROR: Lambda invocation failed: {exc}", file=sys.stderr)
    sys.exit(1)

http_status = response["StatusCode"]
if http_status != 200:
    print(f"ERROR: Lambda returned HTTP {http_status}.", file=sys.stderr)
    sys.exit(1)

raw_payload = response["Payload"].read()
lambda_response_path = OUT_DIR / "aws_lambda_response.json"
lambda_response_path.write_bytes(raw_payload)
print(f"     Response saved to {lambda_response_path}")

try:
    body = json.loads(raw_payload)
except json.JSONDecodeError as exc:
    print(f"ERROR: Could not parse Lambda response as JSON: {exc}", file=sys.stderr)
    sys.exit(1)

# Surface any Lambda-level error (unhandled exception inside the function)
if "FunctionError" in response:
    print(f"ERROR: Lambda function error ({response['FunctionError']}):", file=sys.stderr)
    print(json.dumps(body, indent=2), file=sys.stderr)
    sys.exit(1)

status        = body.get("status")
outbounds     = body.get("outbounds_count", "?")
rejected      = body.get("rejected_count", "?")

print(f"     status={status}  outbounds={outbounds}  rejected={rejected}")

if status != "ok":
    print(f"ERROR: Lambda returned status={status!r}, expected 'ok'.", file=sys.stderr)
    sys.exit(1)

if "config_gz_b64" not in body:
    print("ERROR: Lambda response is missing 'config_gz_b64' field.", file=sys.stderr)
    sys.exit(1)

try:
    lambda_config_bytes = gzip.decompress(base64.b64decode(body["config_gz_b64"]))
except Exception as exc:
    print(f"ERROR: Failed to decompress config from Lambda response: {exc}", file=sys.stderr)
    sys.exit(1)

lambda_config_path = OUT_DIR / "aws_lambda_config.json"
lambda_config_path.write_bytes(lambda_config_bytes)
print(f"     Config (decompressed) saved to {lambda_config_path}")


# ---------------------------------------------------------------------------
# Step 2 — Fetch config.json.gz from S3
# ---------------------------------------------------------------------------

print(f"[2/3] Fetching s3://{BUCKET}/{KEY} ...")

s3 = session.client("s3")

try:
    obj = s3.get_object(Bucket=BUCKET, Key=KEY)
except ClientError as exc:
    code = exc.response["Error"]["Code"]
    print(f"ERROR: S3 GetObject failed ({code}): {exc}", file=sys.stderr)
    sys.exit(1)

compressed_bytes = obj["Body"].read()
encryption       = obj.get("ServerSideEncryption", "none")
print(f"     Encryption: {encryption}")  # expect AES256
print(f"     Compressed size: {len(compressed_bytes)} bytes")

try:
    config_bytes = gzip.decompress(compressed_bytes)
except Exception as exc:
    print(f"ERROR: Failed to decompress S3 object: {exc}", file=sys.stderr)
    sys.exit(1)

print(f"     Decompressed size: {len(config_bytes)} bytes")

s3_config_path = OUT_DIR / "aws_s3_config.json"
s3_config_path.write_bytes(config_bytes)
print(f"     Config saved to {s3_config_path}")


# ---------------------------------------------------------------------------
# Step 3 — Validate JSON structure
# ---------------------------------------------------------------------------

print("[3/3] Validating config JSON ...")

try:
    config = json.loads(config_bytes)
except json.JSONDecodeError as exc:
    print(f"ERROR: Config fetched from S3 is not valid JSON: {exc}", file=sys.stderr)
    sys.exit(1)

# Basic structural checks — enough to catch a truncated or empty upload
for required_key in ("outbounds", "dns", "route"):
    if required_key not in config:
        print(f"ERROR: Config is missing top-level key: {required_key!r}", file=sys.stderr)
        sys.exit(1)

outbound_count = len(config.get("outbounds", []))
print(f"     Outbounds in config: {outbound_count}")
print()
print("All checks passed.")
print(f"Run inside dev container to fully validate:")
print(f"  sing-box check -c {s3_config_path}")