"""
lambda_function.py

AWS Lambda handler — orchestrates the proxy config assembly pipeline:

  1. fetch_links()    — download raw proxy URI list from PROXY_LIST_URL
  2. parse_links()    — parse URIs into sing-box outbound dicts
  3. assemble_config() — merge outbounds with config_template.json

Required environment variables:
  PROXY_LIST_URL   HTTP(S) URL of the newline-separated proxy link list.

Optional environment variables:
  RESOLVE_IPS      Set to "true" to resolve proxy hostnames to IPs before
                   assembling the config (one outbound per resolved address).
  OUTPUT_S3_BUCKET S3 bucket name to upload the assembled config to.
  OUTPUT_S3_KEY    S3 object key (default: "config.json.gz").

Response payload:
  The assembled config is gzip-compressed and returned as a base64-encoded
  string under the "config_gz_b64" key, keeping the response valid JSON
  regardless of config size or content.  The S3 object (when OUTPUT_S3_BUCKET
  is set) is the raw compressed bytes, stored under OUTPUT_S3_KEY.
"""

import base64
import gzip
import json
import logging
import os

import boto3

from config_assembler import assemble_config
import dns_writer
from link_fetcher import FetchError, fetch_links
import proxy_parser

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def handler(event, context):
    # ------------------------------------------------------------------
    # 1. Read configuration from environment
    # ------------------------------------------------------------------
    url = os.environ.get("PROXY_LIST_URL", "").strip()
    if not url:
        raise ValueError("Environment variable PROXY_LIST_URL is not set.")

    resolve_ips = os.environ.get("RESOLVE_IPS", "false").strip().lower() == "true"

    # ------------------------------------------------------------------
    # 2. Download proxy link list
    # ------------------------------------------------------------------
    logger.info("Fetching proxy list from: %s", url)
    try:
        text = fetch_links(url)
    except (FetchError, ValueError) as exc:
        logger.error("Failed to fetch proxy list: %s", exc)
        raise

    logger.info("Downloaded %d bytes.", len(text))

    # ------------------------------------------------------------------
    # 3. Parse proxy links into sing-box outbound dicts
    # ------------------------------------------------------------------
    result = proxy_parser.parse_links(text, resolve_ips=resolve_ips)

    logger.info(
        "Parsed %d outbound(s). %d link(s) rejected.",
        len(result.outbounds),
        len(result.rejected),
    )

    if result.rejected:
        for link, reason in result.rejected:
            logger.warning("Rejected link [%s]: %s", reason, link)

    if not result.outbounds:
        raise ValueError("No outbounds were parsed — cannot assemble a useful config.")

    # ------------------------------------------------------------------
    # 4. Assemble the complete sing-box config
    # ------------------------------------------------------------------
    config = assemble_config(result.outbounds, resolve_ips=resolve_ips)
    config_bytes = json.dumps(config, indent=2, ensure_ascii=False).encode("utf-8")

    logger.info("Config assembled successfully (%d bytes).", len(config_bytes))

    # ------------------------------------------------------------------
    # 5. Compress
    # ------------------------------------------------------------------
    config_gz = gzip.compress(config_bytes)
    config_gz_b64 = base64.b64encode(config_gz).decode("ascii")

    logger.info(
        "Config compressed: %d bytes -> %d bytes (%.1f%% reduction).",
        len(config_bytes),
        len(config_gz),
        100 * (1 - len(config_gz) / len(config_bytes)),
    )

    # ------------------------------------------------------------------
    # 6. Optionally upload to S3
    # ------------------------------------------------------------------
    bucket = os.environ.get("OUTPUT_S3_BUCKET", "").strip()
    if bucket:
        key = os.environ.get("OUTPUT_S3_KEY", "config.json.gz").strip()
        s3 = boto3.client("s3")
        s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=config_gz,
            ContentType="application/gzip",
        )
        logger.info("Config uploaded to s3://%s/%s", bucket, key)
    
    # ------------------------------------------------------------------
    # 7. Route 53 cross-account TXT record write
    # ------------------------------------------------------------------
    role_arn           = os.environ.get("ROUTE53_CROSS_ACCOUNT_ROLE_ARN", "").strip()
    hosted_zone_id     = os.environ.get("ROUTE53_HOSTED_ZONE_ID", "").strip()
    hostname           = os.environ.get("ROUTE53_HOSTNAME", "").strip()
    shared_secret_hex  = os.environ.get("SHARED_SECRET_HEX", "").strip() or None
    env                = os.environ.get("ENV", "prod").strip()

    if not role_arn:
        logger.warning("ROUTE53_CROSS_ACCOUNT_ROLE_ARN not set; skipping Route 53 write.")
        dns_state = "skipped"
    elif not hosted_zone_id:
        logger.warning("ROUTE53_HOSTED_ZONE_ID not set; skipping Route 53 write.")
        dns_state = "skipped"
    elif not hostname:
        logger.warning("ROUTE53_HOSTNAME not set; skipping Route 53 write.")
        dns_state = "skipped"
    else:
        dns_state = dns_writer.write_bytes(
            payload=config_gz,
            role_arn=role_arn,
            hostname=hostname,
            hosted_zone_id=hosted_zone_id,
            shared_secret_hex=shared_secret_hex,
            env=env,
        )
        logger.info("Route 53 write result: %s", dns_state)

    # ------------------------------------------------------------------
    # 8. Return result summary
    # ------------------------------------------------------------------
    return {
        "status":          "ok",
        "outbounds_count": len(result.outbounds),
        "rejected_count":  len(result.rejected),
        "dns_state":       dns_state,   # "skipped" | "ok" | "failed_at_init" | "failed_at_delete" | "failed_at_insert"
        # Compressed and base64-encoded so the JSON response stays valid.
        # Decode: gzip.decompress(base64.b64decode(payload["config_gz_b64"]))
        "config_gz_b64":   config_gz_b64,
    }