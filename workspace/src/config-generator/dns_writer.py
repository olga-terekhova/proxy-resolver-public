"""
dns_writer.py

Cross-account TXT record writer for Route 53.

A single ASCII message is distributed across multiple TXT records named
txt_{env_literal}_0.<hostname>, txt_{env_literal}_1.<hostname>, ..., one record per
outer chunk. env_literal is "d" (dev), "s" (stg), or "p" (prod), keeping each
environment's records isolated in the shared hosted zone.
Consumers query each record by name as a separate DNS lookup and
concatenate the chunks in index order.

Single responsibility: TXT record management for a single hosted zone in a
target AWS account, accessed via STS AssumeRole. The module owns the
naming convention (txt_{env_literal}_N), two-tier chunking (outer chunks per record,
inner sub-strings within each record's value), and the
list-then-delete-then-insert flow. The caller supplies validated,
non-empty inputs.

Operational outcomes are logged (CloudWatch when running in Lambda) and
returned as a quad-state string so the caller can include them in its
response payload without parsing logs.

Programmatic usage:
    import dns_writer

    # base64 string input
    state = dns_writer.write_message(
        message="aGVsbG8gd29ybGQ=",
        role_arn="arn:aws:iam::222222222222:role/route53-writer",
        hostname="proxy.example.com",
        hosted_zone_id="Z1234567890ABC",
    )

    # raw bytes input
    state = dns_writer.write_bytes(
        payload=b"hello world",
        role_arn="arn:aws:iam::222222222222:role/route53-writer",
        hostname="proxy.example.com",
        hosted_zone_id="Z1234567890ABC",
    )

    # state in {"ok", "failed_at_init", "failed_at_delete", "failed_at_insert"}
"""

import base64
import logging
import math
import re
from typing import Any, Literal

import boto3

import encryption


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Route 53 API character budget per TXT record (the single tunable).
# 1174 sits in zone n=5 (1034-1291). EncChnkLen=1160 is divisible by 4 so no
# base64 budget is wasted. WireResponseSize: 1223 bytes (DnsPacketOvh=58,
# 3-label QNAME e.g. txt_d_0.example.com) or 1231 bytes (DnsPacketOvh=66,
# 4-label QNAME e.g. txt_p_0.proxy.example.com). Assumes the hostname has
# at most 3 dot-separated components; see PROJECT.md "DNS chunk size".
_OUTER_CHUNK_BYTES = 1174

# Number of 255-byte DNS character-strings per chunk and the Route 53 API
# quote/space overhead they introduce. Both are derived from _OUTER_CHUNK_BYTES.
_DNS_SUB_NUM = (_OUTER_CHUNK_BYTES - 2) // 258 + 1   # number of substrings
_DNS_OVH     = 3 * (_DNS_SUB_NUM - 1) + 2             # chars spent on quotes+spaces

# Bytes of actual base64 content per chunk after removing API formatting overhead.
_ROUTE53_CONTENT_BYTES = _OUTER_CHUNK_BYTES - _DNS_OVH

# 12-byte nonce + 16-byte Poly1305 tag; outer ChaCha20 mask is length-preserving.
_ENCRYPTION_OVERHEAD_BYTES = 28

