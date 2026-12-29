"""The dashboard's cards, the low battery icon, and the page of trackers that
aren't yours."""
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import date, timedelta
from html.parser import HTMLParser
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from findmy_station import look, storage
from findmy_station.adparse import FhnFrame
from findmy_station.presence import PresenceTracker
from findmy_station.service import Settings
from findmy_station.station import Station
from findmy_station.storage import Store
from findmy_station.tags import Tag, TagStore
from findmy_station.web import serve

VOID = {"meta", "link", "input", "br", "path", "circle", "rect"}


class Checker(HTMLParser):
    """Every tag closed in order, and no link inside a link."""

    def __init__(self):
        super().__init__()
        self.stack = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            assert "a" not in self.stack
        if tag not in VOID:
            if tag == "option" and self.stack[-1] == "option":
                self.stack.pop()
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag not in VOID:
            assert self.stack.pop() == tag

    def handle_startendtag(self, tag, attrs):
        pass


def check(page):
    c = Checker()
    c.feed(page)
    assert c.stack == []
    # nothing is fetched from anywhere else: the station may have no internet
    assert not re.search(r"""(?:src|href|action)=["']?(?:https?:)?//""", page)
    assert "@import" not in page and "url(" not in page
    return page


@pytest.fixture
def eastern():
    storage.set_timezone("America/New_York")
    yield
    storage.set_timezone("")


def make(tmp_path, names=("Keys", "Wallet", "Bag", "Spare"), **kw):
    ts = TagStore(tmp_path / "tags.json")
    ts.tags = [Tag(n, f"{i + 1:02x}" * 32, clock_offset=None if n == "Spare" else 0) for i, n in enumerate(names)]
    ts.save()
    store = Store(tmp_path / "s.db", sighting_every=0)
    return ts, store


@contextmanager
def pages(station, store, **kw):
    httpd = serve(station, store, "127.0.0.1", 0, settings=Settings(**kw))
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        yield lambda path="/": check(urllib.request.urlopen(base + path, timeout=5).read().decode())
    finally:
        httpd.shutdown()


def cards(page):
    found = re.findall(r"<li><a class='card (\w+)' href=\"([^\"]+)\">(.*?)</a></li>", page, re.S)
    return {re.search(r"class='name'>(.*?)<", body)[1]: (kind, href, re.sub(r"<[^>]+>", " ", body), body)
            for kind, href, body in found}


def test_cards_show_each_state_and_link_to_the_tag(tmp_path):
    ts, store = make(tmp_path)
    now = time.time()
    store.add_event(now - 7260, "Keys", "arrived", -60)
    store.add_event(now - 100000, "Wallet", "arrived", -60)
    store.add_event(now - 86400 - 7500, "Wallet", "left", -80)
    st = Station(ts, store, PresenceTracker(), log=lambda m: None)
    st.smooth.values["Keys"] = -58
    with pages(st, store) as get:
        page = get()
        c = cards(page)
        assert list(c) == ["Keys", "Wallet", "Bag", "Spare"]
        assert [c[n][0] for n in c] == ["here", "away", "away", "wait"]
        # words as well as colour
        assert "Here for" in c["Keys"][2] and "2 h 1 min" in c["Keys"][2] and "Very close (-58 dBm)" in c["Keys"][2]
        assert "Away" in c["Wallet"][2] and "1 d 2 h" in c["Wallet"][2]
        assert "Never seen yet" in c["Bag"][2]
        assert "Waiting for first sighting" in c["Spare"][2]
        assert "1 of 4 here." in page and "battery" not in "".join(x[2] for x in c.values()).lower()
        assert "<h2>Arrivals and departures</h2>" in page
        for name, (_, href, _, _) in c.items():
            assert f"<h2>{name}</h2>" in get(href)


def test_odd_names_are_escaped_and_still_open(tmp_path):
    odd = """Tom's "A/B" <i>&? #1"""
    ts, store = make(tmp_path, [odd])
    with pages(Station(ts, store, log=lambda m: None), store) as get:
        page = get()
        assert "<i>" not in page
        href = re.search(r"class='card \w+' href=\"([^\"]+)\"", page)[1]
        assert "Tom&#x27;s" in get(href)


def test_no_tags_yet(tmp_path):
    ts, store = make(tmp_path, [])
    with pages(Station(ts, store, log=lambda m: None), store) as get:
        assert "No tags yet" in get()


