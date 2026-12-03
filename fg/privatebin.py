"""PrivateBin v2 decryption — verified against the mirror paste service used by the source site.

Recipe (reverse-engineered from privatebin.js, confirmed working):
  1. key fragment lives in the URL hash (never sent to server)
  2. fragment is BASE58; decode then pad-left to 32 chars with NUL
  3. PBKDF2-HMAC-SHA256(iterations from spec) over that 32-byte key,
     salt = base64-decoded spec[1]
  4. AES-GCM, iv = base64-decoded spec[0],
     additionalData = JSON.stringify(full adata array)
  5. zlib inflate (raw deflate) the plaintext
"""
from __future__ import annotations

import base64
import json
import zlib

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_INDEX = {c: i for i, c in enumerate(_B58)}


def base58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        n = n * 58 + _B58_INDEX[ch]
    body = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    pad = len(s) - len(s.lstrip("1"))
    return b"\x00" * pad + body


def _js_json(obj) -> bytes:
    """Mirror JSON.stringify (compact separators) as latin-1 bytes."""
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("latin-1")


def decrypt(paste_json: dict, key_fragment: str) -> str:
    """Decrypt a PrivateBin v2 paste payload. Returns plaintext string.

    Raises ValueError when the key is wrong or format is unsupported.
    """
    if paste_json.get("v") != 2:
        raise ValueError(f"unsupported paste version: {paste_json.get('v')!r}")

    try:
        ciphertext = base64.b64decode(paste_json["ct"], validate=True)
    except Exception as exc:
        raise ValueError("ciphertext is not valid base64") from exc

    adata = paste_json["adata"]
    spec = adata[0]
    if not isinstance(spec, list) or len(spec) < 8:
        raise ValueError("malformed crypto spec")

    iv = base64.b64decode(spec[0])
    salt = base64.b64decode(spec[1])
    iterations = int(spec[2])
    key_size_bits = int(spec[3])
    mode = str(spec[6]).lower()

    if mode != "gcm":
        raise ValueError(f"unsupported cipher mode: {mode}")

    # base58 -> bytes -> latin-1 str -> padStart(32, NUL) -> bytes
    raw_key = base58decode(key_fragment)
    key_str = raw_key.decode("latin-1").rjust(32, "\u0000")
    key_bytes = key_str.encode("latin-1")

    derived = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=key_size_bits // 8,
        salt=salt,
        iterations=iterations,
    ).derive(key_bytes)

    try:
        plaintext = AESGCM(derived).decrypt(iv, ciphertext, _js_json(adata))
    except Exception as exc:
        raise ValueError(
            "decryption failed — wrong key fragment or corrupt paste"
        ) from exc

    # spec[7] is the compression algorithm; PrivateBin writes 'zlib' -> raw deflate
    try:
        return zlib.decompress(plaintext, -15).decode("utf-8", errors="replace")
    except zlib.error:
        return plaintext.decode("utf-8", errors="replace")


def split_paste_url(url: str) -> tuple[str, str | None]:
    """Split 'https://host/?<id>#<key>' into (base_id_url, key_fragment)."""
    base, _, frag = url.partition("#")
    key = frag.split("&")[0] if frag else None
    return base, (key or None)
