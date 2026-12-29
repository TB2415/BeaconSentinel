"""A restart doesn't log every tag as arriving again, and a tag whose clock
moves (or restarts) is found again."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from findmy_station import eid as E
from findmy_station.adparse import parse_fhn
from findmy_station.presence import PresenceTracker
from findmy_station.service import Settings, StationService, refind_quiet
from findmy_station.station import Station
from findmy_station.storage import Store
from findmy_station.tags import Tag, TagStore

KEY = bytes(range(32))
KEY2 = bytes(range(1, 33))


def frame(key, counter):
    return parse_fhn(bytes([0x40]) + E.compute_eid(key, counter))


def _tags(tmp_path, offset=0):
    ts = TagStore(tmp_path / "tags.json")
    ts.tags = [Tag("Keys", KEY.hex(), clock_offset=offset), Tag("Bag", KEY2.hex(), clock_offset=offset)]
    ts.save()
    return ts


def _run(st, start, end, keys=(KEY, KEY2), step=2):
    for t in range(int(start), int(end), step):
        for k in keys:
            st.handle_frame("a", -60, frame(k, t), t)
        st.tick(t)


def test_restart_does_not_log_arrivals_again(tmp_path):
    now = time.time()
    store = Store(tmp_path / "s.db")
    st = Station(_tags(tmp_path), store, PresenceTracker(away_after=180), log=lambda m: None)
    _run(st, now - 600, now - 60)
    assert [e["event"] for e in store.events()] == ["arrived", "arrived"]
    # restart: a new Station on the same log; both tags are still here
    st2 = Station(TagStore(tmp_path / "tags.json"), store, PresenceTracker(away_after=180), log=lambda m: None)
    snap = {t["name"]: t for t in st2.snapshot(now)["tags"]}
    assert snap["Keys"]["present"] and snap["Bag"]["present"]
    assert abs(snap["Keys"]["since_ts"] - (now - 600)) < 5
    _run(st2, now, now + 120)
    assert [e["event"] for e in store.events()] == ["arrived", "arrived"]  # no new arrivals


def test_restart_tag_gone_leaves_at_last_sighting(tmp_path):
    now = time.time()
    store = Store(tmp_path / "s.db")
    st = Station(_tags(tmp_path), store, PresenceTracker(away_after=180), log=lambda m: None)
    _run(st, now - 3600, now - 3000)
    st2 = Station(TagStore(tmp_path / "tags.json"), store, PresenceTracker(away_after=180), log=lambda m: None)
    # Bag is heard again, Keys isn't: Keys gets a grace period, then leaves at
    # the time it was really last heard, not when the station started.
    st2.tick(now + 10)
    assert st2.presence.state("Keys").present
    _run(st2, now, now + 400, keys=(KEY2,), step=5)
    left = [e for e in store.events() if e["event"] == "left"]
    assert [e["tag"] for e in left] == ["Keys"]
    assert left[0]["ts"] < now - 2990
    assert [e["event"] for e in store.events(tag="Bag")] == ["arrived"]


def test_restart_after_left_still_says_away_for(tmp_path):
    store = Store(tmp_path / "s.db")
    store.add_event(5000, "Keys", "arrived", -60, "")
    store.add_event(6000, "Keys", "left", -80, "present for 16m")
    st = Station(_tags(tmp_path), store, PresenceTracker(arrive_hits=1), log=lambda m: None)
    assert not st.presence.state("Keys").present
    assert st.presence.sighting("Keys", -50, 6090).detail == "away for 1m 30s"


def test_restart_remembers_when_away_tags_were_last_seen(tmp_path):
    now = time.time()
    store = Store(tmp_path / "s.db")
    st = Station(_tags(tmp_path), store, PresenceTracker(away_after=180), log=lambda m: None)
    _run(st, now - 7200, now - 6600)
    st.tick(now - 3600)   # both have left
    before = {t["name"]: t["last_seen_ts"] for t in st.snapshot(now)["tags"]}
    for _ in range(2):    # and still after a second restart
        st = Station(TagStore(tmp_path / "tags.json"), store, PresenceTracker(away_after=180), log=lambda m: None)
        st.tick(now)
        for t in st.snapshot(now)["tags"]:
            assert not t["present"] and t["last_seen_ts"] == before[t["name"]] and t["last_site"] == "Main"
    assert len(store.events()) == 4   # nothing new logged


def test_restart_last_seen_after_old_readings_are_deleted(tmp_path):
    store = Store(tmp_path / "s.db")
    store.add_event(5000, "Keys", "arrived", -60, "")
    store.add_event(6000, "Keys", "left", -80, "")
    snap = {t["name"]: t for t in Station(_tags(tmp_path), store, log=lambda m: None).snapshot()["tags"]}
    assert snap["Keys"]["last_seen_ts"] == 6000
    assert snap["Bag"]["last_seen_ts"] is None   # never heard: still "never"


def test_restart_keeps_site_after_move(tmp_path):
    now = time.time()
    store = Store(tmp_path / "s.db")
    store.add_event(now - 900, "Keys", "arrived", -60, "", "Main")
    store.add_event(now - 300, "Keys", "moved", -60, "from Main to Garage", "Garage")
    st = Station(_tags(tmp_path), store, PresenceTracker(), log=lambda m: None)
    s = st.presence.state("Keys")
    assert s.present and abs(s.arrived_at - (now - 900)) < 1 and st.tag_site["Keys"] == "Garage"


def test_tag_whose_clock_moved_is_found_again(tmp_path):
    """A tag whose counter jumps (or starts again) is an 'other tracker' until
    its clock is found again; the station then follows it as before."""
    now = time.time()
    ts = _tags(tmp_path, offset=0)
    st = Station(ts, None, PresenceTracker(), log=lambda m: None)
    svc = StationService(st, Settings(), log=lambda m: None)
    svc.refind_after = 60
    st.started = now - 3600
    jump = 9 * 86400   # Keys' clock now runs 9 days ahead
    for s in range(0, 60, 2):
        st.handle_frame("a", -60, frame(KEY, int(now) + s + jump), now + s)
        st.handle_frame("b", -60, frame(KEY2, int(now) + s), now + s)
    assert st.presence.state("Keys").last_seen is None and st.observations
    quiet = svc.quiet_tags(now + 60)
    assert [t.name for t in quiet] == ["Keys"]   # Bag matches, so it isn't checked
    assert refind_quiet(st, quiet, log=lambda m: None, now=now + 60) == 1
    assert abs(ts.tags[0].clock_offset - jump) < 1300
    assert abs(TagStore(tmp_path / "tags.json").tags[0].clock_offset - jump) < 1300  # saved
    st.handle_frame("a", -60, frame(KEY, int(now) + 120 + jump), now + 120)
    assert st.presence.state("Keys").last_seen == now + 120
    assert svc.quiet_tags(now + 130) == []   # checked recently, and matching again


def test_tag_whose_counter_restarted_is_found_again(tmp_path):
    now = time.time()
    ts = _tags(tmp_path, offset=0)
    st = Station(ts, None, PresenceTracker(), log=lambda m: None)
    counter = 5 * 86400  # started counting again 5 days ago
    for s in range(0, 40, 2):
        st.handle_frame("a", -60, frame(KEY, counter + s), now + s)
    assert refind_quiet(st, [ts.tags[0]], log=lambda m: None, now=now + 40) == 1
    st.handle_frame("a", -60, frame(KEY, counter + 100), now + 100)
    assert st.presence.state("Keys").last_seen == now + 100


def test_full_search_for_missing_tag_is_not_repeated_constantly(tmp_path):
    """A tag that is out of range (or has a wrong key) gets a full clock search
    at most every half hour, not every couple of minutes."""
    from findmy_station.service import calibrate_pending
    ts = TagStore(tmp_path / "tags.json")
    ts.tags = [Tag("Away", KEY.hex())]
    st = Station(ts, None, PresenceTracker(), log=lambda m: None)
    now = time.time()
    st.handle_frame("x", -70, frame(KEY2, 1_000_000), now)   # a stranger
    logs = []
    last = {}
    calibrate_pending(st, max_years=0.01, log=logs.append, long_last=last, long_every=1800)
    assert any("full search" in m for m in logs) and "Away" in last
    logs.clear()
    calibrate_pending(st, max_years=0.01, log=logs.append, long_last=last, long_every=1800)
    assert any("quick check" in m for m in logs)
    assert not any("full search" in m for m in logs)
