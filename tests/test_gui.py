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
                and rows["Backpack"][4] == "low" and events.count("Arrived") == 2
                and "2 of 2 tags here" in app.headline.cget("text"))

    pump_until(root, ready)
    rows = {iid: app.tags_tree.item(iid, "values") for iid in app.tags_tree.get_children()}
    assert set(rows) == {"Keys", "Backpack"}
    assert rows["Keys"][1] == "Here" and rows["Backpack"][4] == "low"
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
