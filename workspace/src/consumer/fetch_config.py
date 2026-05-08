#!/usr/bin/env python3
"""
fetch_config.py

Fetches the sing-box config from AWS or DNS via one of four execution modes:

  lambda-then-s3-then-dns (default):
    Attempt Lambda first. On success, write config and skip S3 and DNS.
    On failure, fall back to S3. On S3 failure, fall back to DNS
    (if DNS_HOSTNAME and SHARED_SECRET_HEX are set).

  --lambda-only:
    Attempt Lambda only; do not fall back to S3 or DNS.

  --s3-only:
    Attempt S3 only; skip Lambda and DNS.

  --dns-only:
    Fetch from DNS TXT records only; skip Lambda and S3.

The script exits with a non-zero status if:
  - every attempted pathway fails (no config was written), OR
  - a config was written but fails structural validation.

Usage:
    python fetch_config.py [--output-file <path>] [--lambda-only | --s3-only | --dns-only]
                           [--http-proxy IP:PORT [--http-proxy IP:PORT ...]]
                           [--socks-proxy IP:PORT [--socks-proxy IP:PORT ...]]

Required environment variables:
    AWS_ACCESS_KEY_ID       proxy-config-consumer access key (not needed with --dns-only)
    AWS_SECRET_ACCESS_KEY   proxy-config-consumer secret key (not needed with --dns-only)
    AWS_DEFAULT_REGION      e.g. ap-east-1 (not needed with --dns-only)
    LAMBDA_FUNCTION_NAME    name of the deployed Lambda function (not needed with --s3-only or --dns-only)
    OUTPUT_S3_BUCKET        bucket name (not needed with --lambda-only or --dns-only)
    OUTPUT_S3_KEY           object key (default: config.json.gz, not needed with --lambda-only or --dns-only)
    DNS_HOSTNAME            hostname for DNS TXT record lookup (required with --dns-only;
                            optional in default mode to enable the DNS fallback)
    SHARED_SECRET_HEX       hex-encoded shared secret for decryption (required with --dns-only;
                            optional in default mode to enable the DNS fallback)
    DNS_ENV                 environment whose DNS records to read: dev, stg, or prod
                            (optional; default: prod)

Options:
    --output-file <path>    File to write the decompressed config JSON.
                            Parent directories are created if needed.
                            Default: config.json (in the current working directory)
    --lambda-only           Fetch from Lambda only; do not fall back to S3 or DNS.
    --s3-only               Fetch from S3 only; skip Lambda and DNS.
    --dns-only              Fetch from DNS TXT records only; skip Lambda and S3.
    --http-proxy IP:PORT    Route boto3 traffic through an HTTP proxy. May be repeated.
                            Each proxy is tried in order; if all fail (or none are
                            given), a direct connection is used.
    --socks-proxy IP:PORT   Route DNS traffic through a SOCKS5 proxy. May be repeated;
                            each is tried in order before falling back to a direct
                            connection.

Output:
    <output-file>   decompressed config JSON (written by whichever pathway succeeds)
"""

import argparse
import base64
import gzip
import json
import logging
import os
import sys
import tempfile
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from dns_reader import fetch_from_dns

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("fetch_config")


os.environ.setdefault("OUTPUT_S3_BUCKET", "proxy-resolver-test")
os.environ.setdefault("OUTPUT_S3_KEY", "config.json.gz")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "")
os.environ.setdefault("AWS_DEFAULT_REGION", "ca-central-1")
os.environ.setdefault("LAMBDA_FUNCTION_NAME", "proxy-resolver")
os.environ.setdefault("DNS_HOSTNAME", "")
os.environ.setdefault("SHARED_SECRET_HEX", "")
os.environ.setdefault("DNS_ENV", "prod")

