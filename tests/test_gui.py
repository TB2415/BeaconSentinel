"""Window tests. Need Tkinter and a display (e.g. run under xvfb-run)."""
import gc
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
tk = pytest.importorskip("tkinter")

if not os.environ.get("DISPLAY") and sys.platform.startswith("linux"):
    pytest.skip("no display", allow_module_level=True)

from findmy_station.gui import AddTagDialog, App, SettingsDialog, fmt_ago, fmt_time
from findmy_station.service import Settings


@pytest.fixture
def root():
    r = tk.Tk()
    yield r
    try:
        r.destroy()
    except tk.TclError:
        pass
    # Free Tk objects here, on the main thread. If the garbage collector frees
    # them later from a worker thread, Tcl aborts the whole process.
    del r
    gc.collect()


def pump(root, seconds):
    end = time.time() + seconds
    while time.time() < end:
        root.update()
        time.sleep(0.05)


def pump_until(root, check, timeout=20):
    """Keep the window running until check() is true (the demo's timing
    varies with how busy the machine is)."""
    end = time.time() + timeout
    while time.time() < end:
        root.update()
        if check():
            return
        time.sleep(0.05)


def test_demo_window_shows_tags_and_log(root, tmp_path):
    app = App(root, tmp_path, demo=True)

    def ready():
        rows = {iid: app.tags_tree.item(iid, "values") for iid in app.tags_tree.get_children()}
        events = [app.events_tree.item(i, "values")[2] for i in app.events_tree.get_children()]
        return (set(rows) == {"Keys", "Backpack"} and rows["Keys"][1] == "Here"
                and rows["Backpack"][5] == "low" and events.count("Arrived") == 2
                and "2 of 2 tags here" in app.headline.cget("text"))

    pump_until(root, ready)
    rows = {iid: app.tags_tree.item(iid, "values") for iid in app.tags_tree.get_children()}
    assert set(rows) == {"Keys", "Backpack"}
    assert rows["Keys"][1] == "Here" and rows["Backpack"][5] == "low"
    events = [app.events_tree.item(i, "values")[2] for i in app.events_tree.get_children()]
    assert events.count("Arrived") == 2
    assert "2 of 2 tags here" in app.headline.cget("text")
    app.toggle()  # stop
    pump_until(root, lambda: not app.service.is_alive() and app.headline.cget("text") == "Stopped", 10)
    assert not app.service.is_alive() and app.headline.cget("text") == "Stopped"
    app.on_close()


def test_add_tag_dialog_validates(root, monkeypatch):
    from findmy_station import gui
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda title, msg, **kw: errors.append(msg))
    d = AddTagDialog(root, {"keys"})
    d.name.insert(0, "Keys")
    d.key.insert(0, "ab" * 32)
    d.on_ok()  # duplicate name -> error, no result
    assert errors and d.result is None
    d.name.delete(0, "end"); d.name.insert(0, "Wallet2")
    d.key.delete(0, "end"); d.key.insert(0, "1234")
    d.on_ok()  # short key
    assert len(errors) == 2 and "32 bytes" in errors[1] and d.result is None
    d.key.delete(0, "end"); d.key.insert(0, "ab" * 32)
    assert d.result is None
    d.name.delete(0, "end"); d.name.insert(0, "Wallet")
    d.on_ok()
    assert d.result.name == "Wallet" and d.result.eik == "ab" * 32


def test_settings_dialog(root):
    d = SettingsDialog(root, Settings())
    d.vars["away"].set("300"); d.vars["http"].set("0.0.0.0:8080")
    d.on_ok()
    assert d.result.away == 300.0 and d.result.http == "0.0.0.0:8080"


def test_settings_dialog_every_setting_and_login(root, monkeypatch):
    from findmy_station.auth import verify_password
    from findmy_station.service import FIELDS
    errors = []
    monkeypatch.setattr("tkinter.messagebox.showerror", lambda *a, **k: errors.append(a[1]))
    d = SettingsDialog(root, Settings(api_token="keep me"))
    assert set(d.vars) == {f.key for f in FIELDS}
    d.vars["log_others"].set(True); d.vars["keep_events_days"].set("90")
    d.vars["timezone"].set("Nowhere/Land")
    d.on_ok()
    assert d.result is None and "time zone" in errors[-1]
    d.vars["timezone"].set("America/New_York")
    d.login_user.set("owner"); d.login_pw.set("long enough"); d.login_pw2.set("long enougH")
    d.on_ok()
    assert d.result is None and "don't match" in errors[-1]
    d.login_pw2.set("long enough")
    d.on_ok()
    r = d.result
    assert r.log_others and r.keep_events_days == 90 and r.timezone == "America/New_York"
    assert r.api_token == "keep me" and r.web_user == "owner" and verify_password("long enough", r.web_password)