@pytest.mark.parametrize("level,words", [("low", "Low battery"), ("critical", "Battery critical"),
                                         ("normal", None), ("unknown", None), (None, None)])
def test_low_battery_icon(tmp_path, level, words):
    ts, store = make(tmp_path)
    st = Station(ts, store, log=lambda m: None)
    st.presence.state("Keys").battery = level
    with pages(st, store) as get:
        page = get()
        _, href, text, body = cards(page)["Keys"]
        if words:
            assert words in text and look.icon(level) in body and "1 with a low battery" in page
            assert words in get(href)
        else:
            assert "battery" not in text.lower() and "low battery" not in page


def test_battery_is_remembered_after_a_restart(tmp_path):
    ts, store = make(tmp_path)
    store.add_sighting(100, "Keys", b"\1" * 20, None, -60, False, "normal")
    store.add_sighting(200, "Keys", b"\1" * 20, None, -60, False, "low")
    store.add_sighting(300, "Keys", b"\1" * 20, None, -60, False, None)   # an advert without the battery byte
    store.add_sighting(300, "Wallet", b"\2" * 20, None, -60, False, None)
    store.add_event(100, "Keys", "arrived", -60)
    store.add_event(300, "Keys", "left", -60)
    tags = {t["name"]: t for t in Station(ts, store, log=lambda m: None).snapshot()["tags"]}
    assert tags["Keys"]["battery"] == "low" and tags["Wallet"]["battery"] is None and tags["Bag"]["battery"] is None


def test_tag_pictures():
    assert look.tag_icon("Car keys") == look.tag_icon("KEYS") != look.tag_icon("Car 12")
    assert look.tag_icon("Laptop bag") == look.tag_icon("backpack_2")
    assert look.tag_icon("Monkey") == look.tag_icon("Oscar") == look.tag_icon("???")   # not a key, not a car
    assert [look.span(s) for s in (-5, 59, 60, 3600, 3660, 86400, 90000)] == [
        "under a minute", "under a minute", "1 min", "1 h", "1 h 1 min", "1 d", "1 d 1 h"]


# ------------------------------------------------------- trackers not yours
def test_others_groups_by_identifier_only(tmp_path):
    ts, store = make(tmp_path)
    a, b = b"\xaa" * 20, b"\xbb" * 20
    for t in (100, 130, 160):
        store.add_sighting(t, None, a, "x", -80 + t / 10, False, site="Main")
    store.add_sighting(150, None, a, "x", -90, False, site="Garage")
    store.add_sighting(170, None, b, "x", -70, True, site="Main")
    store.add_sighting(165, "Keys", b"\1" * 20, "x", -50, False)   # yours: not here
    total, rows = store.others(0, 1000)
    assert total == 2 and [r["eid"] for r in rows] == [b.hex(), a.hex()]
    assert rows[1] == dict(eid=a.hex(), first_ts=100, last_ts=160, readings=4, rssi=-64, separated_from_owner=False,
                           site=rows[1]["site"]) and set(rows[1]["site"].split(",")) == {"Main", "Garage"}
    assert store.others(0, 1000, separated=True)[0] == 1
    assert store.others(0, 1000, site="garage")[1][0]["readings"] == 1
    assert store.others(0, 1000, limit=1, offset=1) == (2, rows[1:])
    assert store.others(161, 170) == (0, [])   # `until` isn't included
    assert store.others_around(120, 170) == (100, 170) and store.others_around(100, 171) == (None, None)


def test_day_bounds_follow_the_clock_changes(eastern):
    hours = lambda d: (storage.day_bounds(d)[1] - storage.day_bounds(d)[0]) / 3600
    assert hours(date(2026, 3, 8)) == 23 and hours(date(2026, 11, 1)) == 25 and hours(date(2026, 12, 29)) == 24
    start, end = storage.day_bounds(date(2026, 12, 29))
    assert storage.day_of(start) == storage.day_of(end - 1) == date(2026, 12, 29)
    assert storage.short_time(start + 13 * 3600, start) == "1:00 PM"
    assert storage.short_time(start - 60, start) == "Dec 28, 11:59 PM"
    assert storage.short_time(start - 365 * 86400, start) == "Dec 29, 2025, 12:00 AM"
    with pytest.raises(ValueError):
        storage.day_bounds(date.max)


