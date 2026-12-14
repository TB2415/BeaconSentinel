"""A receiver: a PC at another site that listens for Find Hub tags and sends
what it hears to the main station.

A receiver holds no tag keys, so it can't tell whose tags it hears.  It sends
each Find Hub advertisement (the rotating identifier, the signal strength and
the time) with its site name, and the main station, which has the keys, works
out which tag it was.  Readings wait in a small local queue when the main
station can't be reached, and are sent when it can.

    python -m findmy_station receiver-setup     # once: main station address, site name, receiver key
    python -m findmy_station receiver           # run it
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

from . import __version__
from .adparse import FHN_UUID, _norm_uuid, parse_fhn

BATCH = 2000             # readings per request
MAX_QUEUE = 500_000      # oldest readings are dropped beyond this


@dataclass
class ReceiverSettings:
    main: str = ""          # the main station's web address, e.g. http://192.168.1.10:8090
    site: str = ""          # this receiver's site name, e.g. Garage
    token: str = ""         # the receiver key set on the main station
    adapter: str = ""       # Linux: e.g. hci1
    send_every: float = 5   # seconds between sends
    keep_days: float = 7    # drop readings that couldn't be sent for this long

    @classmethod
    def load(cls, path: Path) -> "ReceiverSettings":
        try:
            data = json.loads(Path(path).read_text())
        except (OSError, ValueError):
            return cls()
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})

    def save(self, path: Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2))
        try:
            os.chmod(tmp, 0o600)  # holds the receiver key
        except OSError:
            pass
        os.replace(tmp, path)

    def problems(self) -> list[str]:
        out = []
        if not self.main.lower().startswith(("http://", "https://")):
            out.append("the main station's address must start with http:// or https://")
        if not self.site.strip() or len(self.site.strip()) > 40:
            out.append("give this receiver a site name of 1 to 40 characters")
        if len(self.token) < 16:
            out.append("enter the receiver key from the main station")
        return out


def endpoint(main: str) -> str:
    return main.rstrip("/") + "/api/receiver"


class Queue:
    """Readings waiting to be sent, in SQLite so they survive a restart."""

    def __init__(self, path: Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.execute("CREATE TABLE IF NOT EXISTS readings (id INTEGER PRIMARY KEY, t REAL, a TEXT, r REAL, d TEXT)")
        self.db.commit()
        self.lock = threading.Lock()

    def add(self, t: float, address: str | None, rssi: float, data: str) -> None:
        with self.lock:
            self.db.execute("INSERT INTO readings(t, a, r, d) VALUES (?,?,?,?)", (t, address, rssi, data))
            self.db.commit()

    def take(self, n: int = BATCH) -> list[tuple]:
        with self.lock:
            return self.db.execute("SELECT id, t, a, r, d FROM readings ORDER BY id LIMIT ?", (n,)).fetchall()

    def done(self, up_to_id: int) -> None:
        with self.lock:
            self.db.execute("DELETE FROM readings WHERE id <= ?", (up_to_id,))
            self.db.commit()

    def count(self) -> int:
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM readings").fetchone()[0]

    def prune(self, now: float, keep_days: float, max_rows: int = MAX_QUEUE) -> int:
        with self.lock:
            n = 0
            if keep_days > 0:
                n += self.db.execute("DELETE FROM readings WHERE t < ?", (now - keep_days * 86400,)).rowcount
            n += self.db.execute("DELETE FROM readings WHERE id NOT IN "
                                 "(SELECT id FROM readings ORDER BY id DESC LIMIT ?)", (max_rows,)).rowcount
            self.db.commit()
            return n

    def close(self) -> None:
        with self.lock:
            self.db.close()


def http_post(url: str, token: str, body: dict, timeout: float = 15) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {token}",
        "User-Agent": f"beaconsentinel-receiver/{__version__}"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read() or b"{}")


class Receiver:
    def __init__(self, settings: ReceiverSettings, queue: Queue, log=print, post=http_post):
        self.settings = settings
        self.queue = queue
        self.log = log
        self.post = post
        self._last: dict[str, float] = {}   # identifier -> last queued, to skip duplicates
        self.heard = 0
        self.sent = 0
        self.online: bool | None = None
        self.last_ok: float | None = None
        self.last_error = ""
        self.trackers: dict[str, float] = {}  # identifiers heard, for the window's count
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- listening (called by the Bluetooth scanner)
    def handle_service_data(self, address, rssi, service_data: dict, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        for key, value in (service_data or {}).items():
            if _norm_uuid(key) != FHN_UUID:
                continue
            payload = bytes(value)
            if parse_fhn(payload) is None:
                return False
            ident = payload.hex()
            if now - self._last.get(ident, 0) < 1.0:
                return False
            self._last[ident] = now
            self.trackers[ident] = now
            self.queue.add(now, address, float(rssi), ident)
            self.heard += 1
            return True
        return False

    def tick(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        for k in [k for k, t in self._last.items() if now - t > 60]:
            del self._last[k]
        for k in [k for k, t in self.trackers.items() if now - t > 60]:
            del self.trackers[k]

    def trackers_in_range(self) -> int:
        return len(self.trackers)

    # ---- sending
    def send_once(self, now: float | None = None) -> bool:
        """Send what's queued (or an "I'm here" with nothing in it). True if
        the main station took it."""
        now = time.time() if now is None else now
        s = self.settings
        rows = self.queue.take(BATCH)
        body = {"site": s.site.strip(), "version": __version__, "sent": now,
                "queued": max(0, self.queue.count() - len(rows)),
                "readings": [{"t": t, "a": a, "r": r, "d": d} for _id, t, a, r, d in rows]}
        try:
            self.post(endpoint(s.main), s.token, body)
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read() or b"{}").get("error") or e.reason
            except ValueError:
                msg = e.reason
            return self._failed(f"the main station said: {msg} (HTTP {e.code})")
        except (urllib.error.URLError, OSError, ValueError) as e:
            reason = getattr(e, "reason", e)
            return self._failed(f"can't reach the main station at {s.main} ({reason})")
        if rows:
            self.queue.done(rows[-1][0])
            self.sent += len(rows)
        if self.online is not True:
            waiting = self.queue.count()
            self.log(f"Connected to the main station as {s.site}."
                     + (f" Sending {waiting:,} readings saved while it was out of reach." if waiting > BATCH else ""))
        self.online, self.last_ok, self.last_error = True, now, ""
        return True

    def _failed(self, msg: str) -> bool:
        if self.online is not False or msg != self.last_error:
            self.log(msg[:1].upper() + msg[1:] + ". Readings are saved and sent when it's back.")
        self.online, self.last_error = False, msg
        return False

    def send_loop(self) -> None:
        delay = self.settings.send_every
        pruned = 0.0
        while not self._stop.is_set():
            ok = self.send_once()
            if ok and self.queue.count() > 0:
                delay = 0.2  # catching up
            elif ok:
                delay = self.settings.send_every
            else:
                delay = min(max(delay * 2, self.settings.send_every), 60)
            if time.time() - pruned > 3600:
                pruned = time.time()
                dropped = self.queue.prune(pruned, self.settings.keep_days)
                if dropped:
                    self.log(f"Dropped {dropped:,} old readings that couldn't be sent.")
            self._stop.wait(delay)

    def start_sending(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self.send_loop, name="receiver-send", daemon=True)
        self._thread.start()

    def stop_sending(self, timeout: float = 5) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)


async def run_receiver(receiver: Receiver, stop: asyncio.Event) -> None:
    """Listen with Bluetooth and send until `stop` is set."""
    from .scanner import run_scanner
    receiver.start_sending()
    try:
        await run_scanner(receiver, stop, adapter=receiver.settings.adapter or None)
    finally:
        receiver.stop_sending()
        receiver.send_once()  # one last try, so little waits in the queue
