"""
dns_reader.py

Reads and decrypts a chunked, encrypted payload from Route 53 TXT records,
mirroring the producer-side dns_writer.py.

The payload is spread across txt_{env_literal}_0.<hostname>, txt_{env_literal}_1.<hostname>, ...
Each record holds one base64-encoded ciphertext chunk. The first byte of
the first decrypted chunk is a header carrying the total chunk count.

Public API:
    DNS_RESOLVERS                    -- ordered list of (ip, dot_hostname) tuples
    make_dns_sock(proxy_host, proxy_port) -> socket | None
    fetch_from_dns(hostname, shared_secret_hex, out_file, env, *, connection_type, resolver=None, sock=None) -> bool
"""

import base64
import gzip
import logging
import os
import socket
import tempfile
from pathlib import Path

import dns.exception
import dns.flags
import dns.message
import dns.query
import dns.rdatatype
import dns.resolver
import socks

import encryption


logger = logging.getLogger(__name__)

# EDNS payload advertisement in DNS queries. Must be >= WireResponseSize for
# _OUTER_CHUNK_BYTES = 1174: WireResponseSize = 1231 (worst-case 4-label hostname),
# rounded up to 1250. Matches the chunk size set in dns_writer._OUTER_CHUNK_BYTES.
_EDNS_PAYLOAD = 1250

_ENV_LITERALS: dict[str, str] = {"dev": "d", "stg": "s", "prod": "p"}


def _env_literal(env: str) -> str:
    key = env.strip().lower()
    if key not in _ENV_LITERALS:
        raise ValueError(f"Unknown ENV value {env!r}; expected one of: dev, stg, prod")
    return _ENV_LITERALS[key]


DNS_RESOLVERS: list[tuple[str, str]] = [
    ("8.8.8.8",         "dns.google"),       # Google
    ("8.8.4.4",         "dns.google"),       # Google alt
    ("1.1.1.1",         "one.one.one.one"),  # Cloudflare
    ("1.0.0.1",         "one.one.one.one"),  # Cloudflare alt
    ("9.9.9.9",         "dns.quad9.net"),    # Quad9
    ("149.112.112.112", "dns.quad9.net"),    # Quad9 alt
]


def make_dns_sock(proxy_host: str, proxy_port: int) -> socks.socksocket | None:
    """
    Try each known DNS resolver in order through the given SOCKS5 proxy.
    Send a test query to verify the resolver actually responds before returning.
    Returns a connected socket on first success, or None if all resolvers fail.
    """
    for resolver_ip, _hostname in DNS_RESOLVERS:
        logger.info("[DNS] Trying resolver %s:53 via SOCKS proxy %s:%d",
                    resolver_ip, proxy_host, proxy_port)
        try:
            sock = socks.socksocket()
            sock.set_proxy(socks.SOCKS5, proxy_host, proxy_port, rdns=True)
            sock.settimeout(5)
            sock.connect((resolver_ip, 53))
        except socks.ProxyConnectionError as exc:
            logger.warning("[DNS] SOCKS proxy %s:%d is not reachable: %s", proxy_host, proxy_port, exc)
            return None
        except Exception as exc:
            logger.warning("[DNS] SOCKS connect to resolver %s:53 failed: %s", resolver_ip, exc)
            continue

        try:
            q = dns.message.make_query("example.com", dns.rdatatype.TXT)
            r = dns.query.tcp(q, resolver_ip, sock=sock)
            if r.rcode() == dns.rcode.NOERROR:
                logger.info("[DNS] Resolver %s:53 OK", resolver_ip)
                return sock
            logger.warning("[DNS] Resolver %s:53 rcode=%s", resolver_ip,
                           dns.rcode.to_text(r.rcode()))
        except Exception as exc:
            logger.warning("[DNS] Test query to %s:53 failed: %s", resolver_ip, exc)

        sock.close()

    logger.error("[DNS] All resolvers failed via SOCKS proxy %s:%d", proxy_host, proxy_port)
    return None