# ---------------------------------------------------------------------------
# CLI arguments
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch sing-box config from AWS Lambda, S3, or DNS TXT records.",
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
        help="Fetch from Lambda only; do not fall back to S3 or DNS.",
    )
    source.add_argument(
        "--s3-only",
        action="store_true",
        help="Fetch from S3 only; skip Lambda and DNS.",
    )
    source.add_argument(
        "--dns-only",
        action="store_true",
        help="Fetch from DNS TXT records only; skip Lambda and S3.",
    )
    parser.add_argument(
        "--http-proxy",
        action="append",
        default=[],
        dest="http_proxy",
        metavar="IP:PORT",
        help=(
            "HTTP proxy address (IP:port) for boto3 traffic. "
            "May be repeated; each is tried in order before falling back to direct connection."
        ),
    )
    parser.add_argument(
        "--proxy",
        action="append",
        dest="http_proxy",
        metavar="IP:PORT",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--socks-proxy",
        action="append",
        default=[],
        dest="socks_proxy",
        metavar="IP:PORT",
        help=(
            "Route DNS traffic through a SOCKS5 proxy (IP:port). "
            "May be repeated; each is tried in order before falling back to a direct connection."
        ),
    )
    return parser.parse_args()


# ---------------------------------------------------------------------------
# Config from environment
# ---------------------------------------------------------------------------

def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        log.error("Environment variable %s is not set.", name)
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
    log.info("[Lambda] Invoking %s ...", function_name)

    lam = session.client("lambda")

    try:
        response = lam.invoke(
            FunctionName=function_name,
            InvocationType="RequestResponse",  # synchronous
            Payload=b"{}",
        )
    except (BotoCoreError, ClientError) as exc:
        log.error("[Lambda] Invocation failed: %s", exc)
        return False

    http_status = response["StatusCode"]
    if http_status != 200:
        log.error("[Lambda] HTTP status %d.", http_status)
        return False

    raw_payload = response["Payload"].read()

    try:
        body = json.loads(raw_payload)
    except json.JSONDecodeError as exc:
        log.error("[Lambda] Response is not valid JSON: %s", exc)
        return False

    if "FunctionError" in response:
        log.error(
            "[Lambda] Function error (%s):\n%s",
            response["FunctionError"],
            json.dumps(body, indent=2),
        )
        return False

    status    = body.get("status")
    outbounds = body.get("outbounds_count", "?")
    rejected  = body.get("rejected_count", "?")
    log.info("[Lambda] status=%s  outbounds=%s  rejected=%s", status, outbounds, rejected)

    if status != "ok":
        log.error("[Lambda] status=%r, expected 'ok'.", status)
        return False

    if "config_gz_b64" not in body:
        log.error("[Lambda] Response missing 'config_gz_b64' field.")
        return False

    try:
        config_bytes = gzip.decompress(base64.b64decode(body["config_gz_b64"]))
    except Exception as exc:
        log.error("[Lambda] Failed to decompress config: %s", exc)
        return False

    with tempfile.NamedTemporaryFile(
        dir=out_file.parent, delete=False, suffix=".tmp",
    ) as tmp:
        tmp.write(config_bytes)
        tmp_path = Path(tmp.name)
    os.rename(tmp_path, out_file)
    log.info("[Lambda] Config (decompressed) saved to %s", out_file)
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
    log.info("[S3] Fetching s3://%s/%s ...", bucket, key)

    s3 = session.client("s3")

    try:
        obj = s3.get_object(Bucket=bucket, Key=key)
    except (BotoCoreError, ClientError) as exc:
        log.error("[S3] GetObject failed: %s", exc)
        return False

    compressed_bytes = obj["Body"].read()
    encryption       = obj.get("ServerSideEncryption", "none")
    log.info("[S3] Encryption: %s", encryption)  # expect AES256
    log.info("[S3] Compressed size: %d bytes", len(compressed_bytes))

    try:
        config_bytes = gzip.decompress(compressed_bytes)
    except Exception as exc:
        log.error("[S3] Failed to decompress object: %s", exc)
        return False

    log.info("[S3] Decompressed size: %d bytes", len(config_bytes))

    with tempfile.NamedTemporaryFile(
        dir=out_file.parent, delete=False, suffix=".tmp",
    ) as tmp:
        tmp.write(config_bytes)
        tmp_path = Path(tmp.name)
    os.rename(tmp_path, out_file)
    log.info("[S3] Config saved to %s", out_file)
    return True


