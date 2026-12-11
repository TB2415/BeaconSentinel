"""Hardware-free demo: two simulated tags and a stranger's tracker, played
through the real station pipeline on a fast-forwarded clock."""

from __future__ import annotations

import os
import random
import tempfile
from pathlib import Path

from .adparse import build_fhn_advert, service_data_from_raw
from .calibrate import calibrate_tag
from .curves import SECP160R1
from .eid import compute_eid, flags_mask
from .presence import PresenceTracker
from .storage import Store
from .station import Station
from .tags import Tag, TagStore


class SimTag:
    """Behaves like a real tag: own clock, rotating identifier, hashed flags."""

    def __init__(self, eik: bytes, counter_at_start: int, start: float, battery_bits: int = 0b01):
        self.eik = eik
        self.offset = counter_at_start - int(start)
        self.battery_bits = battery_bits

    def advert(self, now: float) -> bytes:
        counter = int(now) + self.offset
        eid = compute_eid(self.eik, counter, SECP160R1)
        flags = (self.battery_bits << 1) ^ flags_mask(self.eik, counter, SECP160R1)
        return build_fhn_advert(eid, utp=False, hashed_flags=flags)


def run_demo(log=print) -> None:
    rnd = random.Random(7)
    start = 1_765_000_000.0  # a fixed moment so the demo is repeatable
    keys = Tag("Keys", os.urandom(32).hex())
    backpack = Tag("Backpack", os.urandom(32).hex())
    sim = {
        "Keys": SimTag(keys.key, counter_at_start=41_000_000, start=start),   # ~475 days since provisioning
        "Backpack": SimTag(backpack.key, counter_at_start=9_500_000, start=start, battery_bits=0b10),
    }
    stranger = SimTag(os.urandom(32), counter_at_start=123_456, start=start)

    tmp = Path(tempfile.mkdtemp(prefix="findmy-demo-"))
    tag_store = TagStore(tmp / "tags.json")
    tag_store.tags += [keys, backpack]
    store = Store(tmp / "station.db", sighting_every=60)
    st = Station(tag_store, store, PresenceTracker(away_after=180), log=lambda m: log("   " + m))

    # 1. Calibration: hear the tags for a minute, then search their clocks.
    log("1) Listening for a minute so the station can work out each tag's clock...")
    for s in range(0, 60, 2):
        now = start + s
        for t in sim.values():
            st.handle_service_data("AA:BB:CC:00:00:01", -60, service_data_from_raw(t.advert(now)), now)
    for tag in tag_store.tags:
        off = calibrate_tag(tag.key, st.observations, max_years=2, now=start + 60, log=lambda m: log("   " + m))
        tag.clock_offset = off
        true = sim[tag.name].offset
        log(f"   {tag.name}: clock found, off by {abs(off - true)} s (tolerance is ~3,000 s)")

    # 2. A day in fast-forward.  Backpack stays; Keys leaves for 2 h and returns.
    log("2) Playing 4 hours in fast-forward (one advert per tag every ~2 s, 40% of packets lost)...")
    t0 = start + 120
    for s in range(0, 4 * 3600, 2):
        now = t0 + s
        keys_here = not (3600 <= s < 3 * 3600)
        for name, t in sim.items():
            if name == "Keys" and not keys_here:
                continue
            if rnd.random() < 0.4:
                continue
            rssi = (-58 if name == "Keys" else -75) + rnd.gauss(0, 4)
            st.handle_service_data("random-addr", rssi, service_data_from_raw(t.advert(now)), now)
        if 1800 <= s < 2400 and rnd.random() < 0.5:  # someone walks past with their tracker
            st.handle_service_data("passer-by", -88, service_data_from_raw(stranger.advert(now)), now)
        if s % 10 == 0:
            st.tick(now)

    snap = st.snapshot(t0 + 4 * 3600)
    log("3) Now:")
    for t in snap["tags"]:
        log(f"   {t['name']:<10} {'here' if t['present'] else 'away'}, ~{t['distance_m']} m ({t['proximity']}), battery {t['battery']}")
    log(f"   Log saved to {tmp / 'station.db'}")


def setup_gui_demo(data_dir: Path):
    """Create two calibrated demo tags in `data_dir` and return an async
    feeder that plays them in real time: Backpack stays put, Keys leaves for a
    minute every other minute, and a stranger's tracker walks past now and
    then.  Use with StationService(feeder=...)."""
    import asyncio
    import time as _time

    from .tags import Tag, TagStore

    now = _time.time()
    keys_eik, bag_eik = os.urandom(32), os.urandom(32)
    sim = {
        "Keys": SimTag(keys_eik, counter_at_start=41_000_000, start=now),
        "Backpack": SimTag(bag_eik, counter_at_start=9_500_000, start=now, battery_bits=0b10),
    }
    stranger = SimTag(os.urandom(32), counter_at_start=123_456, start=now)
    store = TagStore(Path(data_dir) / "tags.json")
    store.tags = [Tag("Keys", keys_eik.hex(), clock_offset=sim["Keys"].offset),
                  Tag("Backpack", bag_eik.hex(), clock_offset=sim["Backpack"].offset)]
    store.save()
    rnd = random.Random()
    t_start = now

    async def feeder(station, stop, on_tick=None):
        last_tick = 0.0
        while not stop.is_set():
            t = _time.time()
            phase = (t - t_start) % 120
            for name, tag in sim.items():
                if name == "Keys" and phase >= 60:
                    continue
                if rnd.random() < 0.3:
                    continue
                rssi = (-57 if name == "Keys" else -76) + rnd.gauss(0, 3)
                station.handle_service_data("demo", rssi, service_data_from_raw(tag.advert(t)), t)
            if 20 <= phase < 50:
                station.handle_service_data("passer-by", -89 + rnd.gauss(0, 2),
                                            service_data_from_raw(stranger.advert(t)), t)
            if t - last_tick >= 2:
                station.tick(t)
                if on_tick:
                    on_tick()
                last_tick = t
            try:
                await asyncio.wait_for(stop.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass

    return feeder
