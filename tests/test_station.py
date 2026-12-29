import json
import os
import random
import socket
import sys
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from findmy_station import eid as E
from findmy_station.adparse import (FHN_UUID, build_fhn_advert, from_service_data, parse_fhn,
                                    service_data_from_raw)
from findmy_station.calibrate import Observation, calibrate_tag
from findmy_station.curves import SECP160R1, SECP256R1, scalar_mult_g
from findmy_station.presence import PresenceTracker
from findmy_station.proximity import estimate_distance, proximity_label
from findmy_station.scanner import make_callback
from findmy_station.station import Station
from findmy_station.storage import Store
from findmy_station.tags import Matcher, Tag, TagStore, normalise_eik

KEY = bytes(range(32))


# ---------------------------------------------------------------- curve maths
@pytest.mark.parametrize("curve", [SECP160R1, SECP256R1])
def test_generator_on_curve_and_order(curve):
    assert curve.contains(curve.gx, curve.gy)
    assert scalar_mult_g(curve, curve.n) is None
    assert scalar_mult_g(curve, 1) == (curve.gx, curve.gy)
    x, y = scalar_mult_g(curve, 123456789)
    assert curve.contains(x, y)


@pytest.mark.parametrize("curve_name", ["secp160r1", "secp256r1"])
def test_scalar_mult_matches_ecdsa_library(curve_name):
    ecdsa = pytest.importorskip("ecdsa")
    ref = {"secp160r1": ecdsa.curves.SECP160r1, "secp256r1": ecdsa.curves.NIST256p}[curve_name]
    ours = SECP160R1 if curve_name == "secp160r1" else SECP256R1
    rnd = random.Random(1)
    for _ in range(25):
        k = rnd.randrange(1, ours.n)
        P = ref.generator * k
        assert scalar_mult_g(ours, k) == (P.x(), P.y())


def test_secp256_scalar_mult_matches_cryptography():
    from cryptography.hazmat.primitives.asymmetric import ec
    k = 0x1234567890ABCDEF1234567890ABCDEF
    pub = ec.derive_private_key(k, ec.SECP256R1()).public_key().public_numbers()
    assert scalar_mult_g(SECP256R1, k) == (pub.x, pub.y)


# ----------------------------------------------------------------- EID maths
def test_aes_input_layout():
    data = E._aes_input(0x12345400)
    assert data == bytes([0xFF] * 11 + [10, 0x12, 0x34, 0x54, 0x00] + [0] * 11 + [10, 0x12, 0x34, 0x54, 0x00])


def test_eid_constant_within_window_and_rotates():
    a = E.compute_eid(KEY, 5 * 1024)
    assert len(a) == 20
    assert E.compute_eid(KEY, 5 * 1024 + 1023) == a  # low 10 bits cleared
    assert E.compute_eid(KEY, 6 * 1024) != a
    assert len(E.compute_eid(KEY, 0, SECP256R1)) == 32


def test_eid_is_x_of_r_times_g():
    r = E.compute_r(KEY, 4096)
    assert 0 < r < SECP160R1.n
    x, y = scalar_mult_g(SECP160R1, r)
    assert E.compute_eid(KEY, 4096) == x.to_bytes(20, "big")


@pytest.mark.parametrize("bits,battery,utp", [(0b000, "unknown", False), (0b010, "normal", False),
                                              (0b100, "low", False), (0b111, "critical", True)])
def test_flags_roundtrip(bits, battery, utp):
    hashed = bits ^ E.flags_mask(KEY, 77777)
    f = E.decode_flags(hashed, KEY, 77777)
    assert (f.battery, f.unwanted_tracking_mode) == (battery, utp)


# ------------------------------------------------------------ advert parsing
def test_parse_raw_advert_roundtrip():
    eid = E.compute_eid(KEY, 1024)
    raw = build_fhn_advert(eid, utp=True, hashed_flags=0x5A)
    assert raw[:3] == bytes([0x02, 0x01, 0x06]) and raw[3] == 0x19 and raw[5:7] == bytes([0xAA, 0xFE])
    frame, model = from_service_data(service_data_from_raw(raw))
    assert frame.eid == eid and frame.unwanted_tracking_mode and frame.hashed_flags == 0x5A
    assert model is None


