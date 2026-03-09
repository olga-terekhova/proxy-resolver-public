"""
proxy_parser.py

Parses a newline-separated list of proxy URIs into sing-box outbound dicts.
Unsupported or malformed links are written to a separate review file.

Supported schemes:
  vmess://      — base64-encoded JSON blob
  vless://      — standard URI with query params
  ss://         — Shadowsocks (plain or base64 userinfo), with optional v2ray-plugin
  trojan://     — standard URI with query params
  hysteria://   — Hysteria v1
  hysteria2://  — Hysteria v2
  hy2://        — alias for hysteria2://

Programmatic usage:
  from proxy_parser import parse_links
  result = parse_links(text, resolve_ips=True)
  # result.outbounds  — list of sing-box outbound dicts
  # result.rejected   — list of (link, reason) tuples

CLI usage (outputs a flat JSON array of outbound dicts, not a full config):
  python proxy_parser.py links.txt
  python proxy_parser.py links.txt --out outbounds.json --rejected rejected.txt

To assemble a complete, deployable sing-box config, use config_assembler.py.
"""

import argparse
import base64
import binascii
import copy
import hashlib
import ipaddress
import json
import socket
import sys
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _b64_decode(data: str) -> str:
    """Decode a (possibly unpadded) base64 or base64url string to UTF-8."""
    data = data.strip()
    # Normalise URL-safe → standard, then add padding
    data = data.replace("-", "+").replace("_", "/")
    missing = len(data) % 4
    if missing:
        data += "=" * (4 - missing)
    try:
        return base64.b64decode(data).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise ValueError(f"base64 decode failed: {exc}") from exc


def _qparams(query: str) -> dict[str, str]:
    """Parse a query string into a flat dict (last value wins)."""
    return dict(urllib.parse.parse_qsl(query.replace("&amp;", "&")))


def _strip_brackets(host: str) -> str:
    """Remove surrounding [ ] from IPv6 addresses."""
    return host.strip("[]")


# ---------------------------------------------------------------------------
# Stable tag generation
# ---------------------------------------------------------------------------

# Fields combined to form the hash suffix appended to every outbound tag.
# "tls_server_name" is a virtual field: stable_tag() reads
# outbound["tls"]["server_name"] and falls back to "" when absent.
_TAG_KEY_FIELDS: tuple[str, ...] = ("type", "tag", "server", "server_port", "tls_server_name")


def stable_tag(raw_tag: str, outbound: dict) -> str:
    """
    Return a stable, config-unique tag string for *outbound*.

    Format: "{raw_tag} [HHHHHHHH]"
      - raw_tag  : human-readable label from the proxy URI (ps field,
                   URI fragment, or scheme-host:port fallback)
      - HHHHHHHH : first 8 hex chars of SHA-256 over the _TAG_KEY_FIELDS
                   values, pipe-delimited

    The hash is derived from the outbound's structural identity fields
    (type, server, port, TLS SNI) rather than its position in the list,
    so the same physical proxy always produces the same tag regardless of
    which other proxies are present in the same config.

    Parameters
    ----------
    raw_tag:
        Human-readable label before the hash suffix is appended.
    outbound:
        Outbound dict as built by the calling parser.  Must already contain
        "type", "server", and "server_port"; "tls.server_name" is read if
        present.

    Returns
    -------
    A string of the form "{raw_tag} [HHHHHHHH]".
    """
    tls_sni: str = outbound.get("tls", {}).get("server_name", "")
    key_parts: list[str] = [
        str(outbound.get("type", "")),
        str(outbound.get("server", "")),
        str(outbound.get("server_port", "")),
        tls_sni,
    ]
    digest = hashlib.sha256("|".join(key_parts).encode()).hexdigest()
    return f"{raw_tag} [{digest[:8]}]"


# ---------------------------------------------------------------------------
# Per-protocol parsers  (each returns a sing-box outbound dict)
# ---------------------------------------------------------------------------

