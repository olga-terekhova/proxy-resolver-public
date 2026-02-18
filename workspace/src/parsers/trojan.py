"""
Trojan URI parser → sing-box outbound dict.

URI format: trojan://password@host:port?params#remark
TLS is always enabled for Trojan. Key params: sni, allowInsecure, alpn, type (transport).

References:
  refs/sing-box-subscribe/parsers/trojan.py
  refs/serenity/subscription/*.go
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
        logger.warning(f"trojan parse failed for {uri[:80]!r}: {e}")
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

    sni      = p("sni") or p("peer") or host
    insecure = p("allowInsecure") == "1" or p("insecure") == "1"
    alpn     = p("alpn")
    network  = p("type", "tcp")

    tls: dict = {"enabled": True, "server_name": sni}
    if insecure:
        tls["insecure"] = True
    if alpn:
        tls["alpn"] = [a.strip() for a in alpn.split(",")]

    outbound: dict = {
        "type":        "trojan",
        "tag":         tag,
        "server":      host,
        "server_port": port,
        "password":    password,
        "tls":         tls,
    }

    # Transport (Trojan can be tunnelled over ws or grpc)
    if network == "ws":
        outbound["transport"] = {"type": "ws", "path": p("path", "/")}
        if p("host"):
            outbound["transport"]["headers"] = {"Host": p("host")}
    elif network == "grpc":
        outbound["transport"] = {"type": "grpc", "service_name": p("serviceName")}

    return outbound
