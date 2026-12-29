"""The ESP32 receiver firmware (esp32_receiver/), run on this PC.

The firmware is compiled with g++ against small stand-ins for the ESP32
libraries (tests/esp32_host/) and sends to a real station over a real socket.
That checks what it recognises, queues and sends.  It doesn't check the radio,
and it isn't a build for the board.  Skipped where there is no g++ (Windows).
"""
import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from findmy_station import eid as E
from findmy_station.adparse import build_fhn_advert
from findmy_station.curves import SECP160R1
from findmy_station.presence import PresenceTracker
from findmy_station.service import Settings
from findmy_station.station import Station
from findmy_station.storage import Store
from findmy_station.tags import Tag, TagStore
from findmy_station.web import serve

HOST = Path(__file__).parent / "esp32_host"
SRC = ROOT / "esp32_receiver" / "src"
KEY = bytes(range(32))
TOKEN = "k" * 24
MAC = "c0:ff:ee:00:12:9a"

pytestmark = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("g++"), reason="needs g++")


def compile_(out, *args):
    subprocess.run(["g++", "-std=gnu++11", "-Wall", "-Wextra", "-Werror", "-g", "-fsanitize=address,undefined",
                    "-fno-sanitize-recover=all", f"-I{HOST}", f"-I{SRC}", *map(str, args), "-lpthread", "-o", str(out)],
                   check=True)
    return out


@pytest.fixture(scope="module")
def firmware(tmp_path_factory):
    return compile_(tmp_path_factory.mktemp("fw") / "receiver", "-DLED_RGB_PIN=8", "-DARDUINO_USB_CDC_ON_BOOT=1",
                    "-DSEND_EVERY=2", "-DWIFI_TRY=8", "-DRETRY_FIRST=4", SRC / "main.cpp", HOST / "host.cpp")


def test_core(tmp_path):
    out = subprocess.run([compile_(tmp_path / "core", HOST / "check_core.cpp")], capture_output=True, text=True)
    assert (out.returncode, out.stdout, out.stderr) == (0, "", "")


