#!/usr/bin/env python3
"""
fetch_config.py

Fetches the sing-box config from AWS via two independent pathways:
  1. Invoke the Lambda function and extract the embedded config from its response
  2. Fetch config.json.gz directly from S3 and decompress it

Both pathways are attempted independently by default. An error in one does not
abort the other. The script exits with a non-zero status only if every attempted
pathway fails.

Usage:
    python fetch_config.py [--output-dir <path>] [--lambda-only | --s3-only]

Required environment variables:
    AWS_ACCESS_KEY_ID       proxy-config-consumer access key
    AWS_SECRET_ACCESS_KEY   proxy-config-consumer secret key
    AWS_DEFAULT_REGION      e.g. ap-east-1
    LAMBDA_FUNCTION_NAME    name of the deployed Lambda function (not needed with --s3-only)
    OUTPUT_S3_BUCKET        bucket name (not needed with --lambda-only)
    OUTPUT_S3_KEY           object key (default: config.json.gz, not needed with --lambda-only)

Options:
    --output-dir <path>     Directory to write output files.
                            Default: tests/actual
    --lambda-only           Fetch from Lambda only; skip S3.
    --s3-only               Fetch from S3 only; skip Lambda.

Output files:
    <output-dir>/aws_lambda_response.json   raw Lambda response payload
    <output-dir>/aws_lambda_config.json     config extracted from Lambda response
    <output-dir>/aws_s3_config.json         config fetched from S3 and decompressed
"""

import argparse
import base64
import gzip
import json
import os
import sys
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError


os.environ.setdefault("PROXY_LIST_URL", "https://mirror.xeovo.xyz/proxy/pw/duOYDPWYXyi1fc7tXqUmXkHkR5XafCep/plain/config/")
os.environ.setdefault("OUTPUT_S3_BUCKET", "proxy-resolver-test")
os.environ.setdefault("OUTPUT_S3_KEY", "config.json.gz")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "")
os.environ.setdefault("AWS_DEFAULT_REGION", "ca-central-1")
os.environ.setdefault("LAMBDA_FUNCTION_NAME", "proxy-resolver")

# ---------------------------------------------------------------------------
# CLI arguments
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch sing-box config from AWS Lambda and/or S3.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("tests/actual"),
        metavar="PATH",
        help="Directory to write output files (default: tests/actual)",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--lambda-only",
        action="store_true",
        help="Fetch from Lambda only; skip S3.",
    )
    source.add_argument(
        "--s3-only",
        action="store_true",
        help="Fetch from S3 only; skip Lambda.",
    )
    return parser.parse_args()


# ---------------------------------------------------------------------------
# Config from environment
# ---------------------------------------------------------------------------

def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        print(f"ERROR: environment variable {name} is not set.", file=sys.stderr)
        sys.exit(1)
    return value


# ---------------------------------------------------------------------------
# Lambda pathway
# ---------------------------------------------------------------------------

def fetch_from_lambda(
    session: boto3.Session,
    function_name: str,
    out_dir: Path,
) -> bool:
    """
    Invoke the Lambda and extract the embedded config from its response.

    Writes:
      <out_dir>/aws_lambda_response.json   -- raw Lambda response payload
      <out_dir>/aws_lambda_config.json     -- decompressed config JSON

    Returns True on success, False if any step fails (errors printed to stderr).
    """
    print(f"[Lambda] Invoking {function_name} ...")

    lam = session.client("lambda")

    try:
        response = lam.invoke(
            FunctionName=function_name,
            InvocationType="RequestResponse",  # synchronous
            Payload=b"{}",
        )
    except (BotoCoreError, ClientError) as exc:
        print(f"[Lambda] ERROR: Invocation failed: {exc}", file=sys.stderr)
        return False

    http_status = response["StatusCode"]
    if http_status != 200:
        print(f"[Lambda] ERROR: HTTP status {http_status}.", file=sys.stderr)
        return False

    raw_payload = response["Payload"].read()
    lambda_response_path = out_dir / "aws_lambda_response.json"
    lambda_response_path.write_bytes(raw_payload)
    print(f"[Lambda] Raw response saved to {lambda_response_path}")

    try:
        body = json.loads(raw_payload)
    except json.JSONDecodeError as exc:
        print(f"[Lambda] ERROR: Response is not valid JSON: {exc}", file=sys.stderr)
        return False

    if "FunctionError" in response:
        print(
            f"[Lambda] ERROR: Function error ({response['FunctionError']}):\n"
            + json.dumps(body, indent=2),
            file=sys.stderr,
        )
        return False

    status    = body.get("status")
    outbounds = body.get("outbounds_count", "?")
    rejected  = body.get("rejected_count", "?")
    print(f"[Lambda] status={status}  outbounds={outbounds}  rejected={rejected}")

    if status != "ok":
        print(f"[Lambda] ERROR: status={status!r}, expected 'ok'.", file=sys.stderr)
        return False

    if "config_gz_b64" not in body:
        print("[Lambda] ERROR: Response missing 'config_gz_b64' field.", file=sys.stderr)
        return False

    try:
        config_bytes = gzip.decompress(base64.b64decode(body["config_gz_b64"]))
    except Exception as exc:
        print(f"[Lambda] ERROR: Failed to decompress config: {exc}", file=sys.stderr)
        return False

    lambda_config_path = out_dir / "aws_lambda_config.json"
    lambda_config_path.write_bytes(config_bytes)
    print(f"[Lambda] Config (decompressed) saved to {lambda_config_path}")
    return True


