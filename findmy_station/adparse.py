"""Recognise Find Hub Network (FHN / FMDN) and Fast Pair advertisements.

FHN frame, carried as 16-bit service data for UUID 0xFEAA (shared with
Eddystone, whose own frame types are 0x00-0x30):

    byte 0      frame type: 0x40 normal, 0x41 unwanted-tracking-protection mode
    bytes 1..N  ephemeral identifier (20 bytes secp160r1, 32 bytes secp256r1)
    byte N+1    hashed flags (optional)

Fast Pair uses service data UUID 0xFE2C; a 3-byte payload is the model ID that
a tag shows while it is in pairing mode.
"""

from __future__ import annotations

from dataclasses import dataclass

FHN_UUID16 = 0xFEAA
FAST_PAIR_UUID16 = 0xFE2C
FRAME_NORMAL = 0x40
FRAME_UTP = 0x41


def uuid16_to_128(u: int) -> str:
    return f"0000{u:04x}-0000-1000-8000-00805f9b34fb"


FHN_UUID = uuid16_to_128(FHN_UUID16)
FAST_PAIR_UUID = uuid16_to_128(FAST_PAIR_UUID16)


@dataclass(frozen=True)
class FhnFrame:
    eid: bytes
    unwanted_tracking_mode: bool  # frame type 0x41
    hashed_flags: int | None

    @property
    def curve_name(self) -> str:
        return "secp160r1" if len(self.eid) == 20 else "secp256r1"


def parse_fhn(payload: bytes) -> FhnFrame | None:
    if not payload or payload[0] not in (FRAME_NORMAL, FRAME_UTP):
        return None
    body = payload[1:]
    for size in (32, 20):
        if len(body) in (size, size + 1):
            eid = bytes(body[:size])
            flags = body[size] if len(body) == size + 1 else None
            return FhnFrame(eid, payload[0] == FRAME_UTP, flags)
    return None


def parse_fast_pair_model(payload: bytes) -> str | None:
    """Model ID (hex) when a tag is discoverable, otherwise None."""
    if len(payload) == 3:
        return payload.hex().upper()
    return None


def _norm_uuid(key) -> str:
    s = str(key).lower()
    if len(s) == 4:
        return uuid16_to_128(int(s, 16))
    return s


def from_service_data(service_data: dict) -> tuple[FhnFrame | None, str | None]:
    """Parse a bleak-style {uuid: bytes} dict."""
    fhn = fp = None
    for key, value in (service_data or {}).items():
        u = _norm_uuid(key)
        if u == FHN_UUID:
            fhn = parse_fhn(bytes(value))
        elif u == FAST_PAIR_UUID:
            fp = parse_fast_pair_model(bytes(value))
    return fhn, fp


def service_data_from_raw(adv: bytes) -> dict[str, bytes]:
    """Pull 16-bit service data (AD type 0x16) out of a raw advertisement, e.g.
    one captured with btmon or `hcitool lescan --duplicates`."""
    out: dict[str, bytes] = {}
    i = 0
    while i < len(adv):
        length = adv[i]
        if length == 0 or i + 1 + length > len(adv):
            break
        ad_type = adv[i + 1]
        data = adv[i + 2 : i + 1 + length]
        if ad_type == 0x16 and len(data) >= 2:
            out[uuid16_to_128(int.from_bytes(data[:2], "little"))] = bytes(data[2:])
        i += 1 + length
    return out


def build_fhn_advert(eid: bytes, utp: bool = False, hashed_flags: int | None = None) -> bytes:
    """Build a raw advertisement as a tag would send it (used by tests/demo)."""
    payload = bytes([FRAME_UTP if utp else FRAME_NORMAL]) + eid
    if hashed_flags is not None:
        payload += bytes([hashed_flags])
    svc = FHN_UUID16.to_bytes(2, "little") + payload
    return bytes([0x02, 0x01, 0x06, len(svc) + 1, 0x16]) + svc
