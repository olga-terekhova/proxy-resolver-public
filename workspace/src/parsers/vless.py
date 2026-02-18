"""
VLESS URI parser → sing-box outbound dict.

URI format: vless://UUID@host:port?params#remark
Key parameters: encryption, flow, type (transport), security, sni,
                pbk (Reality public key), sid (Reality short ID),
                spx (Reality spider X), alpn, fp (fingerprint)

References:
  refs/sing-box-subscribe/parsers/vless.py
  refs/serenity/subscription/*.go   — especially Reality TLS construction
  refs/singbox2proxy/              — flow parameter variants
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
        logger.warning(f"vless parse failed for {uri[:80]!r}: {e}")
        return None


def _parse_inner(uri: str) -> dict:
    parsed = urllib.parse.urlparse(uri)
    params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

    def p(key: str, default: str = "") -> str:
        return params.get(key, [default])[0]

    host = parsed.hostname or ""
    port = parsed.port or 443
    uuid = parsed.username or ""
    tag  = urllib.parse.unquote(parsed.fragment) if parsed.fragment else host

    network  = p("type", "tcp")
    security = p("security", "none")  # "none" | "tls" | "reality"
    sni      = p("sni") or p("host") or host
    flow     = p("flow")              # "" | "xtls-rprx-vision"
    alpn     = p("alpn")
    insecure = p("allowInsecure") == "1" or p("insecure") == "1"

    outbound: dict = {
        "type": "vless",
        "tag":  tag,
        "server":      host,
        "server_port": port,
        "uuid": uuid,
    }

    if flow:
        outbound["flow"] = flow

    # TLS / Reality
    if security in ("tls", "reality"):
        tls: dict = {"enabled": True, "server_name": sni}
        if insecure:
            tls["insecure"] = True
        if alpn:
            tls["alpn"] = [a.strip() for a in alpn.split(",")]
        if security == "reality":
            tls["reality"] = {
                "enabled":    True,
                "public_key": p("pbk"),
                "short_id":   p("sid"),
            }
            # TODO (Phase 1): confirm whether spx (spider X) belongs in reality
            # block or is a separate tls field — check serenity's Go source.
            spx = p("spx")
            if spx:
                tls["reality"]["short_id"] = p("sid")  # placeholder
        outbound["tls"] = tls

    transport = _build_transport(params, network, p)
    if transport:
        outbound["transport"] = transport

    return outbound


def _build_transport(params, network: str, p) -> Optional[dict]:
    # TODO (Phase 1): verify field names against serenity. Pay attention to
    # whether "headers" in ws transport uses a dict or a list of {name, value}.
    if network == "ws":
        t: dict = {"type": "ws", "path": p("path", "/")}
        host_header = p("host")
        if host_header:
            t["headers"] = {"Host": host_header}
        return t
    if network == "grpc":
        return {"type": "grpc", "service_name": p("serviceName")}
    if network in ("h2", "http"):
        return {"type": "http", "path": p("path", "/"), "host": [p("host")]}
    return None
