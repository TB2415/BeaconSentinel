"""Several sites: receivers at other places sending to one main station."""
import json
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from findmy_station import eid as E
from findmy_station.adparse import FHN_UUID, parse_fhn
from findmy_station.curves import SECP160R1
from findmy_station.presence import PresenceTracker
from findmy_station.receiver import Queue, Receiver, ReceiverSettings, endpoint, http_post
from findmy_station.service import Settings, StationService
from findmy_station.station import RECEIVER_HOLD, Station
from findmy_station.storage import Store
from findmy_station.tags import Tag, TagStore

KEY = bytes(range(32))
TOKEN = "k" * 24


def payload(t):
    """What a tag with clock offset 0 advertises at time t."""
    return bytes([0x40]) + E.compute_eid(KEY, int(t), SECP160R1)


def frame(t):
    return parse_fhn(payload(t))


def reading(t, rssi):
    return {"t": t, "a": "AA:BB", "r": rssi, "d": payload(t).hex()}


@pytest.fixture
def st(tmp_path):
    ts = TagStore(tmp_path / "tags.json")
    ts.tags = [Tag("Keys", KEY.hex(), clock_offset=0)]
    store = Store(tmp_path / "station.db", sighting_every=0)
    logs = []
    station = Station(ts, store, PresenceTracker(away_after=180), log=logs.append, accept_receivers=True)
    station.logs = logs
    yield station
    store.close()


def kinds(store):
    return [(e["event"], e["site"], e["detail"]) for e in reversed(store.events())]


def test_one_pc_works_as_before(tmp_path):
    ts = TagStore(tmp_path / "tags.json")
    ts.tags = [Tag("Keys", KEY.hex(), clock_offset=0)]
    store = Store(tmp_path / "station.db")
    s = Station(ts, store, log=lambda m: None)
    t0 = 1_700_000_000
    for i in range(0, 40, 2):
        s.handle_frame("a", -60, frame(t0 + i), t0 + i)
    s.tick(t0 + 400)
    assert [e["event"] for e in reversed(store.events())] == ["arrived", "left"]
    snap = s.snapshot(t0 + 400)
    assert snap["multi_site"] is False and [x["site"] for x in snap["sites"]] == ["Main"]
    store.close()


def test_strongest_site_wins_and_moves_are_logged(st):
    t0 = time.time() - 600
    # both hear it; the garage much louder
    st.handle_frame("a", -85, frame(t0), t0)
    st.receive("Garage", [reading(t0, -55)], sent=t0, now=t0)
    st.handle_frame("a", -85, frame(t0 + 2), t0 + 2)
    st.receive("Garage", [reading(t0 + 2, -55)], sent=t0 + 2, now=t0 + 2)
    assert kinds(st.store) == [("arrived", "Garage", "")]
    # a few dB stronger here isn't enough to move it
    for i in range(4, 40, 2):
        st.handle_frame("a", -52, frame(t0 + i), t0 + i)
        st.receive("Garage", [reading(t0 + i, -55)], sent=t0 + i, now=t0 + i)
    assert st.snapshot(t0 + 40)["tags"][0]["site"] == "Garage"
    # the garage loses it: it moves here
    for i in range(40, 80, 2):
        st.handle_frame("a", -50, frame(t0 + i), t0 + i)
        st.receive("Garage", [reading(t0 + i, -95)], sent=t0 + i, now=t0 + i)
    assert kinds(st.store)[-1] == ("moved", "Main", "from Garage to Main")
    snap = st.snapshot(t0 + 80)
    tag = snap["tags"][0]
    assert tag["present"] and tag["site"] == "Main" and {h["site"] for h in tag["heard_at"]} == {"Main", "Garage"}
    sites = {x["site"]: x for x in snap["sites"]}
    assert sites["Main"]["tags_here"] == 1 and sites["Garage"]["kind"] == "receiver" and sites["Garage"]["online"]
    # nobody hears it: it leaves from Main
    st.tick(t0 + 400)
    assert kinds(st.store)[-1][:2] == ("left", "Main")
    assert st.store.events(event="moved", site="main")[0]["tag"] == "Keys"


def test_offline_receiver_holds_its_tags(st):
    t0 = time.time() - 10_000
    st.receive("Shed", [reading(t0, -60), reading(t0 + 2, -60)], sent=t0 + 2, now=t0 + 2)
    assert kinds(st.store) == [("arrived", "Shed", "")]
    st.tick(t0 + 300)  # unheard for 5 min, but the receiver went quiet too
    assert len(st.store.events()) == 1
    assert any("Shed is offline" in m for m in st.logs)
    assert st.snapshot(t0 + 300)["sites"][1]["online"] is False
    # it comes back and catches up: the late readings extend the visit
    late = [reading(t0 + s, -60) for s in range(10, 500, 10)]
    out = st.receive("Shed", late + [reading(t0 + 700, -60)], sent=t0 + 700, now=t0 + 700)
    assert out["accepted"] == 50 and out["late"] == 49
    assert any("Shed is back online" in m for m in st.logs)
    st.receive("Shed", [], sent=t0 + 990, now=t0 + 990)  # still in touch, no longer hears it
    st.tick(t0 + 1000)
    left = st.store.events()[0]
    assert left["event"] == "left" and left["ts"] == pytest.approx(t0 + 700)
    # gone for more than an hour: its tags count as left at the last reading
    st.receive("Shed", [reading(t0 + 2000, -60), reading(t0 + 2002, -60)], sent=t0 + 2002, now=t0 + 2002)
    st.tick(t0 + 2002 + 300)
    assert st.store.events()[0]["event"] == "arrived"
    st.tick(t0 + 2002 + RECEIVER_HOLD + 10)
    assert st.store.events()[0]["event"] == "left" and st.store.events()[0]["ts"] == pytest.approx(t0 + 2002)