def _lookup_txt(
    hostname: str,
    connection_type: str,
    resolver: str | None = None,
    sock: socket.socket | None = None,
    server_hostname: str | None = None,
) -> str:
    """Resolve a TXT record and return its content as a single ASCII string.

    connection_type controls the transport:
      "sock"   - TCP through the provided pre-connected socket (proxy path);
                 resolver is ignored because dnspython uses the socket directly.
      "tls"    - DNS over TLS to port 853; server_hostname enables SNI and cert
                 verification against the resolver's known hostname.
      "udp"    - UDP directly to the given resolver IP.
      "system" - system/ISP resolver via dns.resolver.resolve.
    """
    if connection_type == "system":
        answer = dns.resolver.resolve(hostname, "TXT", lifetime=5)
        rdata = next(iter(answer))
        return b"".join(rdata.strings).decode("ascii")

    query = dns.message.make_query(hostname, dns.rdatatype.TXT, use_edns=True, payload=_EDNS_PAYLOAD)
    if connection_type == "sock":
        response = dns.query.tcp(query, "0.0.0.0", port=53, sock=sock, timeout=5)
    elif connection_type == "tls":
        response = dns.query.tls(query, resolver, port=853, server_hostname=server_hostname, timeout=5)
    elif connection_type == "udp":
        response = dns.query.udp(query, resolver, port=53, timeout=3)
    else:
        raise ValueError(f"Unknown connection_type: {connection_type!r}")

    if not response.answer:
        tc = bool(response.flags & dns.flags.TC)
        logger.warning("[DNS] Empty answer section (rcode=%s, TC=%s)", response.rcode(), tc)
        raise dns.resolver.NoAnswer
    rdata = next(iter(response.answer[0]))
    return b"".join(rdata.strings).decode("ascii")


def _decrypt_chunk(b64_chunk: str, inner_key: bytes, outer_key: bytes) -> bytes:
    """Base64-decode a chunk and reverse the two-layer encryption."""
    blob = base64.b64decode(b64_chunk)
    inner_blob = encryption._outer_mask(outer_key, blob)
    return encryption._inner_decrypt(inner_key, inner_blob, b"")


def fetch_from_dns(
    hostname: str,
    shared_secret_hex: str,
    out_file: Path,
    env: str = "prod",
    *,
    connection_type: str,
    resolver: str | None = None,
    sock: socket.socket | None = None,
    server_hostname: str | None = None,
) -> bool:
    """
    Read, decrypt, decompress, and save the payload from txt_{env_literal}_*.<hostname>.

    connection_type / resolver / sock / server_hostname: forwarded to _lookup_txt for every chunk lookup.
    Returns True on success, False if any step fails (errors logged).
    """
    literal = _env_literal(env)
    logger.info("[DNS][%s][%s %s] Reading from %s (env=%s) ...", connection_type, resolver, server_hostname, hostname, env.lower())
    try:
        inner_key, outer_key = encryption.derive_keys(bytes.fromhex(shared_secret_hex))

        b64_chunk0 = _lookup_txt(f"txt_{literal}_0.{hostname}", connection_type, resolver, sock, server_hostname)
        chunk0_bytes = _decrypt_chunk(b64_chunk0, inner_key, outer_key)

        total_chunks = chunk0_bytes[0]
        logger.info("[DNS] Total chunks: %d", total_chunks)
        payload_parts = [chunk0_bytes[1:]]

        for i in range(1, total_chunks):
            b64_chunk = _lookup_txt(f"txt_{literal}_{i}.{hostname}", connection_type, resolver, sock, server_hostname)
            payload_parts.append(_decrypt_chunk(b64_chunk, inner_key, outer_key))

        payload = b"".join(payload_parts)
        config_bytes = gzip.decompress(payload)
        logger.info("[DNS] Decompressed size: %d bytes", len(config_bytes))

        with tempfile.NamedTemporaryFile(
            dir=out_file.parent, delete=False, suffix=".tmp",
        ) as tmp:
            tmp.write(config_bytes)
            tmp_path = Path(tmp.name)
        os.rename(tmp_path, out_file)
        logger.info("[DNS] Config saved to %s", out_file)
        return True

    except (OSError, dns.exception.Timeout, dns.resolver.NXDOMAIN, dns.resolver.NoAnswer) as exc:
        logger.warning("[DNS] Connection failed (connection_type=%s, resolver=%s): %s",
                       connection_type, resolver, exc)
        return False
    except Exception as exc:
        logger.error("[DNS] Failed: %s", exc, exc_info=True)
        return False
