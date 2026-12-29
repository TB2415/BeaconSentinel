import hashlib
import hmac
import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from findmy_station.presence import PresenceTracker
from findmy_station.service import Settings, StationService
from findmy_station.station import Station
from findmy_station.storage import Store
from findmy_station.tags import Tag, TagStore
from findmy_station.web import serve


@pytest.fixture
def setup(tmp_path):
    ts = TagStore(tmp_path / "tags.json")
    ts.tags = [Tag("Keys", "11" * 32, clock_offset=0, paired=1700000000, notes="blue fob"),
               Tag("Car 12", "22" * 32)]
    store = Store(tmp_path / "station.db", sighting_every=0)
    now = time.time()
    store.add_event(now - 3 * 3600, "Keys", "arrived", -60)
    store.add_event(now - 2 * 3600, "Keys", "left", -80, "present for 1h 0m")
    store.add_event(now - 600, "Keys", "arrived", -55)
    store.add_event(now - 500, "Car 12", "arrived", -70)
    store.add_sighting(now - 60, "Keys", b"\x01" * 20, "AA", -58, False, "normal")
    station = Station(ts, store, PresenceTracker())
    return ts, store, station, now


def get(port, path, token=None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status, r.headers.get("Content-Type"), r.read().decode()


def test_store_filters_stats_and_prune(setup):
    ts, store, station, now = setup
    assert [e["tag"] for e in store.events(tag="keys", event="arrived")] == ["Keys", "Keys"]
    first_id = store.events(after_id=0, limit=1)[0]["id"]
    assert [e["id"] for e in store.events(after_id=first_id)] == [first_id + 1, first_id + 2, first_id + 3]
    st = store.tag_stats("Keys", now)
    assert st["visits_24h"] == 2 and 1.1 < st["hours_here_24h"] < 1.3
    store.add_sighting(now - 40 * 86400, "Keys", b"\x02" * 20, "AA", -70, False)
    store.add_event(now - 400 * 86400, "Keys", "left", -90)
    assert store.prune(now, keep_sightings_days=30, keep_events_days=0) == (0, 1)
    assert store.prune(now, keep_sightings_days=30, keep_events_days=365) == (1, 0)


def test_service_prunes_hourly(setup):
    ts, store, station, now = setup
    store.add_sighting(now - 40 * 86400, "Keys", b"\x02" * 20, "AA", -70, False)
    svc = StationService(station, Settings(keep_sightings_days=30), log=lambda m: None)
    svc.maybe_prune(now)
    assert store.counts()["sightings"] == 1
    store.add_sighting(now - 41 * 86400, "Car 12", b"\x03" * 20, "BB", -70, False)
    svc.maybe_prune(now + 60)  # within the hour: nothing
    assert store.counts()["sightings"] == 2


def test_pages_and_api(setup):
    ts, store, station, now = setup
    httpd = serve(station, store, "127.0.0.1", 0)
    port = httpd.server_address[1]
    try:
        _, ctype, body = get(port, "/?tag=Car+12")
        assert "text/html" in ctype and 'href="/tag/Car%2012"' in body
        assert body.count("</svg>arrived</span>") == 1  # filtered to Car 12
        _, _, body = get(port, "/tag/Car%2012")
        assert "Car 12" in body and "not found yet" in body
        _, _, body = get(port, "/tag/keys")
        assert "blue fob" in body and "Recent signal readings" in body and "11" * 32 not in body
        tags = json.loads(get(port, "/api/tags")[2])
        assert [t["name"] for t in tags] == ["Keys", "Car 12"] and all("eik" not in t for t in tags)
        one = json.loads(get(port, "/api/tags/Keys")[2])
        assert one["stats"]["visits_7d"] == 2 and len(one["recent_events"]) == 3
        ev = json.loads(get(port, "/api/events?event=left")[2])
        assert len(ev) == 1 and ev[0]["detail"].startswith("present")
        assert len(json.loads(get(port, f"/api/events?since={now - 700:.0f}")[2])) == 2
        _, ctype, csv = get(port, "/api/events.csv?tag=Keys")
        assert "text/csv" in ctype and csv.splitlines()[0].startswith("id,time,tag") and len(csv.splitlines()) == 4
        assert len(json.loads(get(port, "/api/sightings?tag=Keys")[2])) == 1
        with pytest.raises(urllib.error.HTTPError) as e:
            get(port, "/api/events?since=yesterday")
        assert e.value.code == 400
        with pytest.raises(urllib.error.HTTPError) as e:
            get(port, "/tag/Nope")
        assert e.value.code == 404
    finally:
        httpd.shutdown()


def test_api_token(setup):
    ts, store, station, now = setup
    httpd = serve(station, store, "127.0.0.1", 0, api_token="s3cret", cors="http://erp.lan")
    port = httpd.server_address[1]
    try:
        assert get(port, "/api/health")[0] == 200
        with pytest.raises(urllib.error.HTTPError) as e:
            get(port, "/api/tags")
        assert e.value.code == 401
        with pytest.raises(urllib.error.HTTPError):
            get(port, "/api/tags", token="wrong")
        assert get(port, "/api/tags", token="s3cret")[0] == 200
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/tags", method="OPTIONS")
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.status == 204 and r.headers["Access-Control-Allow-Origin"] == "http://erp.lan"
    finally:
        httpd.shutdown()


def test_webhook_signed_delivery(setup):
    ts, store, station, now = setup
    got = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            got.append((body, self.headers.get("X-Findmy-Signature")))
            self.send_response(204)
            self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    from findmy_station.webhook import Webhook
    station.webhook = Webhook(f"http://127.0.0.1:{srv.server_address[1]}/hook", "k", log=lambda m: None)
    from findmy_station.presence import Event
    station._emit(Event(tag="Keys", kind="left", time=now, rssi=-70.4, detail="present for 5m"))
    for _ in range(50):
        if got:
            break
        time.sleep(0.05)
    srv.shutdown()
    body, sig = got[0]
    data = json.loads(body)
    assert data["tag"] == "Keys" and data["event"] == "left" and isinstance(data["id"], int) and data["rssi"] == -70
    assert sig == "sha256=" + hmac.new(b"k", body, hashlib.sha256).hexdigest()


def test_webhook_rejects_bad_url():
    from findmy_station.webhook import Webhook
    with pytest.raises(ValueError):
        Webhook("ftp://x", log=lambda m: None)


def test_timezone_and_time_away(setup):
    from findmy_station import storage
    ts, store, station, now = setup
    storage.set_timezone("America/New_York")
    try:
        assert storage.display_time(1765403352) == "Dec 10, 2025 4:49:12 PM EST"
        assert storage.iso(1765403352).endswith("-05:00")
        with pytest.raises(ValueError):
            storage.set_timezone("Mars/Base")
        st = store.tag_stats("Keys", now)
        assert 1.7 < st["hours_away_24h"] < 1.9  # logged 3 h ago, here 1 h + 10 min
        httpd = serve(station, store, "127.0.0.1", 0)
        try:
            body = get(httpd.server_address[1], "/tag/Keys")[2]
            assert "Time away" in body and " EST" in body and "+00:00" not in body
        finally:
            httpd.shutdown()
    finally:
        storage.set_timezone("")