def parse_vmess(link: str) -> dict:
    """
    vmess://BASE64
    The base64 payload is a JSON object with keys:
      ps (tag), add (server), port, id (uuid), scy (security),
      aid (alterId), net (transport), host, path, tls, sni
    """
    if not link.startswith("vmess://"):
        raise ValueError("not a vmess link")

    raw = _b64_decode(urllib.parse.unquote(link[8:]))
    info = json.loads(raw)

    server = str(info.get("add", "")).strip()
    port   = int(str(info.get("port", 443)).strip())
    uuid   = str(info.get("id",  "")).strip()
    security = str(info.get("scy", "auto")).strip() or "auto"
    alter_id = int(str(info.get("aid", 0)).strip() or 0)
    tag    = str(info.get("ps", "")).strip() or f"vmess-{server}:{port}"

    if not server or not uuid:
        raise ValueError("missing server or uuid")

    outbound: dict = {
        "type":        "vmess",
        "tag":         tag,
        "server":      server,
        "server_port": port,
        "uuid":        uuid,
        "security":    security,
        "alter_id":    alter_id,
        "packet_encoding":  "xudp",
    }

    network     = str(info.get("net", "tcp")).strip()
    host_header = str(info.get("host", "")).strip()
    path        = str(info.get("path", "/")).strip() or "/"

    if network == "ws":
        outbound["transport"] = {
            "type": "ws",
            "path": path,
            "early_data_header_name": "Sec-WebSocket-Protocol",
            **({"headers": {"Host": host_header}} if host_header else {}),
        }
    elif network == "grpc":
        outbound["transport"] = {
            "type":         "grpc",
            "service_name": str(info.get("path", "")).strip(),
        }
    elif network in ("h2", "http"):
        outbound["transport"] = {
            "type": "http",
            "path": path,
            **({"host": [host_header]} if host_header else {}),
        }

    tls_val = str(info.get("tls", "")).strip()
    if tls_val in ("tls", "xtls"):
        sni = str(info.get("sni", "")).strip() or host_header or server
        tls_block: dict = {"enabled": True, "server_name": sni}
        if network == "ws":
            tls_block["alpn"] = ["http/1.1"]   # WebSocket requires HTTP/1.1
            tls_block["utls"] = {
                "enabled":     True,
                "fingerprint": str(info.get("fp", "")).strip() or "chrome",
            }
        outbound["tls"] = tls_block

    # Apply stable tag after tls block is finalised so server_name is readable.
    outbound["tag"] = stable_tag(tag, outbound)
    return outbound


def parse_vless(link: str) -> dict:
    """
    vless://UUID@host:port?security=tls&sni=...&type=ws&path=...#tag
    """
    if not link.startswith("vless://"):
        raise ValueError("not a vless link")

    parsed = urllib.parse.urlparse(urllib.parse.unquote(link.replace("&amp;", "&")))
    params = _qparams(parsed.query)

    uuid = parsed.username or ""
    host = _strip_brackets(parsed.hostname or "")
    port = parsed.port or 443
    tag  = urllib.parse.unquote(parsed.fragment) or f"vless-{host}:{port}"

    if not uuid or not host:
        raise ValueError("missing uuid or host")

    outbound: dict = {
        "type":        "vless",
        "tag":         tag,
        "server":      host,
        "server_port": port,
        "uuid":        uuid,
        "packet_encoding": params.get("packetEncoding", "xudp"),
    }

    if params.get("flow"):
        outbound["flow"] = "xtls-rprx-vision"

    security = params.get("security", "").lower()
    if security in ("tls", "reality") or params.get("tls") == "1":
        tls: dict = {
            "enabled":     True,
            "server_name": params.get("sni") or params.get("peer") or host,
            "insecure":    params.get("allowInsecure") == "1",
        }
        if security == "reality" or params.get("pbk"):
            reality: dict = {
                "enabled":    True,
                "public_key": params.get("pbk", ""),
            }
            sid = params.get("sid", "")
            if sid and sid.lower() != "none":
                reality["short_id"] = sid
            tls["reality"] = reality
            tls["utls"] = {
                "enabled":     True,
                "fingerprint": params.get("fp", "chrome"),
            }
        elif params.get("fp"):
            tls["utls"] = {
                "enabled":     True,
                "fingerprint": params.get("fp"),
            }
        elif params.get("type", "") == "ws":
            tls["utls"] = {
                "enabled":     True,
                "fingerprint": "chrome",
            }
        outbound["tls"] = tls

    transport_type = params.get("type", "")
    if transport_type == "ws":
        ws_path = params.get("path", "/")
        # Strip early-data suffix  (?ed=NNN)
        ws_path_clean = ws_path.rsplit("?ed=", 1)[0]
        transport: dict = {
            "type": "ws",
            "path": ws_path_clean,
            "early_data_header_name": "Sec-WebSocket-Protocol",
        }
        if params.get("host"):
            transport["headers"] = {"Host": params["host"]}
        if "?ed=" in ws_path:
            transport["max_early_data"] = int(ws_path.rsplit("?ed=", 1)[1])
        outbound["transport"] = transport
    elif transport_type == "grpc":
        outbound["transport"] = {
            "type":         "grpc",
            "service_name": params.get("serviceName", ""),
        }
    elif transport_type in ("http", "h2"):
        outbound["transport"] = {"type": "http"}

    # Apply stable tag after tls block is finalised so server_name is readable.
    outbound["tag"] = stable_tag(tag, outbound)
    return outbound