class Board:
    """The firmware running, with its USB cable in our hands."""

    def __init__(self, exe, prefs, **env):
        self.p = subprocess.Popen([str(exe)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  env={**os.environ, "PREFS_FILE": str(prefs), **env})
        self.out = ""
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        while chunk := os.read(self.p.stdout.fileno(), 4096):
            self.out += chunk.decode()

    def type(self, *lines):
        for line in lines:
            self.p.stdin.write((line + "\n").encode())
            self.p.stdin.flush()

    def hear(self, payload, rssi=-60):
        self.type(f"@adv {rssi} {MAC} {payload.hex()}")

    def wait(self, text, timeout=8):
        wait_for(lambda: text in self.out, timeout, lambda: f"no {text!r} in:\n{self.out}")

    def unplug(self):
        self.p.stdin.close()
        assert self.p.wait(5) == 0, self.out


def wait_for(check, timeout=8, why=lambda: "timed out"):
    end = time.time() + timeout
    while not check():
        assert time.time() < end, why()
        time.sleep(0.05)


def tag_advert(key=KEY, flags=None):
    return build_fhn_advert(E.compute_eid(key, int(time.time()), SECP160R1), hashed_flags=flags)


class Main:
    def __init__(self, tmp_path):
        ts = TagStore(tmp_path / "tags.json")
        ts.tags = [Tag("Keys", KEY.hex(), clock_offset=0)]
        self.store = Store(tmp_path / "station.db", sighting_every=0)
        self.logs = []
        self.st = Station(ts, self.store, PresenceTracker(), log=self.logs.append, accept_receivers=True)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.httpd = None
        self.up()

    def up(self):
        self.httpd = serve(self.st, self.store, "127.0.0.1", self.port, settings=Settings(receiver_token=TOKEN))

    def down(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None

    def sightings(self):
        return self.store.sightings(tag="Keys", limit=1000)


@pytest.fixture
def main(tmp_path):
    m = Main(tmp_path)
    yield m
    m.down()
    m.store.close()


def set_up(board, main, site="Garage", key=TOKEN):
    board.wait("isn't set up yet")
    board.type("", "TestNet", "correct horse", f"127.0.0.1:{main.port}", site, key)


def test_set_up_and_report(firmware, main, tmp_path):
    prefs = tmp_path / "prefs"
    b = Board(firmware, prefs)
    b.wait("[light 0 0 12]")  # blue: not set up
    set_up(b, main)
    b.wait('accepted this board as "Garage"')
    assert "correct horse" not in b.out and TOKEN not in b.out  # typed secrets show as stars
    assert "TOO LATE" not in b.out and "[hostname beacon-Garage]" in b.out
    site = main.st.sites()[-1]
    assert site["site"] == "Garage" and site["online"] and site["version"].startswith("esp32-")

    b.hear(bytes.fromhex("0201061aff4c000215") + bytes(21))      # someone's iBeacon
    b.hear(tag_advert(bytes(reversed(KEY))), -80)                # a tag that isn't ours
    b.hear(tag_advert(flags=0x5A), -61)
    time.sleep(1.1)
    b.hear(tag_advert(flags=0x5A), -61)
    wait_for(lambda: len(main.sightings()) == 2, why=lambda: b.out)
    now = time.time()
    seen = main.sightings()
    assert all(now - 5 < s["ts"] <= now for s in seen)           # the station put right the board's clock
    assert 0.8 < seen[0]["ts"] - seen[1]["ts"] < 1.6 and seen[0]["rssi"] == -61
    wait_for(main.store.events)  # logged just after the reading is
    ev = main.store.events()[0]
    assert (ev["event"], ev["tag"], ev["site"]) == ("arrived", "Keys", "Garage")
    snap = main.st.snapshot()
    assert len(snap["other_trackers"]) == 1 and snap["other_trackers"][0]["address"] == MAC.upper()
    assert main.st.sites()[-1]["readings"] == 3                  # the iBeacon wasn't sent
    b.type("status")
    b.wait("3 heard, 3 sent, 0 waiting, 0 dropped")
    b.unplug()

    # after a power cut it carries on by itself
    b = Board(firmware, prefs)
    b.wait('accepted this board as "Garage"')
    b.type("forget")
    b.wait("settings are erased")
    b.wait("isn't set up yet")
    b.unplug()
    assert TOKEN not in prefs.read_text() and "correct horse" not in prefs.read_text()


def test_repeats_are_thinned(firmware, main, tmp_path):
    b = Board(firmware, tmp_path / "prefs")
    set_up(b, main)
    b.wait("accepted")
    advert = tag_advert()
    for _ in range(25):  # 2.5 s of a tag advertising ten times a second
        b.hear(advert)
        time.sleep(0.1)
    wait_for(lambda: len(main.sightings()) >= 2)
    time.sleep(0.5)
    assert 2 <= len(main.sightings()) <= 4
    b.unplug()


def test_keeps_readings_while_the_station_is_away(firmware, main, tmp_path):
    b = Board(firmware, tmp_path / "prefs")
    set_up(b, main)
    b.wait("accepted")
    main.down()
    b.wait("Can't reach the main station")
    b.wait("[light 12 0 0]")
    heard_at = time.time()
    mine = tag_advert()
    b.hear(mine)
    time.sleep(1.2)
    b.hear(mine)  # again within 30 s: not kept twice while offline
    for i in range(1, 130):  # more than two batches, from many trackers
        b.hear(build_fhn_advert(bytes([i]) * 20))
    time.sleep(0.5)
    b.type("status")
    b.wait("130 waiting")
    main.up()
    wait_for(lambda: main.st.sites()[-1]["readings"] == 130, 15, lambda: b.out)
    (s,) = main.sightings()
    assert abs(s["ts"] - heard_at) < 1.0  # logged when it was heard, not when it was sent
    b.unplug()


def test_wifi_comes_and_goes(firmware, main, tmp_path):
    # a board with a poor antenna: only joins at the lower power, which it finds and remembers
    prefs = tmp_path / "prefs"
    b = Board(firmware, prefs, ONLY_LOW_POWER="1")
    set_up(b, main)
    b.wait("Couldn't join the Wi-Fi")
    b.wait("accepted")
    b.type("@wifi off")
    b.wait("Lost the Wi-Fi")
    b.wait("[light 12 8 0]")
    n = b.out.count("accepted")
    b.type("@wifi on")
    wait_for(lambda: b.out.count("accepted") > n, 15, lambda: b.out)
    b.hear(tag_advert())
    wait_for(lambda: main.sightings(), why=lambda: b.out)  # listening again too
    assert "[joining while Bluetooth listens]" not in b.out
    b.unplug()
    b = Board(firmware, prefs, ONLY_LOW_POWER="1")
    b.wait("accepted")
    assert "Couldn't join" not in b.out
    b.unplug()


def test_says_what_is_wrong(firmware, main, tmp_path):
    b = Board(firmware, tmp_path / "prefs")
    set_up(b, main, key="wrong-key-wrong-key")
    b.wait("The main station said: wrong receiver key (HTTP 401)")
    b.type("setup", "", "", "", "Main", TOKEN)  # Enter keeps the first three
    b.wait("own site name; give the receiver another name")
    b.type("setup", "", "", "", "Workshop", "")
    b.wait('accepted this board as "Workshop"')
    assert [s["site"] for s in main.st.sites()][-1] == "Workshop"
    b.unplug()


def test_two_boards(firmware, main, tmp_path):
    a, b = (Board(firmware, tmp_path / n) for n in "ab")
    set_up(a, main, "Garage")
    set_up(b, main, "Porch")
    a.wait("accepted")
    b.wait("accepted")
    for _ in range(3):
        a.hear(tag_advert(), -85)
        b.hear(tag_advert(), -55)
        time.sleep(1.1)
    wait_for(lambda: main.st.snapshot()["tags"][0]["site"] == "Porch")
    assert {h["site"] for h in main.st.snapshot()["tags"][0]["heard_at"]} == {"Garage", "Porch"}
    a.unplug()
    b.unplug()
