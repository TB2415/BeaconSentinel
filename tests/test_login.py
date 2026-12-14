import http.cookiejar
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

from findmy_station.auth import Throttle, hash_password, verify_password
from findmy_station.cli import build_parser, run_settings
from findmy_station.presence import PresenceTracker
from findmy_station.service import Settings, StationService
from findmy_station.station import Station
from findmy_station.storage import Store
from findmy_station.tags import Tag, TagStore
from findmy_station.web import _safe_next, serve


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class Browser:
    def __init__(self, port):
        self.base = f"http://127.0.0.1:{port}"
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar), NoRedirect)

    def req(self, path, data=None, headers=None):
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        r = urllib.request.Request(self.base + path, data=body, headers=headers or {})
        try:
            with self.op.open(r, timeout=5) as resp:
                return resp.status, resp.headers, resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read().decode()

    def csrf(self, html):
        return re.search(r"name='csrf' value='([^']+)'", html).group(1)

    def login(self, user="admin", pw="correct horse"):
        return self.req("/login", {"username": user, "password": pw, "next": "/settings"})


@pytest.fixture
def station(tmp_path):
    ts = TagStore(tmp_path / "tags.json")
    ts.tags = [Tag("Keys", "11" * 32, clock_offset=0), Tag("Car", "22" * 32, clock_offset=5)]
    ts.save()
    store = Store(tmp_path / "station.db", sighting_every=0)
    store.add_event(time.time() - 60, "Keys", "arrived", -60)
    st = Station(ts, store, PresenceTracker())
    yield st, store, tmp_path
    store.close()


@pytest.fixture
def server(station):
    st, store, tmp = station
    path = tmp / "settings.json"
    settings = Settings(web_user="admin", web_password=hash_password("correct horse"), api_token="tok123")
    settings.save(path)
    svc = StationService(st, settings, log=lambda m: None)
    httpd = serve(st, store, "127.0.0.1", 0, settings=settings, service=svc, settings_path=path,
                  locked={"http"})
    yield httpd.server_address[1], settings, path, st, svc
    httpd.shutdown()


def test_password_hash():
    h = hash_password("correct horse")
    assert h.startswith("pbkdf2_sha256$") and "correct horse" not in h
    assert verify_password("correct horse", h) and not verify_password("wrong one!", h)
    assert not verify_password("x", "garbage")
    with pytest.raises(ValueError):
        hash_password("short")


def test_safe_next():
    assert _safe_next("/tag/Keys?x=1") == "/tag/Keys?x=1"
    for bad in ("//evil.com", "https://evil.com", "/\\evil.com", "", None, "/x\r\nSet-Cookie: a"):
        assert _safe_next(bad) == "/"


def test_throttle():
    t = Throttle(tries=3, window=60, lockout=60)
    for _ in range(3):
        assert not t.blocked("a")
        t.fail("a")
    assert t.blocked("a") > 0 and not t.blocked("b")


def test_pages_need_login_and_login_works(server):
    port, settings, path, st, svc = server
    b = Browser(port)
    code, h, _ = b.req("/tag/Keys")
    assert code == 303 and h["Location"].startswith("/login?next=%2Ftag%2FKeys")
    assert b.req("/api/health")[0] == 200
    assert b.req("/api/tags")[0] == 401  # no token, no session
    code, _, body = b.login(pw="wrong password")
    assert code == 401 and "Wrong username or password" in body
    code, h, _ = b.login()
    assert code == 303 and h["Location"] == "/settings"
    assert "HttpOnly" in h["Set-Cookie"] and "SameSite=Lax" in h["Set-Cookie"]
    code, _, body = b.req("/")
    assert code == 200 and "Sign out admin" in body and "No login is set" not in body
    assert b.req("/api/tags")[0] == 200  # a signed-in browser can read the API
    # the token still works without a session
    other = Browser(port)
    assert other.req("/api/tags", headers={"Authorization": "Bearer tok123"})[0] == 200
    # sign out
    _, _, page = b.req("/settings")
    code, h, _ = b.req("/logout", {"csrf": b.csrf(page)})
    assert code == 303 and b.req("/")[0] == 303


def test_lockout_after_wrong_passwords(server):
    port, *_ = server
    b = Browser(port)
    for _ in range(5):
        b.login(pw="nope nope nope")
    code, _, body = b.login()  # right password, but locked out
    assert code == 429 and "Too many wrong tries" in body