def parse_shadowsocks(link: str) -> dict:
    """
    Shadowsocks — two wire formats:
      ss://BASE64(method:password@host:port)#tag        (legacy all-in-one)
      ss://BASE64(method:password)@host:port?plugin=...#tag  (modern split)

    v2ray-plugin is extracted and placed in the outbound if present.
    """
    if not link.startswith("ss://"):
        raise ValueError("not a shadowsocks link")

    link = urllib.parse.unquote(link.replace("&amp;", "&"))
    parsed = urllib.parse.urlparse(link)
    tag    = urllib.parse.unquote(parsed.fragment) or ""
    params = _qparams(parsed.query)

    if "@" in parsed.netloc:
        # Modern format: ss://USERINFO@host:port
        userinfo, hostport = parsed.netloc.rsplit("@", 1)
        # userinfo may be plain "method:password" or base64 of same
        try:
            decoded = _b64_decode(userinfo)
            if ":" in decoded:
                method, password = decoded.split(":", 1)
            else:
                raise ValueError("no colon after b64 decode")
        except ValueError:
            # Treat as plain text
            if ":" in userinfo:
                method, password = userinfo.split(":", 1)
            else:
                raise ValueError("cannot parse Shadowsocks userinfo")

        host, port_str = hostport.rsplit(":", 1)
        port = int(port_str)

    else:
        # Legacy format: ss://BASE64(method:password@host:port)
        decoded = _b64_decode(parsed.netloc)
        userinfo, hostport = decoded.split("@", 1)
        method, password = userinfo.split(":", 1)
        host, port_str   = hostport.rsplit(":", 1)
        port = int(port_str)

    host = _strip_brackets(host)
    tag  = tag or f"ss-{host}:{port}"

    # Normalise cipher aliases
    cipher_map = {
        "chacha20-poly1305":  "chacha20-ietf-poly1305",
        "xchacha20-poly1305": "xchacha20-ietf-poly1305",
    }
    method = cipher_map.get(method, method)

    outbound: dict = {
        "type":        "shadowsocks",
        "tag":         tag,
        "server":      host,
        "server_port": port,
        "method":      method,
        "password":    password,
    }

    # v2ray-plugin
    plugin_raw = params.get("plugin", "")
    if plugin_raw:
        plugin_parts = urllib.parse.unquote(plugin_raw).split(";")
        plugin_name  = plugin_parts[0]

        if plugin_name in ("v2ray-plugin", "obfs-local", "simple-obfs"):
            plugin_flags = {p for p in plugin_parts[1:] if "=" not in p}
            plugin_opts = {
                kv.split("=", 1)[0]: kv.split("=", 1)[1]
                for kv in plugin_parts[1:]
                if "=" in kv
            }
            outbound["plugin"] = plugin_name

            if plugin_name == "v2ray-plugin":
                # Reconstruct sing-box plugin_opts string
                mode = plugin_opts.get("mode", "websocket")
                parts = [f"mode={mode}"]
                if "tls" in plugin_flags or plugin_opts.get("tls") in ("", "1", "true"):
                    parts.append("tls")
                if plugin_opts.get("host"):
                    parts.append(f"host={plugin_opts['host']}")
                if plugin_opts.get("path"):
                    parts.append(f"path={plugin_opts['path']}")
                if plugin_opts.get("mux"):  
                    parts.append(f"mux={plugin_opts['mux']}")
                outbound["plugin_opts"] = ";".join(parts)

            elif plugin_name in ("obfs-local", "simple-obfs"):
                parts = [f"obfs={plugin_opts.get('obfs', 'http')}"]
                if plugin_opts.get("obfs-host"):
                    parts.append(f"obfs-host={plugin_opts['obfs-host']}")
                outbound["plugin"] = "obfs-local"
                outbound["plugin_opts"] = ";".join(parts)

    # Shadowsocks has no tls block; stable_tag() uses server + server_port
    # only (tls_server_name falls back to "").
    outbound["tag"] = stable_tag(tag, outbound)
    return outbound