# Maximum plaintext bytes per chunk: largest multiple-of-3 ciphertext that fits
# the base64 budget, minus encryption overhead. Satisfies (P+28) % 3 == 0 by
# construction (3 * floor(x/4) is always divisible by 3).
_PLAINTEXT_CHUNK_BYTES = 3 * (_ROUTE53_CONTENT_BYTES // 4) - _ENCRYPTION_OVERHEAD_BYTES

# DNS protocol limit on each <character-string> within a TXT record value.
# Each outer chunk is split into sub-strings of this size and joined as
# "sub1" "sub2" ... "subN" in the API payload.
_INNER_SUBSTRING_BYTES = 255

# TTL for the TXT records, in seconds. Short TTL keeps stale-message
# windows brief if the message is rewritten.
_RECORD_TTL = 60

_SESSION_NAME = "dns-writer"

_ENV_LITERALS: dict[str, str] = {"dev": "d", "stg": "s", "prod": "p"}


def _env_literal(env: str) -> str:
    key = env.strip().lower()
    if key not in _ENV_LITERALS:
        raise ValueError(f"Unknown ENV value {env!r}; expected one of: dev, stg, prod")
    return _ENV_LITERALS[key]


WriteState = Literal[
    "ok", "failed_at_init", "failed_at_delete", "failed_at_insert"
]


# ---------------------------------------------------------------------------
# Public functions
# ---------------------------------------------------------------------------

def write_message(
    message: str,
    role_arn: str,
    hostname: str,
    hosted_zone_id: str,
    shared_secret_hex: str | None = None,
    env: str = "prod",
) -> WriteState:
    """
    Publish *message* (a base64 string) into Route 53 as a set of TXT records.

    Empty *message* triggers clear-only behavior: existing txt_* records are
    deleted and no new records are written.

    Parameters
    ----------
    message:
        Base64-encoded payload to publish. Empty string means "clear all
        txt_*.<hostname> records; write nothing."
    role_arn:
        ARN of the IAM role to assume in the target account. Must be
        non-empty (caller validates).
    hostname:
        DNS hostname under which the chunked records live. Records are
        named txt_{env_literal}_0.<hostname>, txt_{env_literal}_1.<hostname>, ...
        Must be non-empty.
    hosted_zone_id:
        Route 53 hosted zone ID in the target account. Must be non-empty.
    shared_secret_hex:
        Hex-encoded shared secret for two-layer AEAD encryption. When None,
        the message is written as plain base64.
    env:
        Deployment environment: "dev", "stg", or "prod" (case-insensitive).
        Controls the env_literal prefix in record names (d/s/p).

    Returns
    -------
    One of:
      "ok"               - all phases succeeded.
      "failed_at_init"   - STS AssumeRole or Route 53 client construction
                           failed; zone unchanged.
      "failed_at_delete" - list or DELETE batch failed; zone unchanged.
      "failed_at_insert" - DELETE succeeded but UPSERT failed; zone is
                           empty of txt_* records.
    """
    literal = _env_literal(env)
    if not message:
        chunks: list[str] = []
    elif shared_secret_hex is not None:
        inner_key, outer_key = encryption.derive_keys(bytes.fromhex(shared_secret_hex))
        chunks = _chunk_and_encrypt(base64.b64decode(message), inner_key, outer_key)
    else:
        chunks = _chunk_message(message)
    return _write_chunks_to_route53(chunks, role_arn, hostname, hosted_zone_id, literal)


def write_bytes(
    payload: bytes,
    role_arn: str,
    hostname: str,
    hosted_zone_id: str,
    shared_secret_hex: str | None = None,
    env: str = "prod",
) -> WriteState:
    """
    Publish *payload* (raw bytes) into Route 53 as a set of TXT records.

    Empty *payload* triggers clear-only behavior: existing txt_* records are
    deleted and no new records are written.

    Parameters
    ----------
    payload:
        Raw bytes to publish. Empty bytes means "clear all txt_{env_literal}_*.<hostname>
        records; write nothing."
    role_arn:
        ARN of the IAM role to assume in the target account. Must be
        non-empty (caller validates).
    hostname:
        DNS hostname under which the chunked records live. Records are
        named txt_{env_literal}_0.<hostname>, txt_{env_literal}_1.<hostname>, ...
        Must be non-empty.
    hosted_zone_id:
        Route 53 hosted zone ID in the target account. Must be non-empty.
    shared_secret_hex:
        Hex-encoded shared secret for two-layer AEAD encryption. When None,
        the payload is base64-encoded and written as plain text.
    env:
        Deployment environment: "dev", "stg", or "prod" (case-insensitive).
        Controls the env_literal prefix in record names (d/s/p).

    Returns
    -------
    One of:
      "ok"               - all phases succeeded.
      "failed_at_init"   - STS AssumeRole or Route 53 client construction
                           failed; zone unchanged.
      "failed_at_delete" - list or DELETE batch failed; zone unchanged.
      "failed_at_insert" - DELETE succeeded but UPSERT failed; zone is
                           empty of txt_* records.
    """
    literal = _env_literal(env)
    if not payload:
        chunks: list[str] = []
    elif shared_secret_hex is not None:
        inner_key, outer_key = encryption.derive_keys(bytes.fromhex(shared_secret_hex))
        chunks = _chunk_and_encrypt(payload, inner_key, outer_key)
    else:
        chunks = _chunk_message(base64.b64encode(payload).decode("ascii"))
    return _write_chunks_to_route53(chunks, role_arn, hostname, hosted_zone_id, literal)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _write_chunks_to_route53(
    chunks: list[str],
    role_arn: str,
    hostname: str,
    hosted_zone_id: str,
    env_literal: str,
) -> WriteState:
    """
    Assume *role_arn*, then list-delete-upsert txt_{env_literal}_*.<hostname> records.

    chunks=[] means delete existing records only (clear-only behavior).
    """
    route53 = _assume_role_and_build_client(role_arn)
    if route53 is None:
        return "failed_at_init"

    try:
        existing = _list_existing_txt_records(route53, hosted_zone_id, hostname, env_literal)
    except Exception as exc:
        logger.error(
            "Failed to list txt_%s_*.%s records in zone %s: %s",
            env_literal, hostname, hosted_zone_id, exc, exc_info=True,
        )
        return "failed_at_delete"

    logger.info(
        "Found %d existing txt_%s_*.%s record(s) in zone %s.",
        len(existing), env_literal, hostname, hosted_zone_id,
    )

    if existing:
        try:
            route53.change_resource_record_sets(
                HostedZoneId=hosted_zone_id,
                ChangeBatch={
                    "Comment": "dns_writer: clearing previous txt_* records",
                    "Changes": _build_delete_changes(existing),
                },
            )
        except Exception as exc:
            logger.error(
                "Failed to delete txt_%s_*.%s records in zone %s: %s",
                env_literal, hostname, hosted_zone_id, exc, exc_info=True,
            )
            return "failed_at_delete"
        logger.info(
            "Deleted %d txt_%s_*.%s record(s) in zone %s.",
            len(existing), env_literal, hostname, hosted_zone_id,
        )

    if not chunks:
        return "ok"

    try:
        route53.change_resource_record_sets(
            HostedZoneId=hosted_zone_id,
            ChangeBatch={
                "Comment": "dns_writer: writing new txt_* records",
                "Changes": _build_upsert_changes(chunks, hostname, env_literal),
            },
        )
    except Exception as exc:
        logger.error(
            "Failed to upsert txt_%s_*.%s records in zone %s: %s",
            env_literal, hostname, hosted_zone_id, exc, exc_info=True,
        )
        return "failed_at_insert"

    logger.info(
        "Upserted %d txt_%s_*.%s record(s) in zone %s.",
        len(chunks), env_literal, hostname, hosted_zone_id,
    )
    return "ok"


def _assume_role_and_build_client(role_arn: str) -> Any | None:
    """
    Assume *role_arn* via STS and build a Route 53 client with the
    returned credentials. Returns None and logs on failure.
    """
    try:
        sts = boto3.client("sts")
        assumed = sts.assume_role(
            RoleArn=role_arn,
            RoleSessionName=_SESSION_NAME,
        )
    except Exception as exc:
        logger.error(
            "Failed to assume role %s: %s", role_arn, exc, exc_info=True,
        )
        return None

    creds = assumed["Credentials"]
    user = assumed["AssumedRoleUser"]
    logger.info(
        "Assumed role OK: arn=%s id=%s expires=%s",
        user["Arn"], user["AssumedRoleId"], creds["Expiration"].isoformat(),
    )

    try:
        return boto3.client(
            "route53",
            aws_access_key_id=creds["AccessKeyId"],
            aws_secret_access_key=creds["SecretAccessKey"],
            aws_session_token=creds["SessionToken"],
        )
    except Exception as exc:
        logger.error(
            "Failed to construct Route 53 client: %s", exc, exc_info=True,
        )
        return None


def _list_existing_txt_records(
    client: Any,
    hosted_zone_id: str,
    hostname: str,
    env_literal: str,
) -> list[dict]:
    """
    Page through the hosted zone and return every TXT record whose name
    matches `txt_{env_literal}_<digits>.<hostname>`. Route 53 returns names
    in canonical FQDN form (with a trailing dot); the matcher tolerates that.
    Only the current environment's records are returned; other envs are ignored.
    """
    matched: list[dict] = []
    kwargs: dict = {"HostedZoneId": hosted_zone_id}
    while True:
        response = client.list_resource_record_sets(**kwargs)
        for record in response["ResourceRecordSets"]:
            if record["Type"] != "TXT":
                continue
            if _is_managed_record_name(record["Name"], hostname, env_literal):
                matched.append(record)
        if not response.get("IsTruncated"):
            break
        kwargs = {
            "HostedZoneId": hosted_zone_id,
            "StartRecordName": response["NextRecordName"],
            "StartRecordType": response["NextRecordType"],
        }
        if "NextRecordIdentifier" in response:
            kwargs["StartRecordIdentifier"] = response["NextRecordIdentifier"]
    return matched


def _is_managed_record_name(name: str, hostname: str, env_literal: str) -> bool:
    """
    True if *name* has the form `txt_{env_literal}_<digits>.<hostname>` (with
    optional trailing dot; Route 53 returns FQDN form). Only matches the given
    environment so records from other envs are never touched.
    """
    bare_name = name.rstrip(".")
    bare_host = hostname.rstrip(".")
    suffix = "." + bare_host
    if not bare_name.endswith(suffix):
        return False
    label = bare_name[: -len(suffix)]
    return bool(re.fullmatch(rf"txt_{re.escape(env_literal)}_\d+", label))


def _chunk_and_encrypt(
    payload: bytes,
    inner_key: bytes,
    outer_key: bytes,
) -> list[str]:
    """
    Encrypt *payload* bytes into base64-encoded DNS chunks.

    Prepends a 1-byte header carrying the total chunk count (so the
    consumer can read it from chunk 0 without out-of-band information),
    splits into _PLAINTEXT_CHUNK_BYTES pieces, encrypts each with the
    pre-derived keys, and returns base64-encoded ciphertext strings
    ready for _format_txt_value.
    """
    chunk_count = math.ceil((len(payload) + 1) / _PLAINTEXT_CHUNK_BYTES)
    header_payload = bytes([chunk_count]) + payload

    result = []
    for i in range(0, len(header_payload), _PLAINTEXT_CHUNK_BYTES):
        chunk = header_payload[i : i + _PLAINTEXT_CHUNK_BYTES]
        # Use pre-derived keys to avoid re-running HKDF for each chunk.
        inner_blob = encryption._inner_encrypt(inner_key, chunk, b"")
        ciphertext = encryption._outer_mask(outer_key, inner_blob)
        result.append(base64.b64encode(ciphertext).decode("ascii"))
    return result


def _chunk_message(message: str) -> list[str]:
    """
    Split *message* into outer chunks of at most _OUTER_CHUNK_BYTES.

    The input is hard-ASCII (per the public contract) so byte length
    and string length are equal -- naive string slicing is byte-correct.
    """
    return [
        message[i : i + _OUTER_CHUNK_BYTES]
        for i in range(0, len(message), _OUTER_CHUNK_BYTES)
    ]


def _format_txt_value(chunk: str) -> str:
    """
    Format an outer chunk as a Route 53 TXT record Value field.

    Route 53 expects TXT values expressed as one or more
    <character-string>s, each up to 255 bytes, wrapped in literal
    double quotes. A resolver concatenates the sub-strings when the
    record is queried, so the on-wire DNS reply contains the original
    chunk content with no quotes or separators.

    Format: "sub1" "sub2" ... "subN"
    """
    parts = [
        chunk[i : i + _INNER_SUBSTRING_BYTES]
        for i in range(0, len(chunk), _INNER_SUBSTRING_BYTES)
    ]
    return " ".join(f'"{p}"' for p in parts)


def _build_delete_changes(existing: list[dict]) -> list[dict]:
    """
    One DELETE change per existing record. Route 53 DELETE requires the
    ResourceRecordSet to match the live record exactly on
    Name/Type/TTL/Values, so each record dict from
    list_resource_record_sets is reused unchanged.
    """
    return [
        {"Action": "DELETE", "ResourceRecordSet": record}
        for record in existing
    ]


def _build_upsert_changes(chunks: list[str], hostname: str, env_literal: str) -> list[dict]:
    """
    One UPSERT change per chunk, named by position:
    txt_{env_literal}_0.<hostname>, txt_{env_literal}_1.<hostname>, ...
    """
    return [
        {
            "Action": "UPSERT",
            "ResourceRecordSet": {
                "Name": f"txt_{env_literal}_{i}.{hostname}",
                "Type": "TXT",
                "TTL": _RECORD_TTL,
                "ResourceRecords": [{"Value": _format_txt_value(chunk)}],
            },
        }
        for i, chunk in enumerate(chunks)
    ]
