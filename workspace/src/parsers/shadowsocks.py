"""
Shadowsocks URI parser → sing-box outbound dict.

Two URI encoding variants exist in the wild:

  Modern (SIP002):
    ss://BASE64(method:password)@host:port?plugin=...#remark
    The userinfo is base64(method:password); host and port are plaintext.

  Legacy (original):
    ss://BASE64(method:password@host:port)#remark
    The entire netloc is base64-encoded; there is no @-split in the decoded URL.

Plugin parameter (v2ray-plugin, obfs-local):
    ?plugin=v2ray-plugin;tls;host=example.com;path=/ws
    Split on first ";" to separate plugin name from plugin_opts.

References:
  refs/sing-box-subscribe/parsers/ss.py (or shadowsocks.py — check after ls)
  refs/serenity/subscription/*.go       — plugin field names
  refs/singbox2proxy/                   — legacy URI form handling
"""

from __future__ import annotations
import base64
import logging
import urllib.parse
from typing import Optional, Tuple

logger = logging.getLogger(__name__)


def parse(uri: str) -> Optional[dict]:
    try:
        return _parse_inner(uri)
    except Exception as e:
        logger.warning(f"shadowsocks parse failed for {uri[:80]!r}: {e}")
        return None


def _parse_inner(uri: str) -> dict:
    # Strip scheme
    body = uri[len("ss://"):]

    # Extract fragment (remark) before any parsing
    tag = ""
    if "#" in body:
        body, raw_tag = body.rsplit("#", 1)
        tag = urllib.parse.unquote(raw_tag)

    # Determine URI form: modern (@-split) vs legacy (no @ in body)
    if "@" in body:
        outbound = _parse_modern(body)
    else:
        outbound = _parse_legacy(body)

    if tag:
        outbound["tag"] = tag
    elif "tag" not in outbound:
        outbound["tag"] = outbound.get("server", "shadowsocks")

    return outbound


def _parse_modern(body: str) -> dict:
    """Modern SIP002 form: BASE64(method:password)@host:port?plugin=..."""
    parsed = urllib.parse.urlparse(f"ss://{body}")
    params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

    method, password = _decode_userinfo(parsed.username or "")
    host = parsed.hostname or ""
    port = parsed.port or 8388

    outbound: dict = {
        "type":        "shadowsocks",
        "tag":         host,
        "server":      host,
        "server_port": port,
        "method":      method,
        "password":    password,
    }

    plugin_param = params.get("plugin", [None])[0]
    if plugin_param:
        plugin_name, plugin_opts = _split_plugin(plugin_param)
        outbound["plugin"]      = plugin_name
        outbound["plugin_opts"] = plugin_opts

    return outbound


def _parse_legacy(body: str) -> dict:
    """Legacy form: BASE64(method:password@host:port)"""
    decoded = _b64decode(body).decode("utf-8")
    # decoded = "method:password@host:port"
    userinfo, hostport = decoded.rsplit("@", 1)
    method, password = userinfo.split(":", 1)
    if ":" in hostport:
        host, port_str = hostport.rsplit(":", 1)
        port = int(port_str)
    else:
        host = hostport
        port = 8388

    return {
        "type":        "shadowsocks",
        "tag":         host,
        "server":      host,
        "server_port": port,
        "method":      method,
        "password":    password,
    }


def _decode_userinfo(userinfo: str) -> Tuple[str, str]:
    """
    Decode the userinfo field, which is base64(method:password) in SIP002.
    Some clients omit the base64 encoding; handle both.
    """
    if ":" in userinfo:
        # Already plain text (method:password without base64)
        method, password = userinfo.split(":", 1)
        return method, urllib.parse.unquote(password)
    try:
        decoded = _b64decode(userinfo).decode("utf-8")
        method, password = decoded.split(":", 1)
        return method, password
    except Exception:
        # Fall back to treating the whole thing as method with empty password
        return userinfo, ""


def _split_plugin(plugin_param: str) -> Tuple[str, str]:
    """
    Split "v2ray-plugin;tls;host=example.com;path=/ws"
    into ("v2ray-plugin", "tls;host=example.com;path=/ws").

    TODO (Phase 1): verify the separator and format against serenity's Go source.
    sing-box may expect plugin_opts as a single semicolon-joined string or as
    key=value pairs — check the Shadowsocks outbound schema.
    """
    parts = plugin_param.split(";", 1)
    plugin_name = parts[0].strip()
    plugin_opts = parts[1].strip() if len(parts) > 1 else ""
    return plugin_name, plugin_opts


def _b64decode(s: str) -> bytes:
    s = s.strip().replace("-", "+").replace("_", "/")
    missing = len(s) % 4
    if missing:
        s += "=" * (4 - missing)
    return base64.b64decode(s)
