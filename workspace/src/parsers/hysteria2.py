"""
Hysteria2 URI parser → sing-box outbound dict.

Scheme variants: hysteria2:// and hy2:// (both are canonical).
URI format: hysteria2://password@host:port?params#remark

Key parameters:
  sni            — TLS SNI (overrides hostname)
  insecure       — skip TLS verification ("1" = true)
  obfs           — obfuscation type ("salamander" is the only current value)
  obfs-password  — obfuscation password (required when obfs is set)
  up / down      — bandwidth limits (e.g. "100 Mbps") — informational, may be
                   omitted from the sing-box outbound or placed in a nested dict;
                   TODO (Phase 1): confirm if sing-box's Hysteria2 outbound
                   accepts up/down fields and their exact key names.

References:
  refs/sing-box-subscribe/parsers/hysteria2.py
  refs/serenity/subscription/*.go   — obfs block structure, bandwidth keys
  refs/singbox2proxy/               — hy2:// alias handling
"""

from __future__ import annotations
import logging
import urllib.parse
from typing import Optional

logger = logging.getLogger(__name__)


def parse(uri: str) -> Optional[dict]:
    try:
        return _parse_inner(uri)
    except Exception as e:
        logger.warning(f"hysteria2 parse failed for {uri[:80]!r}: {e}")
        return None


def _parse_inner(uri: str) -> dict:
    parsed = urllib.parse.urlparse(uri)
    params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

    def p(key: str, default: str = "") -> str:
        return params.get(key, [default])[0]

    host     = parsed.hostname or ""
    port     = parsed.port or 443
    password = urllib.parse.unquote(parsed.username or "")
    tag      = urllib.parse.unquote(parsed.fragment) if parsed.fragment else host

    sni      = p("sni") or host
    insecure = p("insecure") == "1" or p("allowInsecure") == "1"
    obfs     = p("obfs")
    obfs_pw  = p("obfs-password")

    tls: dict = {"enabled": True, "server_name": sni}
    if insecure:
        tls["insecure"] = True

    outbound: dict = {
        "type":        "hysteria2",
        "tag":         tag,
        "server":      host,
        "server_port": port,
        "password":    password,
        "tls":         tls,
    }

    if obfs:
        # TODO (Phase 1): verify obfs block structure in serenity's Go source.
        # Expected sing-box form: {"type": "salamander", "password": "..."}
        # Some sources use a flat "obfs" string field — confirm which is correct.
        outbound["obfs"] = {
            "type":     obfs,
            "password": obfs_pw,
        }

    # Bandwidth parameters — omit if absent; presence is optional.
    # TODO (Phase 1): verify key names ("up_mbps"/"down_mbps" vs "up"/"down")
    # and whether the values are integers or strings in the sing-box schema.
    up   = p("up")
    down = p("down")
    if up:
        outbound["up_mbps"]   = _parse_bandwidth(up)
    if down:
        outbound["down_mbps"] = _parse_bandwidth(down)

    return outbound


def _parse_bandwidth(value: str) -> int:
    """
    Parse a bandwidth string like "100 Mbps" or "100" into an integer (Mbps).
    Hysteria2 URIs typically express bandwidth in Mbps.
    """
    try:
        return int(value.split()[0])
    except (ValueError, IndexError):
        return 0
