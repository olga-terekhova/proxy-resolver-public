"""
Proxy URI parser package.

Dispatches proxy share-link URIs to per-protocol parsers and returns
a sing-box outbound dict. All parsers are pure stdlib — no third-party
dependencies. This is a hard constraint for Lambda deployment.

Usage:
    from parsers import parse_uri
    outbound = parse_uri("vmess://...")
"""

from __future__ import annotations
from typing import Optional

# Parsers are imported lazily to keep startup fast and to allow individual
# protocol modules to be tested in isolation.
_REGISTRY: dict = {}


def _register():
    global _REGISTRY
    from . import vmess, vless, trojan, shadowsocks, hysteria2
    _REGISTRY = {
        "vmess":     vmess.parse,
        "vless":     vless.parse,
        "trojan":    trojan.parse,
        "ss":        shadowsocks.parse,
        "hysteria2": hysteria2.parse,
        "hy2":       hysteria2.parse,  # scheme alias
    }


def parse_uri(uri: str) -> Optional[dict]:
    """
    Parse a proxy share-link URI into a sing-box outbound dict.

    Returns None if the URI scheme is unrecognised or if parsing fails.
    The caller is responsible for DNS resolution and per-IP outbound cloning.
    """
    if not _REGISTRY:
        _register()

    scheme = uri.split("://", 1)[0].lower()
    parser = _REGISTRY.get(scheme)
    if parser is None:
        import logging
        logging.warning(f"Unrecognised URI scheme: {scheme!r}")
        return None
    return parser(uri)
