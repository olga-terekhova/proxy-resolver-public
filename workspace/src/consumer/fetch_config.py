#!/usr/bin/env python3
"""
fetch_config.py

Fetches the sing-box config from AWS via one of three execution modes:

  lambda-then-s3 (default):
    Attempt Lambda first. On success, write config and skip S3.
    On failure, print a warning and attempt S3 as a fallback.

  --lambda-only:
    Attempt Lambda only; do not fall back to S3.

  --s3-only:
    Attempt S3 only; skip Lambda entirely.

The script exits with a non-zero status if:
  - every attempted pathway fails (no config was written), OR
  - a config was written but fails structural validation.

Usage:
    python fetch_config.py [--output-file <path>] [--lambda-only | --s3-only]
                           [--proxy IP:PORT [--proxy IP:PORT ...]]

Required environment variables:
    AWS_ACCESS_KEY_ID       proxy-config-consumer access key
    AWS_SECRET_ACCESS_KEY   proxy-config-consumer secret key
    AWS_DEFAULT_REGION      e.g. ap-east-1
    LAMBDA_FUNCTION_NAME    name of the deployed Lambda function (not needed with --s3-only)
    OUTPUT_S3_BUCKET        bucket name (not needed with --lambda-only)
    OUTPUT_S3_KEY           object key (default: config.json.gz, not needed with --lambda-only)

Options:
    --output-file <path>    File to write the decompressed config JSON.
                            Parent directories are created if needed.
                            Default: config.json (in the current working directory)
    --lambda-only           Fetch from Lambda only; do not fall back to S3.
    --s3-only               Fetch from S3 only; skip Lambda.
    --proxy IP:PORT         Route boto3 traffic through an HTTP proxy. May be repeated.
                            Each proxy is tried in order; if all fail (or none are
                            given), a direct connection is used. SOCKS5 proxies are
                            not supported; use an HTTP proxy or an HTTP-to-SOCKS forwarder.

Output:
    <output-file>   decompressed config JSON (written by whichever pathway succeeds)
"""

import argparse
import base64
import gzip
import json
import os
import sys
import tempfile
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
        "--output-file",
        type=Path,
        default=Path("config.json"),
        metavar="PATH",
        help="File to write the decompressed config JSON (default: config.json)",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--lambda-only",
        action="store_true",
        help="Fetch from Lambda only; do not fall back to S3.",
    )
    source.add_argument(
        "--s3-only",
        action="store_true",
        help="Fetch from S3 only; skip Lambda.",
    )
    parser.add_argument(
        "--proxy",
        action="append",
        default=[],
        metavar="IP:PORT",
        help=(
            "HTTP proxy address (IP:port) for boto3 traffic. "
            "May be repeated; each is tried in order before falling back to direct connection."
        ),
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
    out_file: Path,
) -> bool:
    """
    Invoke the Lambda and write the decompressed config to out_file.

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

    with tempfile.NamedTemporaryFile(
        dir=out_file.parent, delete=False, suffix=".tmp",
    ) as tmp:
        tmp.write(config_bytes)
        tmp_path = Path(tmp.name)
    os.rename(tmp_path, out_file)
    print(f"[Lambda] Config (decompressed) saved to {out_file}")
    return True


# ---------------------------------------------------------------------------
# S3 pathway
# ---------------------------------------------------------------------------

def fetch_from_s3(
    session: boto3.Session,
    bucket: str,
    key: str,
    out_file: Path,
) -> bool:
    """
    Fetch config.json.gz from S3, decompress it, and write to out_file.

    Returns True on success, False if any step fails (errors printed to stderr).
    """
    print(f"[S3] Fetching s3://{bucket}/{key} ...")

    s3 = session.client("s3")

    try:
        obj = s3.get_object(Bucket=bucket, Key=key)
    except (BotoCoreError, ClientError) as exc:
        print(f"[S3] ERROR: GetObject failed: {exc}", file=sys.stderr)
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

    with tempfile.NamedTemporaryFile(
        dir=out_file.parent, delete=False, suffix=".tmp",
    ) as tmp:
        tmp.write(config_bytes)
        tmp_path = Path(tmp.name)
    os.rename(tmp_path, out_file)
    print(f"[S3] Config saved to {out_file}")
    return True


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def validate_config(path: Path) -> bool:
    """
    Check that the config at path is valid JSON with the required top-level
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
# Fetch attempt (one pass with a given proxy or no proxy)
# ---------------------------------------------------------------------------