def test_settings_page_saves_and_applies(server):
    port, settings, path, st, svc = server
    b = Browser(port)
    b.login()
    code, _, page = b.req("/settings")
    assert code == 200 and "tok123" not in page and settings.web_password not in page
    assert "set on the station's command line" in page  # http is locked
    assert "runs a command on the station" in page  # on_event can't be set from the web
    csrf = b.csrf(page)
    # bad values: nothing saved, errors shown
    code, _, body = b.req("/settings", {"csrf": csrf, "action": "save", "away": "soon", "timezone": "Mars/Base"})
    assert code == 400 and "Enter a number." in body and "Unknown time zone" in body
    assert settings.away == 180
    form = {"csrf": csrf, "action": "save", "away": "300", "min_rssi": "-90", "arrive_hits": "3",
            "arrive_within": "60", "rssi_at_1m": "-60", "timezone": "America/New_York",
            "keep_events_days": "365", "keep_sightings_days": "7", "sighting_every": "30",
            "log_others": "on", "api_token": "", "cors": "", "webhook": "", "webhook_secret": "",
            "max_years": "3", "added": "", "adapter": "hci1", "on_event": "rm -rf /", "http": "0.0.0.0:1",
            "local_scan": "on", "site_name": "", "receiver_token": "", "site_switch_db": "5"}
    code, h, _ = b.req("/settings", form)
    assert code == 303 and h["Location"] == "/settings?saved=1"
    assert settings.away == 300 and st.presence.away_after == 300 and st.presence.arrive_hits == 3
    assert settings.log_others and st.log_others and settings.keep_events_days == 365
    assert settings.api_token == "tok123"  # blank secret keeps it
    assert settings.on_event == "" and settings.http == ""  # not changeable from the web
    disk = json.loads(path.read_text())
    assert disk["away"] == 300 and disk["timezone"] == "America/New_York" and disk["api_token"] == "tok123"
    _, _, page = b.req("/settings?saved=1")
    assert "Saved." in page and "after the station restarts" in page and "Bluetooth adapter" in page
    # remove the API token
    form.update(api_token_clear="on")
    b.req("/settings", form)
    assert settings.api_token == ""


def test_csrf_and_cross_site_posts_refused(server):
    port, settings, *_ = server
    b = Browser(port)
    b.login()
    code, _, _ = b.req("/settings", {"csrf": "wrong", "action": "save", "away": "5"})
    assert code == 403 and settings.away == 180
    _, _, page = b.req("/settings")
    code, _, _ = b.req("/settings", {"csrf": b.csrf(page), "action": "save", "away": "5"},
                       headers={"Origin": "http://evil.example"})
    assert code == 403 and settings.away == 180


def test_change_login_signs_others_out(server):
    port, settings, path, *_ = server
    a, b = Browser(port), Browser(port)
    a.login(); b.login()
    _, _, page = a.req("/settings")
    form = {"csrf": a.csrf(page), "action": "login", "web_user": "owner2", "current": "nope nope",
            "new": "another pass", "confirm": "another pass"}
    code, _, body = a.req("/settings", form)
    assert code == 400 and "current password is wrong" in body
    form["current"] = "correct horse"
    code, h, _ = a.req("/settings", form)
    assert code == 303 and "saved=login" in h["Location"]
    assert a.req("/settings")[0] == 200  # this browser stays signed in
    assert b.req("/settings")[0] == 303  # the other one is signed out
    disk = json.loads(path.read_text())
    assert disk["web_user"] == "owner2" and verify_password("another pass", disk["web_password"])


def test_set_password_while_running_is_picked_up(server):
    port, settings, path, *_ = server
    b = Browser(port)
    b.login()
    time.sleep(0.05)
    s = Settings.load(path)
    s.web_user, s.web_password = "new", hash_password("brand new pw")
    s.save(path)
    assert b.req("/")[0] == 303  # signed out by the new password
    assert b.login("new", "brand new pw")[0] == 303


def test_tag_actions(server):
    port, settings, path, st, svc = server
    b = Browser(port)
    b.login()
    _, _, page = b.req("/settings")
    csrf = b.csrf(page)
    b.req("/settings", {"csrf": csrf, "action": "tag", "name": "Keys", "op": "notes", "notes": "blue fob"})
    assert st.tag_store.get("Keys").notes == "blue fob"
    b.req("/settings", {"csrf": csrf, "action": "tag", "name": "Car", "op": "recalibrate"})
    assert st.tag_store.get("Car").clock_offset is None
    b.req("/settings", {"csrf": csrf, "action": "tag", "name": "Car", "op": "remove"})
    assert st.tag_store.get("Car") is None
    assert "Car" not in json.loads((path.parent / "tags.json").read_text()).__repr__()


def test_no_login_set(station):
    st, store, tmp = station
    httpd = serve(st, store, "127.0.0.1", 0)
    try:
        b = Browser(httpd.server_address[1])
        code, _, body = b.req("/")
        assert code == 200 and "No login is set" in body
        code, _, body = b.req("/settings")
        assert "set-password" in body and "Save settings" not in body
        assert b.req("/api/tags")[0] == 200
        assert b.req("/login")[0] == 303
    finally:
        httpd.shutdown()


def test_run_settings_precedence(tmp_path):
    path = tmp_path / "settings.json"
    Settings(away=600, timezone="Europe/London", http="0.0.0.0:8090").save(path)
    args = build_parser().parse_args(["--data-dir", str(tmp_path), "run", "--away", "90"])
    s, locked = run_settings(args, path)
    assert s.away == 90 and s.http == "0.0.0.0:8090" and s.timezone == "Europe/London"
    assert "away" in locked and "http" not in locked
    args = build_parser().parse_args(["--data-dir", str(tmp_path), "--timezone", "America/New_York", "run"])
    s, locked = run_settings(args, path)
    assert s.timezone == "America/New_York" and "timezone" in locked and s.away == 600


def test_set_password_command(tmp_path, monkeypatch):
    from findmy_station import cli
    answers = iter(["secret pass 1", "secret pass 1"])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    cli.main(["--data-dir", str(tmp_path), "set-password", "--username", "owner"])
    s = Settings.load(tmp_path / "settings.json")
    assert s.web_user == "owner" and verify_password("secret pass 1", s.web_password)
    cli.main(["--data-dir", str(tmp_path), "set-password", "--clear"])
    assert Settings.load(tmp_path / "settings.json").web_password == ""
