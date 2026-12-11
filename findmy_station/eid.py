"""Ephemeral identifier (EID) maths for Find Hub Network trackers.

From Google's "Find Hub Network Accessory Specification":

* The tag keeps its own 32-bit seconds counter (its "beacon time counter").
  It is *not* Unix time; it is the tag's own clock.
* Every 2**K seconds (K = 10, so 1024 s, about 17 minutes) the tag derives a
  new identifier:

      data = 0xFF*11 | K | TS | 0x00*11 | K | TS     (32 bytes, TS big-endian,
                                                      low K bits of TS cleared)
      r'   = AES-ECB-256(EIK, data)
      r    = r' mod n
      R    = r * G
      EID  = x coordinate of R       (20 bytes on secp160r1, 32 on secp256r1)

* The optional "hashed flags" byte is flags XOR (last byte of SHA-256(r)).

EIK is the tag's 32-byte ephemeral identity key, which only the owner's account
holds.  Without it a rotating EID cannot be linked to a tag.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from functools import lru_cache

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .curves import CURVES, Curve, SECP160R1, scalar_mult_g

K = 10
ROTATION_SECONDS = 1 << K  # 1024


def window_start(counter: int) -> int:
    """Clear the low K bits of a beacon counter value."""
    return (counter >> K) << K


def _aes_input(ts: int) -> bytes:
    ts_b = (ts & 0xFFFFFFFF).to_bytes(4, "big")
    return b"\xff" * 11 + bytes([K]) + ts_b + b"\x00" * 11 + bytes([K]) + ts_b


def compute_r(eik: bytes, counter: int, curve: Curve = SECP160R1) -> int:
    if len(eik) != 32:
        raise ValueError("EIK must be 32 bytes (64 hex characters)")
    ts = window_start(counter)
    enc = Cipher(algorithms.AES(eik), modes.ECB()).encryptor()
    r_prime = enc.update(_aes_input(ts)) + enc.finalize()
    return int.from_bytes(r_prime, "big") % curve.n


def compute_eid(eik: bytes, counter: int, curve: Curve = SECP160R1) -> bytes:
    """Return the identifier the tag advertises while its counter is `counter`."""
    return _eid_cached(bytes(eik), window_start(counter), curve.name)


@lru_cache(maxsize=4096)
def _eid_cached(eik: bytes, ts: int, curve_name: str) -> bytes:
    curve = CURVES[curve_name]
    r = compute_r(eik, ts, curve)
    point = scalar_mult_g(curve, r)
    if point is None:  # astronomically unlikely
        return b"\x00" * curve.size
    return point[0].to_bytes(curve.size, "big")


def flags_mask(eik: bytes, counter: int, curve: Curve = SECP160R1) -> int:
    r = compute_r(eik, counter, curve)
    r_bytes = r.to_bytes((r.bit_length() + 7) // 8 or 1, "big")
    if len(r_bytes) < curve.size:
        r_bytes = r_bytes.rjust(curve.size, b"\x00")
    elif len(r_bytes) > curve.size:
        r_bytes = r_bytes[-curve.size:]
    return hashlib.sha256(r_bytes).digest()[-1]


BATTERY_LEVELS = {0: "unknown", 1: "normal", 2: "low", 3: "critical"}


@dataclass(frozen=True)
class Flags:
    battery: str
    unwanted_tracking_mode: bool


def decode_flags(hashed: int, eik: bytes, counter: int, curve: Curve = SECP160R1) -> Flags:
    """Unmask the hashed-flags byte.  The spec numbers bits from most to least
    significant, so its "bit 7" (unwanted-tracking mode) is our 0x01 and its
    "bits 5-6" (battery) are our 0x06."""
    flags = hashed ^ flags_mask(eik, counter, curve)
    return Flags(
        battery=BATTERY_LEVELS[(flags >> 1) & 0x03],
        unwanted_tracking_mode=bool(flags & 0x01),
    )


def search_counter(
    eik: bytes,
    eids: set[bytes],
    start: int,
    end: int,
    curve: Curve = SECP160R1,
    progress=None,
) -> tuple[int, bytes] | None:
    """Brute-force the tag's clock: try every rotation window in [start, end)
    and return (window_start, eid) for the first window whose identifier is in
    `eids`.  About 1-2 ms per window in pure Python; one year is ~30,800
    windows."""
    ts = window_start(max(0, start))
    total = max(1, (end - ts) // ROTATION_SECONDS)
    i = 0
    while ts < end:
        eid = _eid_uncached(eik, ts, curve)
        if eid in eids:
            return ts, eid
        ts += ROTATION_SECONDS
        i += 1
        if progress and i % 2000 == 0:
            progress(i, total)
    return None


def _eid_uncached(eik: bytes, ts: int, curve: Curve) -> bytes:
    # Calibration walks tens of thousands of windows once; keep it out of the
    # LRU cache so the cache stays useful for live matching.
    point = scalar_mult_g(curve, compute_r(eik, ts, curve))
    return b"\x00" * curve.size if point is None else point[0].to_bytes(curve.size, "big")