# ---------------------------------------------------------------------------
# DNS pathway
# ---------------------------------------------------------------------------
# fetch_from_dns is imported from dns_reader; see dns_reader.py for the
# implementation. Placed here structurally alongside Lambda and S3.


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
        log.error("[Validate] %s is not valid JSON: %s", path.name, exc)
        return False

    for required_key in ("outbounds", "dns", "route"):
        if required_key not in config:
            log.error(
                "[Validate] %s is missing top-level key: %r",
                path.name,
                required_key,
            )
            return False

    outbound_count = len(config.get("outbounds", []))
    log.info("[Validate] %s: outbounds=%d  OK", path.name, outbound_count)
    return True


# ---------------------------------------------------------------------------
# Fetch attempt (one pass with a given proxy or no proxy)
# ---------------------------------------------------------------------------

def attempt_fetch(
    session: boto3.Session | None,
    out_file: Path,
    function_name: str | None,
    bucket: str | None,
    key: str | None,
    lambda_only: bool,
    s3_only: bool,
    dns_only: bool,
    hostname: str | None,
    shared_secret_hex: str | None,
    env: str = "prod",
) -> tuple[bool | None, bool | None, bool | None]:
    """
    Run one complete fetch attempt. Proxy routing is controlled by the
    HTTP_PROXY / HTTPS_PROXY environment variables set by the caller.
    Returns (lambda_ok, s3_ok, dns_ok) using the True/False/None convention:
      True  -- pathway attempted and succeeded
      False -- pathway attempted and failed
      None  -- pathway was not attempted
    """
    lambda_ok: bool | None = None
    s3_ok:     bool | None = None
    dns_ok:    bool | None = None

    if s3_only:
        s3_ok = fetch_from_s3(session, bucket, key, out_file)

    elif lambda_only:
        lambda_ok = fetch_from_lambda(session, function_name, out_file)

    elif dns_only:
        dns_ok = fetch_from_dns(hostname, shared_secret_hex, out_file, env)

    else:
        lambda_ok = fetch_from_lambda(session, function_name, out_file)
        if not lambda_ok:
            log.warning("Lambda pathway failed. Falling back to S3.")
            s3_ok = fetch_from_s3(session, bucket, key, out_file)
            if not s3_ok:
                if hostname and shared_secret_hex:
                    log.warning("S3 pathway failed. Falling back to DNS.")
                    dns_ok = fetch_from_dns(hostname, shared_secret_hex, out_file, env)
                else:
                    log.warning(
                        "S3 pathway failed. DNS fallback unavailable: "
                        "DNS_HOSTNAME or SHARED_SECRET_HEX not set."
                    )

    return lambda_ok, s3_ok, dns_ok


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    args = parse_args()

    out_file: Path = args.output_file
    out_file.parent.mkdir(parents=True, exist_ok=True)

    # Determine execution mode from flags.
    # All three source flags are mutually exclusive (enforced by argparse).
    # Neither flag means lambda-then-s3-then-dns (default).
    lambda_only = args.lambda_only
    s3_only     = args.s3_only
    dns_only    = args.dns_only
    env         = os.environ.get("DNS_ENV", "prod").strip()

    # DNS credentials: required for --dns-only; optional in default mode
    # (missing vars disable the DNS fallback with a warning at attempt time).
    if dns_only:
        hostname          = require_env("DNS_HOSTNAME")
        shared_secret_hex = require_env("SHARED_SECRET_HEX")
    else:
        hostname          = os.environ.get("DNS_HOSTNAME", "").strip() or None
        shared_secret_hex = os.environ.get("SHARED_SECRET_HEX", "").strip() or None

    # Only require AWS env vars that the selected mode actually needs.
    if not dns_only:
        require_env("AWS_ACCESS_KEY_ID")
        require_env("AWS_SECRET_ACCESS_KEY")
        require_env("AWS_DEFAULT_REGION")

        AWS_ACCESS_KEY_ID     = os.environ["AWS_ACCESS_KEY_ID"].strip()
        AWS_SECRET_ACCESS_KEY = os.environ["AWS_SECRET_ACCESS_KEY"].strip()
        AWS_REGION            = os.environ["AWS_DEFAULT_REGION"].strip()
        FUNCTION_NAME         = require_env("LAMBDA_FUNCTION_NAME") if not s3_only    else None
        BUCKET                = require_env("OUTPUT_S3_BUCKET")     if not lambda_only else None
        KEY                   = os.environ.get("OUTPUT_S3_KEY", "config.json.gz").strip()

        session = boto3.Session(
            aws_access_key_id=AWS_ACCESS_KEY_ID,
            aws_secret_access_key=AWS_SECRET_ACCESS_KEY,
            region_name=AWS_REGION,
        )
    else:
        session       = None
        FUNCTION_NAME = None
        BUCKET        = None
        KEY           = None

    # ------------------------------------------------------------------
    # Try each proxy in order; stop as soon as any attempt succeeds.
    # If no proxies were given, or all fail, run directly (no proxy).
    #
    # lambda_ok / s3_ok / dns_ok:
    #   True  -- pathway attempted and succeeded
    #   False -- pathway attempted and failed
    #   None  -- pathway was not attempted
    # ------------------------------------------------------------------

    lambda_ok: bool | None = None
    s3_ok:     bool | None = None
    dns_ok:    bool | None = None

    for proxy_addr in args.http_proxy:
        http_proxy_url = f"http://{proxy_addr}"
        log.info("Trying HTTP proxy: %s", http_proxy_url)
        os.environ["HTTP_PROXY"] = http_proxy_url
        os.environ["HTTPS_PROXY"] = http_proxy_url
        lambda_ok, s3_ok, dns_ok = attempt_fetch(
            session, out_file, FUNCTION_NAME, BUCKET, KEY,
            lambda_only, s3_only, dns_only, hostname, shared_secret_hex, env,
        )
        if any(ok for ok in (lambda_ok, s3_ok, dns_ok) if ok is not None):
            break

    # Clear proxy env vars before the direct attempt.
    os.environ.pop("HTTP_PROXY", None)
    os.environ.pop("HTTPS_PROXY", None)

    if not any(ok for ok in (lambda_ok, s3_ok, dns_ok) if ok is not None):
        # No proxy succeeded (or no proxies were provided); run directly.
        if args.http_proxy:
            log.warning("All proxies failed. Attempting direct connection.")
        lambda_ok, s3_ok, dns_ok = attempt_fetch(
            session, out_file, FUNCTION_NAME, BUCKET, KEY,
            lambda_only, s3_only, dns_only, hostname, shared_secret_hex, env,
        )

    # ------------------------------------------------------------------
    # Check that at least one pathway succeeded.
    # ------------------------------------------------------------------

    attempted = [ok for ok in (lambda_ok, s3_ok, dns_ok) if ok is not None]
    if not any(attempted):
        log.error("All attempted pathways failed. No config was saved.")
        sys.exit(1)

    # Summarise pathway outcomes.
    if lambda_ok is not None:
        if lambda_ok:
            log.info("Lambda pathway: OK")
        else:
            log.error("Lambda pathway: FAILED (see errors above)")
    if s3_ok is not None:
        if s3_ok:
            log.info("S3 pathway: OK")
        else:
            log.error("S3 pathway: FAILED (see errors above)")
    if dns_ok is not None:
        if dns_ok:
            log.info("DNS pathway: OK")
        else:
            log.error("DNS pathway: FAILED (see errors above)")

    # ------------------------------------------------------------------
    # Validate the single output file (post-run summary; not a retry gate).
    # ------------------------------------------------------------------

    if not validate_config(out_file):
        sys.exit(1)

    log.info("Config passed validation: %s", out_file)
    log.info("Run inside dev container to fully validate:")
    log.info("  sing-box check -c %s", out_file)


if __name__ == "__main__":
    main()