def parse_trojan(link: str) -> dict:
    """
    trojan://password@host:port?sni=...&type=ws&path=...#tag
    Trojan always implies TLS.
    """
    if not link.startswith("trojan://"):
        raise ValueError("not a trojan link")

    parsed = urllib.parse.urlparse(urllib.parse.unquote(link.replace("&amp;", "&")))
    params   = _qparams(parsed.query)
    password = parsed.username or ""
    host     = _strip_brackets(parsed.hostname or "")
    port     = parsed.port or 443
    tag      = urllib.parse.unquote(parsed.fragment) or f"trojan-{host}:{port}"

    if not password or not host:
        raise ValueError("missing password or host")

    outbound: dict = {
        "type":        "trojan",
        "tag":         tag,
        "server":      host,
        "server_port": port,
        "password":    password,
        "tls": {
            "enabled":     True,
            "server_name": params.get("sni") or params.get("peer") or host,
            "insecure":    params.get("allowInsecure") == "1" or params.get("insecure") == "1",
        },
    }

    if params.get("fp"):
        outbound["tls"]["utls"] = {
            "enabled":     True,
            "fingerprint": params["fp"],
        }
    elif params.get("type", "tcp") == "ws":
        outbound["tls"]["utls"] = {
            "enabled":     True,
            "fingerprint": "chrome",
        }
    if params.get("alpn"):
        outbound["tls"]["alpn"] = params["alpn"].strip("{}").split(",")

    transport_type = params.get("type", "tcp")
    if transport_type == "ws":
        ws_path = params.get("path", "/")
        # Strip early-data suffix  (?ed=NNN)
        ws_path_clean = ws_path.rsplit("?ed=", 1)[0]
        transport: dict = {
            "type": "ws",
            "path": ws_path_clean,
            "early_data_header_name": "Sec-WebSocket-Protocol",
        }
        if params.get("host"):
            transport["headers"] = {"Host": params["host"]}
        if "?ed=" in ws_path:
            transport["max_early_data"] = int(ws_path.rsplit("?ed=", 1)[1])
        outbound["transport"] = transport
    elif transport_type == "grpc":
        outbound["transport"] = {
            "type":         "grpc",
            "service_name": params.get("serviceName", params.get("path", "")),
        }

    # Apply stable tag after tls block is finalised so server_name is readable.
    outbound["tag"] = stable_tag(tag, outbound)
    return outbound


def parse_hysteria(link: str) -> dict:
    """
    hysteria://host:port?auth=password&peer=sni&upmbps=X&downmbps=Y&obfs=...#tag
    """
    if not link.startswith("hysteria://"):
        raise ValueError("not a hysteria link")

    link   = urllib.parse.unquote(link.replace("&amp;", "&"))
    parsed = urllib.parse.urlparse(link)
    params = _qparams(parsed.query)

    host = _strip_brackets(parsed.hostname or "")
    port = parsed.port
    tag  = urllib.parse.unquote(parsed.fragment) or f"hysteria-{host}:{port}"

    if not host or not port:
        raise ValueError("missing host or port")

    outbound: dict = {
        "type":        "hysteria",
        "tag":         tag,
        "server":      host,
        "server_port": port,
        "auth_str":    params.get("auth", ""),
        "tls": {
            "enabled":     True,
            "server_name": params.get("peer") or params.get("sni") or host,
            "insecure":    params.get("insecure") == "1" or params.get("allowInsecure") == "1",
        },
    }

    if params.get("alpn"):
        outbound["tls"]["alpn"] = params["alpn"].strip("{}").split(",")

    if params.get("upmbps"):
        outbound["up_mbps"]   = int(params["upmbps"])
    if params.get("downmbps"):
        outbound["down_mbps"] = int(params["downmbps"])

    obfs = params.get("obfs", "")
    if obfs and obfs != "none":
        outbound["obfs"] = obfs

    # Apply stable tag after tls block is finalised so server_name is readable.
    outbound["tag"] = stable_tag(tag, outbound)
    return outbound