# ---------------------------------------------------------------------------
# S3 pathway
# ---------------------------------------------------------------------------

def fetch_from_s3(
    session: boto3.Session,
    bucket: str,
    key: str,
    out_dir: Path,
) -> bool:
    """
    Fetch config.json.gz from S3 and decompress it.

    Writes:
      <out_dir>/aws_s3_config.json   -- decompressed config JSON

    Returns True on success, False if any step fails (errors printed to stderr).
    """
    print(f"[S3] Fetching s3://{bucket}/{key} ...")

    s3 = session.client("s3")

    try:
        obj = s3.get_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        print(f"[S3] ERROR: GetObject failed ({code}): {exc}", file=sys.stderr)
        return False

    compressed_bytes = obj["Body"].read()
    encryption       = obj.get("ServerSideEncryption", "none")
    print(f"[S3] Encryption: {encryption}")  # expect AES256
    print(f"[S3] Compressed size: {len(compressed_bytes)} bytes")

    try:
        config_bytes = gzip.decompress(compressed_bytes)
    except Exception as exc:
        print(f"[S3] ERROR: Failed to decompress object: {exc}", file=sys.stderr)
        return False

    print(f"[S3] Decompressed size: {len(config_bytes)} bytes")

    s3_config_path = out_dir / "aws_s3_config.json"
    s3_config_path.write_bytes(config_bytes)
    print(f"[S3] Config saved to {s3_config_path}")
    return True


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def validate_config(path: Path) -> bool:
    """
    Check that the config at *path* is valid JSON with the required top-level
    keys. Returns True on success, False otherwise (errors printed to stderr).
    """
    try:
        config = json.loads(path.read_bytes())
    except json.JSONDecodeError as exc:
        print(f"[Validate] ERROR: {path.name} is not valid JSON: {exc}", file=sys.stderr)
        return False

    for required_key in ("outbounds", "dns", "route"):
        if required_key not in config:
            print(
                f"[Validate] ERROR: {path.name} is missing top-level key: {required_key!r}",
                file=sys.stderr,
            )
            return False

    outbound_count = len(config.get("outbounds", []))
    print(f"[Validate] {path.name}: outbounds={outbound_count}  OK")
    return True


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    args = parse_args()

    run_lambda = not args.s3_only
    run_s3     = not args.lambda_only

    out_dir: Path = args.output_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    # Only require env vars that the selected pathways actually need.
    AWS_ACCESS_KEY_ID     = require_env("AWS_ACCESS_KEY_ID")
    AWS_SECRET_ACCESS_KEY = require_env("AWS_SECRET_ACCESS_KEY")
    AWS_REGION            = require_env("AWS_DEFAULT_REGION")
    FUNCTION_NAME         = require_env("LAMBDA_FUNCTION_NAME") if run_lambda else None
    BUCKET                = require_env("OUTPUT_S3_BUCKET")     if run_s3     else None
    KEY                   = os.environ.get("OUTPUT_S3_KEY", "config.json.gz").strip()

    session = boto3.Session(
        aws_access_key_id=AWS_ACCESS_KEY_ID,
        aws_secret_access_key=AWS_SECRET_ACCESS_KEY,
        region_name=AWS_REGION,
    )

    # Run the selected pathways. None = skipped, True/False = attempted outcome.
    lambda_ok = fetch_from_lambda(session, FUNCTION_NAME, out_dir) if run_lambda else None
    s3_ok     = fetch_from_s3(session, BUCKET, KEY, out_dir)       if run_s3     else None

    attempted = [ok for ok in (lambda_ok, s3_ok) if ok is not None]
    if not any(attempted):
        print(
            "\nERROR: All attempted pathways failed. No config was saved.",
            file=sys.stderr,
        )
        sys.exit(1)

    # Summarise pathway outcomes.
    print()
    if lambda_ok is not None:
        print(f"Lambda pathway: {'OK' if lambda_ok else 'FAILED (see errors above)'}")
    if s3_ok is not None:
        print(f"S3 pathway:     {'OK' if s3_ok     else 'FAILED (see errors above)'}")

    # Validate configs for the pathways that were run.
    configs_to_validate = []
    if run_lambda:
        configs_to_validate.append("aws_lambda_config.json")
    if run_s3:
        configs_to_validate.append("aws_s3_config.json")

    print()
    all_valid = True
    for filename in configs_to_validate:
        config_path = out_dir / filename
        if config_path.exists():
            if not validate_config(config_path):
                all_valid = False

    if not all_valid:
        sys.exit(1)

    print()
    print("All produced configs passed validation.")

    if s3_ok:
        s3_config_path = out_dir / "aws_s3_config.json"
        print(f"Run inside dev container to fully validate:")
        print(f"  sing-box check -c {s3_config_path}")


if __name__ == "__main__":
    main()