def test_parse_variants():
    assert parse_fhn(bytes([0x40]) + bytes(20)).hashed_flags is None          # flags byte omitted
    assert parse_fhn(bytes([0x40]) + bytes(32) + b"\x01").curve_name == "secp256r1"
    assert parse_fhn(bytes([0x10, 0x00]) + b"\x03example") is None              # Eddystone-URL
    assert parse_fhn(bytes([0x40]) + bytes(5)) is None
    frame, model = from_service_data({"feaa": bytes([0x40]) + bytes(20), "fe2c": b"\x12\x34\x56"})
    assert frame is not None and model == "123456"


def test_normalise_eik():
    import base64
    key = bytes(range(32))
    assert normalise_eik("0x" + "AB" * 32) == "ab" * 32
    assert normalise_eik(":".join(f"{b:02X}" for b in key)) == key.hex()
    assert normalise_eik(base64.b64encode(key).decode()) == key.hex()
    assert normalise_eik(base64.urlsafe_b64encode(key).decode().rstrip("=")) == key.hex()
    assert normalise_eik("EIK: " + key.hex()) == key.hex()
    with pytest.raises(ValueError, match="2 bytes"):
        normalise_eik("abcd")
    with pytest.raises(ValueError, match="16 bytes"):
        normalise_eik(base64.b64encode(bytes(16)).decode())
    with pytest.raises(ValueError) as e:
        normalise_eik("not a key!")
    assert "not a key" not in str(e.value)


# ----------------------------------------------------------------- matching
def frame_for(key, counter, curve=SECP160R1):
    return parse_fhn(bytes([0x40]) + E.compute_eid(key, counter, curve))


def test_matcher_tolerates_drift_and_realigns():
    now = 1_700_000_000
    true_offset = 50_000_000 - now
    tag = Tag("Keys", KEY.hex(), clock_offset=true_offset + 2000)  # 2000 s wrong
    m = Matcher([tag]).match(frame_for(KEY, now + true_offset), now)
    assert m and m.tag is tag and m.offset_changed
    assert abs(tag.clock_offset - true_offset) < 1500


def test_matcher_rejects_other_keys_and_far_windows():
    now = 1_700_000_000
    tag = Tag("Keys", KEY.hex(), clock_offset=0)
    assert Matcher([tag]).match(frame_for(os.urandom(32), now), now) is None
    assert Matcher([tag]).match(frame_for(KEY, now + 10 * 1024), now) is None
    assert Matcher([Tag("x", KEY.hex())]).match(frame_for(KEY, now), now) is None  # uncalibrated


def test_matcher_secp256():
    tag = Tag("Big", KEY.hex(), clock_offset=0)
    assert Matcher([tag]).match(frame_for(KEY, 99_999, SECP256R1), 99_999)


def test_calibrate_finds_clock():
    now = 1_700_000_000.0
    counter = 3_000_000  # ~35 days since provisioning
    eid = E.compute_eid(KEY, counter)
    obs = {eid: Observation(now, now + 60), os.urandom(20): Observation(now, now)}
    off = calibrate_tag(KEY, obs, max_years=0.2, now=now, workers=2, log=lambda m: None)
    assert off is not None and abs(off - (counter - now)) < 1300
    assert calibrate_tag(os.urandom(32), obs, max_years=0.05, now=now, workers=2, log=lambda m: None) is None


# ------------------------------------------------------------ presence/proximity
def test_presence_arrive_and_leave():
    p = PresenceTracker(away_after=180, arrive_hits=2, min_rssi=-90)
    assert p.sighting("k", -60, 0) is None
    ev = p.sighting("k", -60, 5)
    assert ev.kind == "arrived" and ev.time == 0
    assert p.sighting("k", -95, 100) is None  # too weak to count
    assert p.tick(150) == []
    (left,) = p.tick(186)
    assert left.kind == "left" and left.time == 5
    assert p.sighting("k", -60, 300) is None  # needs two hits again