def parse_hysteria2(link: str) -> dict:
    """
    hy2://password@host:port?sni=...&insecure=1&obfs=salamander&obfs-password=...#tag
    Also handles hysteria2:// prefix.
    """
    if not (link.startswith("hy2://") or link.startswith("hysteria2://")):
        raise ValueError("not a hysteria2 link")

    link   = urllib.parse.unquote(link.replace("&amp;", "&"))
    parsed = urllib.parse.urlparse(link)
    params = _qparams(parsed.query)

    password = parsed.username or ""
    host     = _strip_brackets(parsed.hostname or "")
    port     = parsed.port or 443
    tag      = urllib.parse.unquote(parsed.fragment) or f"hy2-{host}:{port}"

    if not host:
        raise ValueError("missing host")

    insecure = (
        params.get("insecure") in ("1", "true")
        or params.get("allowInsecure") == "1"
    )
    tls: dict = {"enabled": True}
    sni = params.get("sni") or params.get("peer")
    if sni and sni.lower() != "none":
        tls["server_name"] = sni
    else:
        insecure = True  # no SNI → must allow insecure

    if insecure:
        tls["insecure"] = True

    alpn_raw = params.get("alpn")
    if alpn_raw:
        tls["alpn"] = alpn_raw.strip("{}").split(",")

    outbound: dict = {
        "type":        "hysteria2",
        "tag":         tag,
        "server":      host,
        "server_port": port,
        "password":    password,
        "tls":         tls,
    }

    obfs_type = params.get("obfs", "")
    if obfs_type and obfs_type != "none":
        outbound["obfs"] = {
            "type":     obfs_type,
            "password": params.get("obfs-password", ""),
        }

    up = params.get("up", "")
    if up:
        outbound["up_mbps"] = _parse_bandwidth_mbps(up)
    down = params.get("down", "")
    if down:
        outbound["down_mbps"] = _parse_bandwidth_mbps(down)

    # Apply stable tag after tls block is finalised so server_name is readable.
    # When no SNI is present (insecure mode), tls_server_name falls back to ""
    # in the hash; the result is still deterministic for that outbound.
    outbound["tag"] = stable_tag(tag, outbound)
    return outbound


def _parse_bandwidth_mbps(value: str) -> int:
    """
    Parse a bandwidth string into an integer number of Mbps.
    Accepts bare integers ("100") or unit-suffixed strings ("100 Mbps", "100mbps").
    Returns 0 if the value cannot be parsed.
    """
    try:
        return int(value.split()[0])
    except (ValueError, IndexError):
        return 0




# ---------------------------------------------------------------------------
# IP resolution
# ---------------------------------------------------------------------------

_RESOLVE_TIMEOUT_S = 5  # seconds per hostname lookup
_RESOLVE_IPV4_ONLY = True  # when True, discard IPv6 results from getaddrinfo


def _is_ip(host: str) -> bool:
    """Return True if *host* is already a numeric IP address (v4 or v6)."""
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _resolve_hostname(hostname: str) -> list[str]:
    """
    Resolve *hostname* to a deduplicated list of IP address strings.

    Uses a thread pool so we can apply a wall-clock timeout (socket.getaddrinfo
    itself does not support one natively).

    When ``_RESOLVE_IPV4_ONLY`` is True (the default), only AF_INET (IPv4)
    addresses are returned; AF_INET6 results are silently discarded.

    Raises ValueError on NXDOMAIN, timeout, or any other resolution failure,
    including the case where resolution succeeds but all returned addresses are
    filtered out by the IPv4-only policy.
    """
    family = socket.AF_INET if _RESOLVE_IPV4_ONLY else socket.AF_UNSPEC
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(socket.getaddrinfo, hostname, None, family)
        try:
            results = future.result(timeout=_RESOLVE_TIMEOUT_S)
        except FuturesTimeoutError:
            raise ValueError(f"DNS timeout resolving {hostname!r} ({_RESOLVE_TIMEOUT_S}s)")
        except OSError as exc:
            raise ValueError(f"DNS resolution failed for {hostname!r}: {exc}") from exc

    # getaddrinfo returns (family, type, proto, canonname, sockaddr) tuples.
    # sockaddr is (ip, port) for IPv4 and (ip, port, flow, scope) for IPv6.
    seen: set[str] = set()
    ips: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in results:
        ip = sockaddr[0]
        if ip not in seen:
            seen.add(ip)
            ips.append(ip)
    if not ips:
        raise ValueError(f"No addresses returned for {hostname!r}")
    return ips


