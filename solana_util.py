"""
Minimal pure-Python Solana crypto primitives: base58 encoding, ed25519 on-curve
check, and Program-Derived-Address (PDA) derivation. Zero external deps beyond
hashlib — safe to add on any deployment target (EB, ARM, etc.).

Only the pieces we need for Kamino Farms on-chain reads. If we ever need to sign
transactions or do more advanced Solana work, add `solders` to requirements
instead of extending this module.
"""

from __future__ import annotations

import hashlib
from typing import List, Tuple

_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_MAP = {c: i for i, c in enumerate(_B58_ALPHABET)}


def b58encode(b: bytes) -> str:
    n = int.from_bytes(b, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58_ALPHABET[r] + out
    for c in b:
        if c == 0:
            out = "1" + out
        else:
            break
    return out or "1"


def b58decode(s: str) -> bytes:
    n = 0
    for c in s:
        n = n * 58 + _B58_MAP[c]
    length = 0
    for c in s:
        if c == "1":
            length += 1
        else:
            break
    body = n.to_bytes((n.bit_length() + 7) // 8 or 1, "big") if n else b""
    return b"\x00" * length + body


# Ed25519 field parameters. Used only for the on-curve check that PDA derivation
# needs — nothing about signing or key generation.
_P = (1 << 255) - 19
# d = -121665/121666 mod p
_D = (-121665 * pow(121666, _P - 2, _P)) % _P


def _is_on_curve_ed25519(compressed: bytes) -> bool:
    """Ed25519 compressed-point on-curve check. If a hash produces bytes that
    correspond to a valid curve point, it's NOT a valid PDA (we'd fail collisions
    with real ed25519 keys). PDA derivation picks the first bump for which the
    hash is *off-curve*."""
    if len(compressed) != 32:
        return False
    y = int.from_bytes(compressed, "little")
    y &= (1 << 255) - 1  # clear sign bit
    if y >= _P:
        return False
    y2 = (y * y) % _P
    num = (y2 - 1) % _P
    den = (_D * y2 + 1) % _P
    den_inv = pow(den, _P - 2, _P)
    x2 = (num * den_inv) % _P
    # Quadratic residue test: x2^((p-1)/2) ≡ 1 (mod p) iff x2 is a square mod p.
    return pow(x2, (_P - 1) // 2, _P) == 1


def find_program_address(seeds: List[bytes], program_id: bytes) -> Tuple[bytes, int]:
    """Standard Solana PDA derivation. Returns (address_bytes, bump). Raises if
    no valid bump exists (probability ~2^-256, in practice never)."""
    for bump in range(255, -1, -1):
        buf = b"".join(seeds) + bytes([bump]) + program_id + b"ProgramDerivedAddress"
        h = hashlib.sha256(buf).digest()
        if not _is_on_curve_ed25519(h):
            return h, bump
    raise ValueError("no PDA found — mathematically improbable")


def find_program_address_str(seeds: List[bytes], program_id_b58: str) -> Tuple[str, int]:
    """Convenience: same as find_program_address but with base58 program id in / out."""
    program_id = b58decode(program_id_b58)
    addr_bytes, bump = find_program_address(seeds, program_id)
    return b58encode(addr_bytes), bump
