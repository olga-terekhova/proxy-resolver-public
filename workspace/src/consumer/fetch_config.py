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

import socks

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from dns_reader import fetch_from_dns

# Retries are disabled because run_fetch owns the fallback sequence; botocore retries
# would only multiply hang time when AWS IPs are blocked. total_max_attempts=1 is used
# instead of max_attempts=0 because botocore internally adds 1 to max_attempts before
# storing it, making max_attempts misleading. total_max_attempts maps 1:1 to intent.
_BOTO_CONFIG = Config(
    connect_timeout=5,
    read_timeout=20,
    retries={"mode": "standard", "total_max_attempts": 1},
)

_DNS_RESOLVERS = [
    ("8.8.8.8",         "dns.google"),       # Google
    ("8.8.4.4",         "dns.google"),       # Google alt
    ("1.1.1.1",         "one.one.one.one"),  # Cloudflare
    ("1.0.0.1",         "one.one.one.one"),  # Cloudflare alt
    ("9.9.9.9",         "dns.quad9.net"),    # Quad9
    ("149.112.112.112", "dns.quad9.net"),    # Quad9 alt
]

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

    lam = session.client("lambda", config=_BOTO_CONFIG)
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

    s3 = session.client("s3", config=_BOTO_CONFIG)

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


def _make_dns_sock(proxy_host: str, proxy_port: int) -> socks.socksocket | None:
    """
    Try each known DNS resolver in order through the given SOCKS5h proxy.
    Send a test query to verify the resolver actually responds before returning.
    Returns a connected socket on first success, or None if all resolvers fail.
    """
    import dns.message
    import dns.query
    import dns.rdatatype

    for resolver_ip, _hostname in _DNS_RESOLVERS:
        log.info("[DNS] Trying resolver %s:53 via SOCKS proxy %s:%d",
                 resolver_ip, proxy_host, proxy_port)
        try:
            sock = socks.socksocket()
            sock.set_proxy(socks.SOCKS5, proxy_host, proxy_port, rdns=True)
            sock.settimeout(5)
            sock.connect((resolver_ip, 53))
        except socks.ProxyConnectionError as exc:
            log.warning("[DNS] SOCKS proxy %s:%d is not reachable: %s", proxy_host, proxy_port, exc)
            return None
        except Exception as exc:
            log.warning("[DNS] SOCKS connect to resolver %s:53 failed: %s", resolver_ip, exc)
            continue

        try:
            q = dns.message.make_query("example.com", dns.rdatatype.TXT)
            r = dns.query.tcp(q, resolver_ip, sock=sock)
            if r.rcode() == dns.rcode.NOERROR:
                log.info("[DNS] Resolver %s:53 OK", resolver_ip)
                return sock
            log.warning("[DNS] Resolver %s:53 rcode=%s", resolver_ip,
                        dns.rcode.to_text(r.rcode()))
        except Exception as exc:
            log.warning("[DNS] Test query to %s:53 failed: %s", resolver_ip, exc)

        sock.close()

    log.error("[DNS] All resolvers failed via SOCKS proxy %s:%d", proxy_host, proxy_port)
    return None

# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def run_fetch(
    session: boto3.Session | None,
    out_file: Path,
    function_name: str | None,
    bucket: str | None,
    key: str | None,
    hostname: str | None,
    shared_secret_hex: str | None,
    env: str,
    http_proxies: list[str],
    socks_proxies: list[str],
    lambda_on: bool,
    s3_on: bool,
    dns_on: bool,
) -> bool:
    """
    Try each pathway in order of preference, stopping at first success.
    Proxied calls are preferred over direct; within each tier: lambda > s3 > dns.
    Returns True if any pathway succeeded, False if all failed.
    """
    def _set_http_proxy(addr: str) -> None:
        url = f"http://{addr}"
        os.environ["HTTP_PROXY"] = url
        os.environ["HTTPS_PROXY"] = url

    def _clear_http_proxy() -> None:
        os.environ.pop("HTTP_PROXY", None)
        os.environ.pop("HTTPS_PROXY", None)

    # Step 1: lambda via each http proxy
    if lambda_on:
        for proxy_addr in http_proxies:
            log.info("Trying HTTP proxy: %s", proxy_addr)
            _set_http_proxy(proxy_addr)
            try:
                if fetch_from_lambda(session, function_name, out_file):
                    return True
            finally:
                _clear_http_proxy()

    # Step 2: s3 via each http proxy
    if s3_on:
        for proxy_addr in http_proxies:
            log.info("Trying HTTP proxy: %s", proxy_addr)
            _set_http_proxy(proxy_addr)
            try:
                if fetch_from_s3(session, bucket, key, out_file):
                    return True
            finally:
                _clear_http_proxy()

    # Step 3: dns via each socks proxy
    if dns_on:
        for proxy_addr in socks_proxies:
            log.info("[DNS] Trying SOCKS proxy: %s", proxy_addr)
            proxy_host, proxy_port_str = proxy_addr.rsplit(":", 1)
            proxy_port = int(proxy_port_str)
            sock = _make_dns_sock(proxy_host, proxy_port)
            if sock is None:
                continue
            try:
                if fetch_from_dns(hostname, shared_secret_hex, out_file, env,
                                  connection_type="sock", sock=sock):
                    return True
            finally:
                sock.close()

    attempted_proxied = (
        (lambda_on and bool(http_proxies))
        or (s3_on and bool(http_proxies))
        or (dns_on and bool(socks_proxies))
    )
    if attempted_proxied:
        log.warning("All proxied attempts failed. Trying direct connection.")

    # Step 4: lambda direct
    if lambda_on and fetch_from_lambda(session, function_name, out_file):
        return True

    # Step 5: s3 direct
    if s3_on and fetch_from_s3(session, bucket, key, out_file):
        return True

    # Step 6: dns direct - public resolvers via TLS, then UDP, then system/ISP
    if dns_on:
        for resolver_ip, server_hostname in _DNS_RESOLVERS:
            if fetch_from_dns(hostname, shared_secret_hex, out_file, env,
                              connection_type="tls", resolver=resolver_ip,
                              server_hostname=server_hostname):
                return True
        for resolver_ip, _hostname in _DNS_RESOLVERS:
            if fetch_from_dns(hostname, shared_secret_hex, out_file, env,
                              connection_type="udp", resolver=resolver_ip):
                return True
        if fetch_from_dns(hostname, shared_secret_hex, out_file, env,
                          connection_type="system"):
            return True

    return False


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

    lambda_on = not s3_only and not dns_only
    s3_on     = not lambda_only and not dns_only
    dns_on    = not lambda_only and not s3_only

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

    if not run_fetch(
        session, out_file, FUNCTION_NAME, BUCKET, KEY,
        hostname, shared_secret_hex, env,
        args.http_proxy, args.socks_proxy,
        lambda_on, s3_on, dns_on,
    ):
        log.error("All attempted pathways failed. No config was saved.")
        sys.exit(1)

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