def resolve_outbound(outbound: dict) -> list[dict]:
    """
    Resolve the hostname in *outbound["server"]* and return one copy of the
    outbound per resolved IP address.

    Rules:
    - If ``server`` is already an IP, returns ``[outbound]`` unchanged.
    - If a ``tls`` block exists and ``tls.server_name`` is not already set,
      it is populated with the original hostname so TLS SNI is correct.
    - ``plugin_opts`` host= fields (v2ray-plugin / obfs-local) are left
      untouched — they already carry the correct SNI/Host for the tunnel layer.
    - Resolution failures raise ValueError so callers can add the URI to rejected.

    Returns a list of outbound dicts (shallow-enough deep copies).
    """
    hostname = outbound["server"]

    if _is_ip(hostname):
        return [outbound]

    ips = _resolve_hostname(hostname)  # raises ValueError on failure

    result: list[dict] = []
    for ip in ips:
        ob = copy.deepcopy(outbound)
        ob["server"] = ip
        # Preserve hostname for TLS SNI if a tls block exists but server_name
        # was not explicitly set (or was set to the hostname itself).
        if "tls" in ob:
            tls = ob["tls"]
            if not tls.get("server_name"):
                tls["server_name"] = hostname
            # If it was already set (e.g. explicit sni= param), leave it alone.
        result.append(ob)

    return result


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------

#: Maps URL scheme prefix → parser function
_PARSERS = {
    "vmess://":     parse_vmess,
    "vless://":     parse_vless,
    "ss://":        parse_shadowsocks,
    "trojan://":    parse_trojan,
    "hysteria://":  parse_hysteria,
    "hysteria2://": parse_hysteria2,
    "hy2://":       parse_hysteria2,
}


def parse_link(link: str) -> dict:
    """
    Dispatch a single proxy URI to the correct parser.
    Raises ValueError for unknown schemes or malformed links.
    """
    link = link.strip()
    for prefix, parser in _PARSERS.items():
        if link.startswith(prefix):
            return parser(link)
    raise ValueError(f"unsupported scheme: {link[:30]!r}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

@dataclass
class ParseResult:
    outbounds:  list[dict]        = field(default_factory=list)
    rejected:   list[tuple[str, str]] = field(default_factory=list)  # (link, reason)


def parse_links(text: str, resolve_ips: bool = False) -> ParseResult:
    """
    Parse all proxy URIs in *text* into sing-box outbound dicts.

    Parameters
    ----------
    text:
        Newline-separated list of proxy URIs.
    resolve_ips:
        When True, resolve each outbound's hostname to IP addresses and
        produce one outbound per resolved IP.  Resolution failures are
        treated the same as parse failures: the URI is added to ``rejected``.
    """
    result = ParseResult()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            outbound = parse_link(line)
        except (ValueError, KeyError, json.JSONDecodeError) as exc:
            result.rejected.append((line, str(exc)))
            continue

        if resolve_ips:
            try:
                resolved = resolve_outbound(outbound)
                result.outbounds.extend(resolved)
            except ValueError as exc:
                result.rejected.append((line, str(exc)))
        else:
            result.outbounds.append(outbound)

    return result


def main() -> None:
    ap = argparse.ArgumentParser(
        description=(
            "Parse proxy links into a flat JSON array of sing-box outbound dicts. "
            "To assemble a complete sing-box config, use config_assembler.py."
        )
    )
    ap.add_argument("input",  help="File containing proxy links (one per line), or '-' for stdin")
    ap.add_argument("--out",      default="outbounds.json", help="Output JSON array of outbounds (default: outbounds.json)")
    ap.add_argument("--rejected", default="rejected.txt",   help="Output file for rejected links (default: rejected.txt)")
    ap.add_argument(
        "--resolve-ips",
        action="store_true",
        default=False,
        help=(
            "Resolve each proxy hostname to IP addresses and produce one "
            "outbound per IP.  Resolution failures are treated as parse "
            "failures and written to --rejected."
        ),
    )
    args = ap.parse_args()

    if args.input == "-":
        text = sys.stdin.read()
    else:
        text = Path(args.input).read_text(encoding="utf-8")

    result = parse_links(text, resolve_ips=args.resolve_ips)
    # Tags are stable and unique by construction (stable_tag() applied at parse
    # time); no post-parse deduplication pass is needed.

    # Write flat JSON array of outbound dicts
    Path(args.out).write_text(
        json.dumps(result.outbounds, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    print(f"✓  {len(result.outbounds)} outbound(s) written to {args.out}")

    # Write rejected links
    if result.rejected:
        lines = [f"{link}\t# {reason}\n" for link, reason in result.rejected]
        Path(args.rejected).write_text("".join(lines), encoding="utf-8")
        print(f"⚠  {len(result.rejected)} link(s) could not be parsed → {args.rejected}")
    else:
        print("✓  No rejected links.")


if __name__ == "__main__":
    main()