def test_add_tag_to_running_app_and_remove(root, tmp_path):
    app = App(root, tmp_path / "data", demo=False)  # no tags, no Bluetooth here
    pump(root, 3)
    from findmy_station.tags import Tag
    with app.station.lock:
        app.tag_store.add(Tag("Wallet", "cd" * 32))
        app.tag_store.save()
    pump(root, 2)
    assert app.tags_tree.item("Wallet", "values")[1] in ("Waiting to hear it", "Learning its clock")
    assert (tmp_path / "data" / "tags.json").exists()
    app.on_close()


def test_formatting():
    now = time.time()
    assert ":" in fmt_time(now, now) and ("AM" in fmt_time(now, now) or "PM" in fmt_time(now, now))
    assert fmt_ago(30) == "just now" and fmt_ago(600) == "10 min ago"


def test_settings_dialog_makes_a_receiver_key(root):
    d = SettingsDialog(root, Settings())
    d._new_key()
    key = d.key_shown.get()
    d.vars["site_name"].set("House")
    d.on_ok()
    assert d.result.receiver_token == key and len(key) >= 30 and d.result.site_name == "House"


def test_main_window_shows_sites(root, tmp_path):
    import json
    from findmy_station.tags import Tag, TagStore
    data = tmp_path / "data"
    ts = TagStore(data / "tags.json")
    ts.tags = [Tag("Keys", bytes(range(32)).hex(), clock_offset=0)]
    ts.save()
    Settings(local_scan=False, receiver_token="k" * 24, site_name="House").save(data / "settings.json")
    app = App(root, data)
    from findmy_station import eid as E
    from findmy_station.curves import SECP160R1
    now = time.time()
    readings = [{"t": now - d, "r": -60, "d": (bytes([0x40]) + E.compute_eid(bytes(range(32)), int(now - d),
                                                                             SECP160R1)).hex()} for d in (2, 0)]
    app.station.receive("Garage", readings, sent=now)
    pump_until(root, lambda: app.sites_tree.get_children() and app.tags_tree.item("Keys", "values")[2] == "Garage")
    sites = [app.sites_tree.item(i, "values") for i in app.sites_tree.get_children()]
    assert [s[0] for s in sites] == ["Garage"] and sites[0][1] == "Online"
    assert "Site" in app.tags_tree["displaycolumns"]
    assert app.events_tree.item(app.events_tree.get_children()[0], "values")[3] == "Garage"
    assert app.service.is_alive()  # listening only to receivers, no Bluetooth needed
    app.on_close()


def test_receiver_window(root, tmp_path):
    import asyncio
    from findmy_station.adparse import FHN_UUID
    from findmy_station.gui import ReceiverApp
    from findmy_station.receiver import ReceiverSettings
    sent = []

    def post(url, token, body, timeout=15):
        sent.append(body)
        return {"ok": True}

    async def scanner(receiver, stop):
        receiver.handle_service_data("AA", -60, {FHN_UUID: bytes([0x40]) + bytes(20)})
        await stop.wait()

    data = tmp_path / "recv"
    app = ReceiverApp(root, data, post=post, scanner=scanner)
    assert app.headline.cget("text") == "Not started"
    app.vars["main"].set("192.168.1.10:8090"); app.vars["site"].set("Garage"); app.vars["token"].set("k" * 24)
    app.start()
    pump_until(root, lambda: "Sending to the main station" in app.headline.cget("text"))
    pump_until(root, lambda: any(b["readings"] for b in sent))
    assert "Readings sent: 1" in app.status.cget("text") or app.receiver.sent == 1
    assert ReceiverSettings.load(data / "receiver.json").main == "http://192.168.1.10:8090"
    app.on_close()