def test_proximity():
    assert estimate_distance(-60) == 1.0
    assert estimate_distance(-80) > estimate_distance(-70) > 1
    assert proximity_label(-58) == "very close" and proximity_label(-95) == "edge of range"


# --------------------------------------------------------- station end to end
def _station(tmp_path, **kw):
    ts = TagStore(tmp_path / "tags.json")
    ts.add(Tag("Keys", KEY.hex(), clock_offset=0))
    ts.save()
    assert oct(os.stat(tmp_path / "tags.json").st_mode)[-3:] == "600"
    store = Store(tmp_path / "db.sqlite", sighting_every=30)
    return Station(ts, store, PresenceTracker(away_after=120), log=lambda m: None, **kw), store


def test_station_logs_arrival_departure_and_hook(tmp_path):
    out = tmp_path / "hook.txt"
    hook = f'{sys.executable} -c "import os;open(r\'{out}\',\'a\').write(os.environ[\'FINDMY_TAG\']+\' \'+os.environ[\'FINDMY_EVENT\']+chr(10))"'
    st, store = _station(tmp_path, on_event=hook)
    t0 = 1_700_000_000
    stranger = os.urandom(32)
    cb = make_callback(st)
    for s in range(0, 600, 2):
        adv = SimpleNamespace(rssi=-65, service_data={FHN_UUID: build_fhn_advert(E.compute_eid(KEY, t0 + s))[7:]})
        st.handle_service_data("addr", adv.rssi, adv.service_data, t0 + s)
        st.handle_frame("other", -90, frame_for(stranger, t0 + s), t0 + s)
        st.tick(t0 + s)
    for s in range(600, 800, 5):
        st.tick(t0 + s)
    kinds = [e["event"] for e in reversed(store.events())]
    assert kinds == ["arrived", "left"]
    assert store.events()[0]["detail"].startswith("present for 9m")
    snap = st.snapshot(t0 + 300)
    assert snap["tags"][0]["name"] == "Keys" and len(snap["other_trackers"]) == 1
    n_sight = store.db.execute("SELECT count(*) FROM sightings").fetchone()[0]
    assert 15 <= n_sight <= 25  # throttled, and the stranger is not logged by default
    for _ in range(50):
        if out.exists() and out.read_text().count("\n") == 2:
            break
        time.sleep(0.1)
    assert out.read_text().splitlines() == ["Keys arrived", "Keys left"]
    csv_path = tmp_path / "events.csv"
    assert store.export_events_csv(csv_path) == 2
    assert csv_path.read_text().splitlines()[0] == "id,time,tag,event,rssi,detail,site"


def test_bleak_callback_ignores_non_findhub(tmp_path):
    st, _ = _station(tmp_path)
    cb = make_callback(st)
    dev = SimpleNamespace(address="AA")
    cb(dev, SimpleNamespace(rssi=-50, service_data={"0000fe2c-0000-1000-8000-00805f9b34fb": b"\x01\x02\x03"}))
    cb(dev, SimpleNamespace(rssi=-50, service_data={}))
    assert st.adverts == 0
    cb(dev, SimpleNamespace(rssi=-50, service_data={FHN_UUID: bytes([0x40]) + E.compute_eid(KEY, 10)}))
    assert st.adverts == 1


def test_status_page(tmp_path):
    from findmy_station.web import serve
    st, store = _station(tmp_path)
    store.add_event(1_700_000_000, "Keys <b>", "arrived", -60)
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    httpd = serve(st, store, "127.0.0.1", port)
    try:
        status = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status"))
        assert status["tags"][0]["name"] == "Keys"
        page = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode()
        assert "Keys &lt;b&gt;" in page and "<b>" not in page.split("<body>")[1].split("Keys")[0][-5:]
        ev = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/events"))
        assert ev[0]["event"] == "arrived"
    finally:
        httpd.shutdown()


