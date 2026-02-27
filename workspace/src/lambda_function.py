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
  OUTPUT_S3_BUCKET S3 bucket name to upload the assembled config.json to.
  OUTPUT_S3_KEY    S3 object key (default: "config.json").
"""

import json
import logging
import os

from config_assembler import assemble_config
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
    config_json = json.dumps(config, indent=2, ensure_ascii=False)

    logger.info("Config assembled successfully (%d bytes).", len(config_json))

    # ------------------------------------------------------------------
    # 5. Optionally upload to S3
    # ------------------------------------------------------------------
    bucket = os.environ.get("OUTPUT_S3_BUCKET", "").strip()
    if bucket:
        import boto3  # only imported when S3 upload is requested
        key = os.environ.get("OUTPUT_S3_KEY", "config.json").strip()
        s3 = boto3.client("s3")
        s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=config_json.encode("utf-8"),
            ContentType="application/json",
        )
        logger.info("Config uploaded to s3://%s/%s", bucket, key)

    # ------------------------------------------------------------------
    # 6. Return result summary
    # ------------------------------------------------------------------
    return {
        "status":          "ok",
        "outbounds_count": len(result.outbounds),
        "rejected_count":  len(result.rejected),
        "config":          config,       # full config dict in the response
    }