def test_others_page_explains_itself(tmp_path):
    ts, store = make(tmp_path)
    st = Station(ts, store, log=lambda m: None)
    with pages(st, store) as get:
        assert "href='/others'" in get()   # one step from the home screen
        page = get("/others")
        assert "Logging these is off" in page and "one tracker shows up as many rows" in page
        st.log_others = True
        page = get("/others")
        assert "Logging these is off" not in page and "Nothing logged yet" in page


def test_others_page_from_adverts_to_rows(tmp_path, eastern):
    """Heard, logged because the setting is on, then listed."""
    ts, store = make(tmp_path)
    st = Station(ts, store, log=lambda m: None, log_others=True)
    now = time.time()
    st.handle_frame("AA:BB", -70, FhnFrame(b"\xab" * 20, True, None), now)
    st.log_others = False
    st.handle_frame("AA:CC", -70, FhnFrame(b"\xcd" * 20, False, None), now)
    with pages(st, store) as get:
        near, log = get("/others").split("<h3>Log</h3>")
        assert "abababababab" in near and "cdcdcdcdcdcd" in near and "Separated from owner</span>" in near
        assert "abababababab" in log and "cdcdcdcdcdcd" not in log
        assert "ab" * 20 not in log and "AA:BB" not in log   # shortened, no address
        assert "1 identifier, last heard first" in log and "Logging these is off" in log


def test_others_page_days_and_pages(tmp_path, eastern):
    ts, store = make(tmp_path)
    today = storage.day_of(time.time())
    old = today - timedelta(days=5)
    start = storage.day_bounds(old)[0]
    for i in range(230):
        store.add_sighting(start + 60 * i, None, i.to_bytes(20, "big")[::-1], "x", -70, i % 10 == 0)
    st = Station(ts, store, log=lambda m: None, log_others=True)
    with pages(st, store) as get:
        page = get("/others")
        assert "Nothing to show here for this day" in page and f"day={old}" in page and "http-equiv" in page
        first = get(f"/others?day={old}")
        assert "230 identifiers" in first and "Showing 1 to 100" in first and "page=2" in first
        assert "http-equiv" not in first   # an old day doesn't change
        last = get(f"/others?day={old}&page=3")
        assert "Showing 201 to 230" in last and "page=4" not in last and "page=2" in last
        assert "23 identifiers" in get(f"/others?day={old}&show=separated")
        assert "Nothing to show" in get(f"/others?day={old}&page=99")
        for bad in ("day=yesterday", "day=9999-12-31", "page=x"):
            with pytest.raises(urllib.error.HTTPError) as err:
                get("/others?" + bad)
            assert err.value.code == 400


def test_others_page_with_sites(tmp_path):
    ts, store = make(tmp_path)
    now = time.time()
    st = Station(ts, store, log=lambda m: None, log_others=True, accept_receivers=True)
    st.handle_frame("x", -70, FhnFrame(b"\xab" * 20, False, None), now, site="Main")
    st.handle_frame("x", -70, FhnFrame(b"\xcd" * 20, False, None), now, site="<Shed>")
    with pages(st, store) as get:
        assert "&lt;Shed&gt;" in get("/others") and "<Shed>" not in get("/others")
        log = get("/others?site=%3CShed%3E").split("<h3>Log</h3>")[1]
        assert "cdcdcdcdcdcd" in log and "abababababab" not in log


def test_others_page_needs_the_login(tmp_path):
    from findmy_station.auth import hash_password
    ts, store = make(tmp_path)
    with pages(Station(ts, store, log=lambda m: None), store, web_user="a", web_password=hash_password("long enough")) as get:
        page = get("/others")   # sent to the sign-in page
        assert "Sign in" in page and "In range now" not in page and "<nav>" not in page


def test_log_from_an_older_version_opens(tmp_path):
    db = sqlite3.connect(tmp_path / "s.db")
    db.executescript("""CREATE TABLE sightings (id INTEGER PRIMARY KEY, ts REAL NOT NULL, tag TEXT, eid TEXT NOT NULL,
        address TEXT, rssi REAL, utp INTEGER NOT NULL DEFAULT 0, battery TEXT);
        INSERT INTO sightings(ts, eid, rssi) VALUES (100, 'ab', -70);""")
    db.close()
    store = Store(tmp_path / "s.db")
    assert store.others(0, 200)[1][0]["site"] is None
    plan = store.db.execute("EXPLAIN QUERY PLAN SELECT ts FROM sightings WHERE tag IS NULL AND ts > 5").fetchall()
    assert "sightings_others" in str(plan)