def test_run_auto_calibration(tmp_path):
    from types import SimpleNamespace as NS
    from findmy_station.cli import _calibrate_pending
    ts = TagStore(tmp_path / "tags.json")
    ts.add(Tag("Keys", KEY.hex()))
    st = Station(ts, None, log=lambda m: None)
    now = time.time()
    counter = 2_000_000
    for s in range(0, 60, 2):
        st.handle_frame("a", -60, frame_for(KEY, counter + s), now + s)
    assert st.observations and ts.tags[0].clock_offset is None
    n = _calibrate_pending(st, NS(max_years=0.1, added=None), log=lambda m: None)
    assert n == 1
    assert TagStore(tmp_path / "tags.json").tags[0].clock_offset is not None  # saved
    st.handle_frame("a", -60, frame_for(KEY, counter + 120), now + 120)
    assert st.presence.state("Keys").hits  # now recognised


def test_uuid_is_explained_as_device_id():
    import pytest
    from findmy_station.tags import normalise_eik
    with pytest.raises(ValueError, match="device ID"):
        normalise_eik("1234abcd-12ab-34cd-56ef-1234567890ab")


def test_import_keys(tmp_path, capsys):
    import json
    from findmy_station.cli import build_parser
    from findmy_station.tags import TagStore
    k1, k2 = "11" * 32, "22" * 32
    src = tmp_path / "findmy-keys.json"
    src.write_text(json.dumps({"format": "findmy-station-keys/1", "tags": [
        {"name": "Keys", "eik": k1, "paired": 1700000000},
        {"name": "Bag", "eik": "not a key", "paired": None},
    ]}))
    data = tmp_path / "data"
    args = build_parser().parse_args(["--data-dir", str(data), "import-keys", str(src)])
    args.func(args)
    ts = TagStore(data / "tags.json")
    assert [(t.name, t.eik, t.paired) for t in ts.tags] == [("Keys", k1, 1700000000)]
    # re-import with a new key resets the clock
    ts.tags[0].clock_offset = 5; ts.save()
    src.write_text(json.dumps({"tags": [{"name": "keys", "eik": k2}]}))
    args.func(args)
    t = TagStore(data / "tags.json").tags[0]
    assert t.eik == k2 and t.clock_offset is None and t.paired == 1700000000
    assert "New key (the station will find its clock again): Keys" in capsys.readouterr().out
    # the same key again keeps the clock and says so
    ts = TagStore(data / "tags.json"); ts.tags[0].clock_offset = 7; ts.save()
    args.func(args)
    assert TagStore(data / "tags.json").tags[0].clock_offset == 7
    assert "Key unchanged: Keys" in capsys.readouterr().out


def test_candidate_range_stages():
    from findmy_station.calibrate import candidate_ranges
    q = candidate_ranges(1e9, 3, 9e8, "quick")
    l = candidate_ranges(1e9, 3, 9e8, "long")
    assert len(q) == 2 and len(l) == 1 and candidate_ranges(1e9, 3, 9e8) == q + l


def test_arrival_says_how_long_it_was_away(tmp_path):
    from findmy_station.presence import PresenceTracker
    from findmy_station.station import Station
    from findmy_station.storage import Store
    from findmy_station.tags import Tag, TagStore
    p = PresenceTracker(away_after=60, arrive_hits=1)
    assert p.sighting("Keys", -50, 1000).detail == ""          # first arrival: nothing to compare
    left = p.tick(1100)[0]
    assert left.kind == "left" and left.time == 1000
    back = p.sighting("Keys", -50, 1000 + 725)
    assert back.kind == "arrived" and back.detail == "away for 12m 05s"
    p.tick(10_000)
    assert p.sighting("Keys", -50, 1725 + 2 * 86400 + 3 * 3600).detail == "away for 2d 3h"
    # after a restart the last departure comes from the log
    store = Store(tmp_path / "s.db")
    store.add_event(5000, "Keys", "left", -80, "present for 1m")
    ts = TagStore(tmp_path / "t.json"); ts.tags = [Tag("Keys", "11" * 32, clock_offset=0)]
    st = Station(ts, store, PresenceTracker(arrive_hits=1))
    assert st.presence.sighting("Keys", -50, 5090).detail == "away for 1m 30s"