def test_late_readings_are_logged_but_not_arrivals(st):
    now = time.time()
    out = st.receive("Garage", [reading(now - 300, -60), reading(now - 298, -60)], sent=now, now=now)
    assert out == {"ok": True, "accepted": 2, "late": 2, "rejected": 0}
    assert st.store.events() == []
    sig = st.store.sightings(tag="Keys")
    assert len(sig) == 2 and sig[0]["site"] == "Garage"


def test_receiver_clock_is_corrected(st):
    now = time.time()
    ahead = now + 3600  # receiver's clock is an hour fast
    st.receive("Garage", [reading(now, -60) | {"t": ahead - 2}, reading(now, -60) | {"t": ahead}],
               sent=ahead, now=now)
    ev = st.store.events()
    assert ev and ev[0]["event"] == "arrived" and abs(ev[0]["ts"] - now) < 5


def test_bad_batches(st):
    now = time.time()
    with pytest.raises(ValueError, match="own site"):
        st.receive("main", [], now=now)
    with pytest.raises(ValueError, match="1 to 40"):
        st.receive("", [], now=now)
    out = st.receive("Garage", [{"t": now, "r": -60, "d": "zz"}, {"t": now}, {"t": now, "r": -60, "d": "4001"},
                                reading(now, -500)], now=now)
    assert out["accepted"] == 0 and out["rejected"] == 4


# ------------------------------------------------------------------- receiver
class FakeMain:
    def __init__(self, station=None):
        self.calls, self.fail, self.station = [], None, station

    def __call__(self, url, token, body, timeout=15):
        if self.fail:
            raise self.fail
        self.calls.append((url, token, body))
        if self.station:
            return self.station.receive(body["site"], body["readings"], body["sent"], queued=body["queued"])
        return {"ok": True}


def test_receiver_queues_until_main_station_is_back(tmp_path, st):
    s = ReceiverSettings(main="http://main:8090/", site="Garage", token=TOKEN)
    q = Queue(tmp_path / "q.db")
    logs = []
    main = FakeMain(st)
    r = Receiver(s, q, log=logs.append, post=main)
    now = time.time()
    sd = {FHN_UUID: payload(now)}
    assert r.handle_service_data("AA", -60, sd, now)
    assert not r.handle_service_data("AA", -61, sd, now + 0.5)  # duplicate within a second
    assert not r.handle_service_data("AA", -61, {"0000fe2c-0000-1000-8000-00805f9b34fb": b"\x01\x02\x03"}, now)
    assert r.handle_service_data("AA", -60, {FHN_UUID: payload(now + 2)}, now + 2)
    main.fail = urllib.error.URLError("refused")
    assert not r.send_once() and not r.send_once()
    assert q.count() == 2 and sum("reach the main station" in m for m in logs) == 1  # said once
    main.fail = None
    assert r.send_once()
    assert q.count() == 0 and r.sent == 2 and r.online
    url, token, body = main.calls[-1]
    assert url == "http://main:8090/api/receiver" and token == TOKEN and body["site"] == "Garage"
    assert st.store.events()[0]["site"] == "Garage"
    assert r.send_once() and main.calls[-1][2]["readings"] == []  # "still here" with nothing in it
    assert endpoint("http://x") == "http://x/api/receiver"
    q.prune(now + 30 * 86400, keep_days=7)
    q.close()


def test_receiver_settings(tmp_path):
    s = ReceiverSettings()
    assert len(s.problems()) == 3
    s = ReceiverSettings(main="http://a:1", site="Garage", token=TOKEN)
    assert s.problems() == []
    s.save(tmp_path / "r.json")
    assert ReceiverSettings.load(tmp_path / "r.json").token == TOKEN


# ------------------------------------------------------------- over the network
def free_port():
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        return sk.getsockname()[1]


