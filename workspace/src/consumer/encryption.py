"""
Format-obfuscated authenticated encryption.

A two-layer symmetric construction:

    Inner layer: ChaCha20-Poly1305 AEAD (confidentiality + integrity).
    Outer layer: raw ChaCha20 stream cipher (length-preserving format mask).

The outer layer adds no cryptographic strength but masks the inner
layer's wire format. The inner AEAD's nonce field and authentication
tag boundary are XORed with a keystream, so the output bytes are
indistinguishable from uniform random data and cannot be identified
as ChaCha20-Poly1305 (or any specific AEAD) by inspection.

Use case: contexts where the ciphertext will be observed by tools that
fingerprint known cryptographic formats, and where revealing the
construction is undesirable.

Public API:
    derive_keys(shared_secret) -> (inner_key, outer_key)
    encrypt(shared_secret, plaintext, associated_data=b"") -> bytes
    decrypt(shared_secret, blob, associated_data=b"") -> bytes

Security notes:
    - Confidentiality and integrity come entirely from the inner AEAD.
      The outer layer is purely cosmetic from a cryptographic standpoint.
    - The outer layer uses a fixed (key, nonce) per shared_secret. This
      is safe ONLY because the inner ciphertext is already uniform random.
      Do not reuse this construction with a non-AEAD inner layer.
    - The shared_secret must be exchanged out-of-band over a secure
      channel and treated as the root trust anchor.
    - Format obfuscation is not steganography. The output is still
      high-entropy and detectable as "probably encrypted data" by
      entropy-based scanners. Hiding the existence of communication
      requires an additional steganographic layer.
"""

import os

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives import hashes


# Fixed 16-byte nonce for the outer ChaCha20 stream cipher. Safe here
# because the outer "plaintext" (the inner AEAD blob) is already uniform
# random; see module docstring.
_OUTER_NONCE = b"\x00" * 16


def derive_keys(shared_secret: bytes) -> tuple[bytes, bytes]:
    """Derive two independent 32-byte keys from one shared secret.

    HKDF with distinct `info` strings provides domain separation: the
    inner and outer keys are cryptographically independent even though
    they come from the same root secret.

    Returns (inner_key, outer_key)."""
    inner_key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=b"obfuscated-aead v1 inner-aead-key",
    ).derive(shared_secret)

    outer_key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=b"obfuscated-aead v1 outer-mask-key",
    ).derive(shared_secret)

    return inner_key, outer_key


def _outer_mask(outer_key: bytes, data: bytes) -> bytes:
    """XOR `data` with a ChaCha20 keystream. Self-inverse."""
    cipher = Cipher(algorithms.ChaCha20(outer_key, _OUTER_NONCE), mode=None)
    encryptor = cipher.encryptor()
    return encryptor.update(data) + encryptor.finalize()


def _inner_encrypt(inner_key: bytes, plaintext: bytes,
                   associated_data: bytes) -> bytes:
    """ChaCha20-Poly1305 AEAD encrypt. Returns nonce || ciphertext || tag."""
    aead = ChaCha20Poly1305(inner_key)
    nonce = os.urandom(12)
    ct = aead.encrypt(nonce, plaintext, associated_data)
    return nonce + ct


def _inner_decrypt(inner_key: bytes, blob: bytes,
                   associated_data: bytes) -> bytes:
    """ChaCha20-Poly1305 AEAD decrypt. Raises InvalidTag on tamper or wrong key."""
    nonce, ct = blob[:12], blob[12:]
    aead = ChaCha20Poly1305(inner_key)
    return aead.decrypt(nonce, ct, associated_data)


def encrypt(shared_secret: bytes, plaintext: bytes,
            associated_data: bytes = b"") -> bytes:
    """Two-layer encrypt arbitrary bytes.

    Output length = len(plaintext) + 28 (12 nonce + 16 tag).
    No additional structural overhead from the outer layer.

    The caller is responsible for any encoding, serialization, or
    compression of the plaintext. To encrypt a string, encode it first
    (e.g., plaintext.encode('utf-8')). To compress before encrypting,
    apply compression first (e.g., gzip.compress(data)). Note that
    compression-before-encryption can leak information when an attacker
    can inject content into the plaintext and observe ciphertext lengths
    (CRIME/BREACH-style attacks); this is safe when the caller controls
    the entire plaintext."""
    inner_key, outer_key = derive_keys(shared_secret)
    inner_blob = _inner_encrypt(inner_key, plaintext, associated_data)
    return _outer_mask(outer_key, inner_blob)


def decrypt(shared_secret: bytes, blob: bytes,
            associated_data: bytes = b"") -> bytes:
    """Two-layer decrypt. Raises InvalidTag if the blob has been tampered
    with or the shared_secret is wrong.

    Returns raw plaintext bytes. The caller is responsible for any
    decompression, deserialization, or decoding."""
    inner_key, outer_key = derive_keys(shared_secret)
    inner_blob = _outer_mask(outer_key, blob)
    return _inner_decrypt(inner_key, inner_blob, associated_data)