def attempt_fetch(
    session: boto3.Session,
    out_file: Path,
    function_name: str | None,
    bucket: str | None,
    key: str,
    lambda_only: bool,
    s3_only: bool,
) -> tuple[bool | None, bool | None]:
    """
    Run one complete fetch attempt. Proxy routing is controlled by the
    HTTP_PROXY / HTTPS_PROXY environment variables set by the caller.
    Returns (lambda_ok, s3_ok) using the True/False/None convention:
      True  -- pathway attempted and succeeded
      False -- pathway attempted and failed
      None  -- pathway was not attempted
    """
    lambda_ok: bool | None = None
    s3_ok:     bool | None = None

    if s3_only:
        s3_ok = fetch_from_s3(session, bucket, key, out_file)

    elif lambda_only:
        lambda_ok = fetch_from_lambda(session, function_name, out_file)

    else:
        lambda_ok = fetch_from_lambda(session, function_name, out_file)
        if not lambda_ok:
            print("\nWARNING: Lambda pathway failed. Falling back to S3.")
            s3_ok = fetch_from_s3(session, bucket, key, out_file)

    return lambda_ok, s3_ok


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    args = parse_args()

    out_file: Path = args.output_file
    out_file.parent.mkdir(parents=True, exist_ok=True)

    # Determine execution mode from flags.
    # --lambda-only and --s3-only are mutually exclusive (enforced by argparse).
    # Neither flag means lambda-then-s3 (default).
    lambda_only = args.lambda_only
    s3_only     = args.s3_only

    # Only require env vars that the selected mode actually needs.
    require_env("AWS_ACCESS_KEY_ID")
    require_env("AWS_SECRET_ACCESS_KEY")
    require_env("AWS_DEFAULT_REGION")

    AWS_ACCESS_KEY_ID     = os.environ["AWS_ACCESS_KEY_ID"].strip()
    AWS_SECRET_ACCESS_KEY = os.environ["AWS_SECRET_ACCESS_KEY"].strip()
    AWS_REGION            = os.environ["AWS_DEFAULT_REGION"].strip()
    FUNCTION_NAME         = require_env("LAMBDA_FUNCTION_NAME") if not s3_only     else None
    BUCKET                = require_env("OUTPUT_S3_BUCKET")     if not lambda_only  else None
    KEY                   = os.environ.get("OUTPUT_S3_KEY", "config.json.gz").strip()

    session = boto3.Session(
        aws_access_key_id=AWS_ACCESS_KEY_ID,
        aws_secret_access_key=AWS_SECRET_ACCESS_KEY,
        region_name=AWS_REGION,
    )

    # ------------------------------------------------------------------
    # Try each proxy in order; stop as soon as any attempt succeeds.
    # If no proxies were given, or all fail, run directly (no proxy).
    #
    # lambda_ok / s3_ok:
    #   True  -- pathway attempted and succeeded
    #   False -- pathway attempted and failed
    #   None  -- pathway was not attempted
    # ------------------------------------------------------------------

    lambda_ok: bool | None = None
    s3_ok:     bool | None = None

    for proxy_addr in args.proxy:
        proxy_url = f"http://{proxy_addr}"
        print(f"\nTrying proxy: {proxy_url}")
        os.environ["HTTP_PROXY"] = proxy_url
        os.environ["HTTPS_PROXY"] = proxy_url
        lambda_ok, s3_ok = attempt_fetch(
            session, out_file, FUNCTION_NAME, BUCKET, KEY,
            lambda_only, s3_only,
        )
        if any(ok for ok in (lambda_ok, s3_ok) if ok is not None):
            break

    # Clear proxy env vars before the direct attempt.
    os.environ.pop("HTTP_PROXY", None)
    os.environ.pop("HTTPS_PROXY", None)

    if not any(ok for ok in (lambda_ok, s3_ok) if ok is not None):
        # No proxy succeeded (or no proxies were provided); run directly.
        if args.proxy:
            print("\nAll proxies failed. Attempting direct connection.")
        lambda_ok, s3_ok = attempt_fetch(
            session, out_file, FUNCTION_NAME, BUCKET, KEY,
            lambda_only, s3_only,
        )

    # ------------------------------------------------------------------
    # Check that at least one pathway succeeded.
    # ------------------------------------------------------------------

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

    # ------------------------------------------------------------------
    # Validate the single output file (post-run summary; not a retry gate).
    # ------------------------------------------------------------------

    print()
    if not validate_config(out_file):
        sys.exit(1)

    print()
    print(f"Config passed validation: {out_file}")
    print(f"Run inside dev container to fully validate:")
    print(f"  sing-box check -c {out_file}")


if __name__ == "__main__":
    main()