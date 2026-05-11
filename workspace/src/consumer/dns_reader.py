"""
dns_reader.py

Reads and decrypts a chunked, encrypted payload from Route 53 TXT records,
mirroring the producer-side dns_writer.py.

The payload is spread across txt_{env_literal}_0.<hostname>, txt_{env_literal}_1.<hostname>, ...
Each record holds one base64-encoded ciphertext chunk. The first byte of
the first decrypted chunk is a header carrying the total chunk count.

Public API:
    fetch_from_dns(hostname, shared_secret_hex, out_file, env, sock=None) -> bool
"""

import base64
import gzip
import logging
import os
import socket
import tempfile
from pathlib import Path

import dns.message
import dns.query
import dns.rdatatype

import encryption


logger = logging.getLogger(__name__)

_ENV_LITERALS: dict[str, str] = {"dev": "d", "stg": "s", "prod": "p"}


def _env_literal(env: str) -> str:
    key = env.strip().lower()
    if key not in _ENV_LITERALS:
        raise ValueError(f"Unknown ENV value {env!r}; expected one of: dev, stg, prod")
    return _ENV_LITERALS[key]


_DNS_SERVER = "8.8.8.8"


def _lookup_txt(hostname: str, sock: socket.socket | None = None) -> str:
    """Resolve a TXT record and return its content as a single ASCII string.

    Uses DNS over TCP. If sock is provided it must be a connected socket
    (e.g. a PySocks socket tunnelled through a SOCKS5 proxy); otherwise a
    direct TCP connection to 8.8.8.8:53 is made.
    """
    print(hostname)
    query = dns.message.make_query(hostname, dns.rdatatype.TXT)
    # _DNS_SERVER is the target for direct connections (sock=None).
    # When sock is provided it is already connected to the chosen resolver;
    # dnspython ignores the where argument in that case.
    response = dns.query.tcp(query, _DNS_SERVER, port=53, sock=sock)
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
    sock: socket.socket | None = None,
) -> bool:
    """
    Read, decrypt, decompress, and save the payload from txt_{env_literal}_*.<hostname>.

    sock: an already-connected socket to reuse for all DNS queries (e.g. a PySocks
    socket tunnelled through a SOCKS5 proxy). None means direct TCP to 8.8.8.8:53.
    Returns True on success, False if any step fails (errors logged).
    """
    literal = _env_literal(env)
    logger.info("[DNS] Reading from %s (env=%s) ...", hostname, env.lower())
    try:
        inner_key, outer_key = encryption.derive_keys(bytes.fromhex(shared_secret_hex))

        b64_chunk0 = _lookup_txt(f"txt_{literal}_0.{hostname}", sock)
        chunk0_bytes = _decrypt_chunk(b64_chunk0, inner_key, outer_key)

        total_chunks = chunk0_bytes[0]
        logger.info("[DNS] Total chunks: %d", total_chunks)
        payload_parts = [chunk0_bytes[1:]]

        for i in range(1, total_chunks):
            b64_chunk = _lookup_txt(f"txt_{literal}_{i}.{hostname}", sock)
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

    except Exception as exc:
        logger.error("[DNS] Failed: %s", exc, exc_info=True)
        return False
