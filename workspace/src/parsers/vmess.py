"""
VMess URI parser → sing-box outbound dict.

URI format: vmess://BASE64(JSON)
The JSON payload is a v2rayN-format object — fields vary by client but the
core fields (v, ps, add, port, id, aid, net, type, host, path, tls) are stable.

References to consult during Phase 1:
  refs/sing-box-subscribe/parsers/vmess.py  — field extraction approach
  refs/serenity/subscription/*.go           — authoritative sing-box output structure
  refs/singbox2proxy/singbox2proxy/*.py     — base64 padding edge cases
"""

from __future__ import annotations
import base64
import json
import logging
import urllib.parse
from typing import Optional

logger = logging.getLogger(__name__)


def parse(uri: str) -> Optional[dict]:
    try:
        return _parse_inner(uri)
    except Exception as e:
        logger.warning(f"vmess parse failed for {uri[:80]!r}: {e}")
        return None


def _parse_inner(uri: str) -> dict:
    # Strip scheme
    b64 = uri[len("vmess://"):]

    # Some clients append the remark outside the base64 block: vmess://BASE64#remark
    # Split on # before decoding, not after — the JSON may theoretically contain #
    # (unlikely but seen in the wild). Check refs/singbox2proxy for their approach.
    if "#" in b64:
        b64, _remark = b64.rsplit("#", 1)
    else:
        _remark = ""

    raw = _decode_b64(b64)
    v = json.loads(raw)

    # TODO (Phase 1): verify all field names against serenity's Go struct
    # and refs/sing-box-subscribe/parsers/vmess.py output dict.
    # Fields to confirm: "net" values (ws/grpc/h2/tcp/kcp/quic),
    # "type" (obfs type — usually "none"), "tls" ("tls"/""/"xtls"),
    # "sni" (may appear as "sni" or inside "host" depending on client).

    tag = _remark or v.get("ps", "") or v.get("add", "unknown")
    host = v.get("add", "")
    port = int(v.get("port", 443))
    uuid = v.get("id", "")
    alter_id = int(v.get("aid", 0))
    security = v.get("scy", "auto")   # cipher — "auto", "aes-128-gcm", "chacha20-poly1305"
    network = v.get("net", "tcp")
    tls_flag = v.get("tls", "")
    sni = v.get("sni", "") or v.get("host", "")

    outbound: dict = {
        "type": "vmess",
        "tag": tag,
        "server": host,
        "server_port": port,
        "uuid": uuid,
        "alter_id": alter_id,
        "security": security,
    }

    # TLS
    if tls_flag in ("tls", "xtls"):
        outbound["tls"] = {
            "enabled": True,
            "server_name": sni or host,
        }

    # Transport
    transport = _build_transport(v, network)
    if transport:
        outbound["transport"] = transport

    return outbound


def _build_transport(v: dict, network: str) -> Optional[dict]:
    # TODO (Phase 1): cross-check each branch with serenity's Go transport builder.
    if network == "ws":
        return {
            "type": "ws",
            "path": v.get("path", "/"),
            "headers": {"Host": v.get("host", "")},
        }
    if network == "grpc":
        return {
            "type": "grpc",
            "service_name": v.get("path", ""),
        }
    if network in ("h2", "http"):
        return {
            "type": "http",
            "host": [v.get("host", "")],
            "path": v.get("path", "/"),
        }
    # tcp, kcp, quic — no transport block in sing-box
    return None


def _decode_b64(b64: str) -> bytes:
    """Decode a base64 string that may be URL-safe or standard, with or without padding."""
    b64 = b64.strip().replace("-", "+").replace("_", "/")
    missing = len(b64) % 4
    if missing:
        b64 += "=" * (4 - missing)
    return base64.b64decode(b64)