def test_receivers_over_http(tmp_path, st):
    from findmy_station.web import serve
    settings = Settings()
    port = free_port()
    httpd = serve(st, st.store, "127.0.0.1", port, settings=settings)
    try:
        base = f"http://127.0.0.1:{port}"
        now = time.time()
        body = {"site": "Garage", "sent": now, "readings": [reading(now, -60), reading(now + 1, -60)]}
        with pytest.raises(urllib.error.HTTPError) as e:  # no key set: not accepting
            http_post(endpoint(base), TOKEN, body)
        assert e.value.code == 403
        settings.receiver_token = TOKEN
        with pytest.raises(urllib.error.HTTPError) as e:
            http_post(endpoint(base), "wrong" * 5, body)
        assert e.value.code == 401
        assert http_post(endpoint(base), TOKEN, body)["accepted"] == 2
        with pytest.raises(urllib.error.HTTPError) as e:
            http_post(endpoint(base), TOKEN, {"site": "Main", "readings": []})
        assert e.value.code == 400
        sites = json.load(urllib.request.urlopen(base + "/api/sites"))
        assert [x["site"] for x in sites] == ["Main", "Garage"] and sites[1]["readings"] == 2
        assert "receiver_token" not in urllib.request.urlopen(base + "/api/info").read().decode()
        tags = json.load(urllib.request.urlopen(base + "/api/tags"))
        assert tags[0]["site"] == "Garage"
        page = urllib.request.urlopen(base + "/").read().decode()
        assert "<h2>Sites</h2>" in page and "Moves between sites only" in page and TOKEN not in page
        assert "Heard by" in urllib.request.urlopen(base + "/tag/Keys").read().decode()
        ev = json.load(urllib.request.urlopen(base + "/api/events?site=Garage"))
        assert ev[0]["site"] == "Garage"
        assert json.load(urllib.request.urlopen(base + "/api/events?event=moved")) == []
        # the receiver program end to end
        r = Receiver(ReceiverSettings(main=base, site="Shed", token=TOKEN), Queue(tmp_path / "q.db"),
                     log=lambda m: None)
        r.handle_service_data("BB", -70, {FHN_UUID: payload(time.time())})
        assert r.send_once() and r.queue.count() == 0
        r.settings.token = "x" * 20
        assert not r.send_once() and "wrong receiver key" in r.last_error
        r.queue.close()
    finally:
        httpd.shutdown()


def test_single_pc_pages_show_no_sites(tmp_path):
    from findmy_station.web import serve
    ts = TagStore(tmp_path / "tags.json")
    ts.tags = [Tag("Keys", KEY.hex(), clock_offset=0)]
    store = Store(tmp_path / "s.db")
    s = Station(ts, store, log=lambda m: None)
    port = free_port()
    httpd = serve(s, store, "127.0.0.1", port, settings=Settings())
    try:
        page = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode()
        assert "<h2>Sites</h2>" not in page and "<th>Site</th>" not in page
    finally:
        httpd.shutdown()
        store.close()


# ------------------------------------------------------------------- settings
def test_settings_turn_receivers_on(st):
    svc = StationService(st, Settings(receiver_token=TOKEN, site_name="House"), log=lambda m: None)
    assert st.site == "House" and st.accept_receivers
    svc.apply(Settings(site_name="Office", site_switch_db=8))
    assert st.site == "Office" and st.site_switch_db == 8 and not st.accept_receivers


def test_station_without_its_own_bluetooth(st):
    logs = []
    svc = StationService(st, Settings(local_scan=False, receiver_token=TOKEN), log=logs.append)
    assert st.local_scan is False
    svc.start()
    time.sleep(0.3)
    assert svc.is_alive() and any("listening only to receivers" in m for m in logs)
    svc.stop()
    assert not svc.is_alive()
    assert [x["site"] for x in st.snapshot()["sites"]] == []


def test_cli_receiver_key_and_setup(tmp_path, st, monkeypatch, capsys):
    from findmy_station.cli import main
    from findmy_station.web import serve
    d = str(tmp_path / "main")
    main(["--data-dir", d, "receiver-key"])
    key = Settings.load(Path(d) / "settings.json").receiver_token
    assert len(key) >= 30 and key in capsys.readouterr().out
    main(["--data-dir", d, "receiver-key"])  # shows the same key
    assert key in capsys.readouterr().out
    main(["--data-dir", d, "receiver-key", "--new"])
    assert Settings.load(Path(d) / "settings.json").receiver_token != key
    # a receiver PC
    rd = str(tmp_path / "recv")
    port = free_port()
    settings = Settings(receiver_token=TOKEN)
    httpd = serve(st, st.store, "127.0.0.1", port, settings=settings)
    try:
        monkeypatch.setenv("FINDMY_RECEIVER_TOKEN", TOKEN)
        main(["--data-dir", rd, "receiver-setup", "--main", f"127.0.0.1:{port}", "--site", "Garage"])
        assert "accepted this receiver as Garage" in capsys.readouterr().out
        saved = ReceiverSettings.load(Path(rd) / "receiver.json")
        assert saved.main == f"http://127.0.0.1:{port}" and saved.token == TOKEN
        assert "Garage" in [x["site"] for x in st.sites()]
    finally:
        httpd.shutdown()
    main(["--data-dir", rd, "receiver-setup", "--main", f"127.0.0.1:{free_port()}", "--site", "Garage"])
    assert "the test didn't work" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="site name"):
        main(["--data-dir", str(tmp_path / "other"), "receiver", "--main", "http://x:1", "--token", TOKEN])
