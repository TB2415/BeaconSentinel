"""Owned tags (name + key) and matching advertised identifiers to them."""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .curves import CURVE_BY_EID_LEN, CURVES
from .eid import ROTATION_SECONDS, compute_eid, decode_flags, window_start
from .adparse import FhnFrame

# How many rotation windows either side of the predicted one to try.  Covers
# clock drift and the 1-204 s randomised rotation delay.  3 -> about +-51 min.
DEFAULT_WINDOW_SLACK = 3


@dataclass
class Tag:
    name: str
    eik: str  # 64 hex chars
    curve: str = "auto"  # auto | secp160r1 | secp256r1
    clock_offset: int | None = None  # tag counter minus Unix time, once known
    notes: str = ""
    paired: int | None = None  # Unix time the tag was paired, if known; a calibration hint

    @property
    def key(self) -> bytes:
        return bytes.fromhex(self.eik)

    def counter_now(self, now: float) -> int | None:
        if self.clock_offset is None:
            return None
        return int(now) + self.clock_offset


def normalise_eik(text: str) -> str:
    """Accept the 32-byte identity key as hex (any case, with or without 0x,
    spaces, colons or dashes) or as base64 / base64url, and return 64 hex chars.
    Error messages never repeat the key itself."""
    s = (text or "").strip().strip("'\"")
    if not s:
        raise ValueError("no key given")
    if re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", s):
        raise ValueError("that looks like the tag's device ID (the code GoogleFindMyTools lists next to "
                         "each tracker's name), not its identity key. Use tools/export_keys.py to get the keys.")
    candidates = []
    # hex, possibly with separators
    h = re.sub(r"[\s:\-,]", "", s)
    if h[:2].lower() == "0x":
        h = h[2:]
    if re.fullmatch(r"[0-9a-fA-F]+", h) and len(h) % 2 == 0:
        candidates.append(bytes.fromhex(h))
    # base64 / base64url
    b = re.sub(r"\s", "", s)
    if re.fullmatch(r"[A-Za-z0-9+/_\-]+=*", b):
        for decode in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                candidates.append(decode(b + "=" * (-len(b) % 4)))
            except (binascii.Error, ValueError):
                pass
    # a key embedded in a longer line, e.g. "EIK: <key>"
    for m in re.findall(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])", s):
        candidates.append(bytes.fromhex(m))
    for raw in candidates:
        if len(raw) == 32:
            return raw.hex()
    sizes = sorted({len(c) for c in candidates})
    if sizes:
        raise ValueError(
            f"that decodes to {' or '.join(map(str, sizes))} bytes, but the identity key is 32 bytes "
            "(64 hex characters). It may be a different key, such as an account key or an encrypted key.")
    raise ValueError("that isn't hex or base64. The identity key is 32 bytes: 64 hex characters "
                     "or 44 base64 characters.")


class TagStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.tags: list[Tag] = []
        if self.path.exists():
            data = json.loads(self.path.read_text())
            known = set(Tag.__dataclass_fields__)
            self.tags = [Tag(**{k: v for k, v in t.items() if k in known}) for t in data.get("tags", [])]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"tags": [asdict(t) for t in self.tags]}, indent=2))
        try:
            os.chmod(tmp, 0o600)  # the keys are secrets
        except OSError:
            pass
        os.replace(tmp, self.path)

    def get(self, name: str) -> Tag | None:
        for t in self.tags:
            if t.name.lower() == name.lower():
                return t
        return None

    def add(self, tag: Tag) -> None:
        if self.get(tag.name):
            raise ValueError(f"a tag called {tag.name!r} already exists")
        self.tags.append(tag)

    def remove(self, name: str) -> bool:
        t = self.get(name)
        if t:
            self.tags.remove(t)
        return t is not None


@dataclass
class Match:
    tag: Tag
    window: int  # tag counter value at the start of the matched window
    battery: str | None
    unwanted_tracking_mode: bool
    offset_changed: bool = False


def _curve_for(tag: Tag, eid: bytes):
    if tag.curve != "auto":
        c = CURVES[tag.curve]
        return c if c.size == len(eid) else None
    return CURVE_BY_EID_LEN.get(len(eid))


class Matcher:
    def __init__(self, tags: list[Tag], slack: int = DEFAULT_WINDOW_SLACK):
        self.tags = tags
        self.slack = slack

    def match(self, frame: FhnFrame, now: float | None = None) -> Match | None:
        now = time.time() if now is None else now
        for tag in self.tags:
            curve = _curve_for(tag, frame.eid)
            if curve is None or tag.clock_offset is None:
                continue
            predicted = tag.counter_now(now)
            base = window_start(predicted)
            # try the predicted window first, then spread outwards
            for d in sorted(range(-self.slack, self.slack + 1), key=abs):
                ts = base + d * ROTATION_SECONDS
                if ts < 0:
                    continue
                if compute_eid(tag.key, ts, curve) != frame.eid:
                    continue
                changed = self._realign(tag, ts, predicted)
                battery = None
                utp = frame.unwanted_tracking_mode
                if frame.hashed_flags is not None:
                    fl = decode_flags(frame.hashed_flags, tag.key, ts, curve)
                    battery = fl.battery
                    utp = utp or fl.unwanted_tracking_mode
                return Match(tag, ts, battery, utp, changed)
        return None

    @staticmethod
    def _realign(tag: Tag, ts: int, predicted: int) -> bool:
        """Nudge the stored clock offset when the tag has drifted out of the
        predicted window.  A tag switches identifier 1-204 s after a window
        boundary, so lagging by up to ~300 s is normal and left alone."""
        if predicted < ts:
            shift = ts - predicted
        elif predicted > ts + ROTATION_SECONDS + 300:
            shift = (ts + ROTATION_SECONDS + 300) - predicted
        else:
            return False
        tag.clock_offset += shift
        return True
