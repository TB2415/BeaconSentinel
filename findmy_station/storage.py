"""SQLite log of arrivals, departures and (throttled) sightings."""

from __future__ import annotations

import csv
import sqlite3
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    tag TEXT NOT NULL,
    event TEXT NOT NULL,
    rssi REAL,
    detail TEXT,
    site TEXT              -- where it happened (the station or a receiver)
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS sightings (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    tag TEXT,              -- NULL for trackers that are not yours
    eid TEXT NOT NULL,
    address TEXT,
    rssi REAL,
    utp INTEGER NOT NULL DEFAULT 0,
    battery TEXT,
    site TEXT
);
CREATE INDEX IF NOT EXISTS sightings_ts ON sightings(ts);
CREATE INDEX IF NOT EXISTS sightings_others ON sightings(ts) WHERE tag IS NULL;
"""


_TZ = None  # None: the computer's own time zone


def set_timezone(name: str | None) -> None:
    """Show times in this IANA zone, e.g. America/New_York (EST/EDT).
    Empty means the computer's own zone."""
    global _TZ
    if not name:
        _TZ = None
        return
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        _TZ = ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"unknown time zone {name!r}; use a name like America/New_York") from None


def _dt(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, _TZ) if _TZ else datetime.fromtimestamp(ts).astimezone()


def iso(ts: float) -> str:
    """For files and the API: 2026-12-10T16:49:12-05:00."""
    return _dt(ts).isoformat(timespec="seconds")


def display_time(ts: float | None, with_date: bool = True) -> str:
    """For people: Dec 10, 2026 4:49:12 PM EST."""
    if ts is None:
        return ""
    d = _dt(ts)
    clock = f"{d.hour % 12 or 12}:{d:%M:%S} {'AM' if d.hour < 12 else 'PM'} {d.tzname()}"
    return f"{d:%b} {d.day}, {d.year} {clock}" if with_date else clock


def short_time(ts: float | None, now: float) -> str:
    """For people, leaving out what's obvious: 4:49 PM today, Dec 10, 4:49 PM
    this year, Dec 10, 2025, 4:49 PM before that."""
    if ts is None:
        return ""
    d, today = _dt(ts), _dt(now)
    clock = f"{d.hour % 12 or 12}:{d:%M} {'AM' if d.hour < 12 else 'PM'}"
    if d.date() == today.date():
        return clock
    return f"{d:%b} {d.day}, " + (f"{d.year}, " if d.year != today.year else "") + clock


def day_of(ts: float) -> date:
    return _dt(ts).date()


def day_bounds(day: date) -> tuple[float, float]:
    """When a day starts and ends in the zone times are shown in.  Not always
    24 hours apart: clocks change."""
    def start(d: date) -> float:
        at = datetime(d.year, d.month, d.day, tzinfo=_TZ)
        return (at if _TZ else at.astimezone()).timestamp()
    try:
        return start(day), start(day + timedelta(days=1))
    except (OverflowError, OSError, ValueError):
        raise ValueError(f"can't show the day {day}") from None


class Store:
    def __init__(self, path: Path, sighting_every: float = 30.0):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), check_same_thread=False)
        self.db.executescript(SCHEMA)
        for table in ("events", "sightings"):  # logs made before sites existed
            cols = [r[1] for r in self.db.execute(f"PRAGMA table_info({table})")]
            if "site" not in cols:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN site TEXT")
        self.db.commit()
        self.lock = threading.Lock()
        self.sighting_every = sighting_every
        self._last_sighting: dict[str, float] = {}

    def add_event(self, ts: float, tag: str, event: str, rssi: float | None, detail: str = "",
                  site: str | None = None) -> int:
        with self.lock:
            cur = self.db.execute("INSERT INTO events(ts, tag, event, rssi, detail, site) VALUES (?,?,?,?,?,?)",
                                  (ts, tag, event, rssi, detail, site or None))
            self.db.commit()
            return cur.lastrowid

    def add_sighting(self, ts: float, tag: str | None, eid: bytes, address: str | None,
                     rssi: float | None, utp: bool, battery: str | None = None, site: str | None = None) -> bool:
        key = (tag or eid.hex(), site)
        last = self._last_sighting.get(key)
        if last is not None and 0 <= ts - last < self.sighting_every:
            return False
        self._last_sighting[key] = ts
        with self.lock:
            self.db.execute(
                "INSERT INTO sightings(ts, tag, eid, address, rssi, utp, battery, site) VALUES (?,?,?,?,?,?,?,?)",
                (ts, tag, eid.hex(), address, rssi, int(utp), battery, site or None))
            self.db.commit()
        return True

    def events(self, since: float = 0, tag: str | None = None, limit: int | None = None,
               until: float | None = None, after_id: int | None = None, event: str | None = None,
               site: str | None = None) -> list[dict]:
        """Newest first, or oldest first when `after_id` is given (for apps that
        poll for what is new since the last id they saw)."""
        q = "SELECT id, ts, tag, event, rssi, detail, site FROM events WHERE ts >= ?"
        args: list = [since]
        if until is not None:
            q += " AND ts < ?"
            args.append(until)
        if tag:
            q += " AND lower(tag) = lower(?)"
            args.append(tag)
        if event:
            q += " AND event = ?"
            args.append(event.lower())
        if site:
            q += " AND lower(site) = lower(?)"
            args.append(site)
        if after_id is not None:
            q += " AND id > ? ORDER BY id ASC"
            args.append(int(after_id))
        else:
            q += " ORDER BY ts DESC, id DESC"
        if limit:
            q += f" LIMIT {int(limit)}"
        with self.lock:
            rows = self.db.execute(q, args).fetchall()
        return [dict(id=r[0], ts=r[1], time=iso(r[1]), tag=r[2], event=r[3], rssi=r[4], detail=r[5], site=r[6])
                for r in rows]

    def tags_in_log(self) -> list[str]:
        with self.lock:
            return [r[0] for r in self.db.execute("SELECT DISTINCT tag FROM events ORDER BY lower(tag)")]

    def sightings(self, tag: str | None = None, since: float = 0, until: float | None = None,
                  limit: int | None = 500, include_others: bool = False) -> list[dict]:
        q = "SELECT id, ts, tag, eid, address, rssi, utp, battery, site FROM sightings WHERE ts >= ?"
        args: list = [since]
        if until is not None:
            q += " AND ts < ?"
            args.append(until)
        if tag:
            q += " AND lower(tag) = lower(?)"
            args.append(tag)
        elif not include_others:
            q += " AND tag IS NOT NULL"
        q += " ORDER BY ts DESC"
        if limit:
            q += f" LIMIT {int(limit)}"
        with self.lock:
            rows = self.db.execute(q, args).fetchall()
        return [dict(id=r[0], ts=r[1], time=iso(r[1]), tag=r[2], rssi=r[5],
                     separated_from_owner=bool(r[6]), battery=r[7], site=r[8]) for r in rows]

    def last_battery(self, tag: str) -> str | None:
        """The last battery level a tag reported, from its latest readings."""
        with self.lock:
            rows = self.db.execute("SELECT battery FROM sightings WHERE lower(tag) = lower(?)"
                                   " ORDER BY ts DESC LIMIT 100", (tag,)).fetchall()
        return next((r[0] for r in rows if r[0]), None)

    def others(self, since: float, until: float, limit: int = 100, offset: int = 0,
               separated: bool = False, site: str | None = None) -> tuple[int, list[dict]]:
        """Trackers that aren't yours, as logged from `since` to `until`:
        (how many identifiers, one page of them, last heard first).

        One row per identifier.  Trackers change theirs (every 17 minutes or
        so), so one tracker is many rows; nothing here ties them together."""
        q = ("SELECT eid, MIN(ts), MAX(ts), COUNT(*), MAX(rssi), MAX(utp), GROUP_CONCAT(DISTINCT site),"
             " COUNT(*) OVER () FROM sightings WHERE tag IS NULL AND ts >= ? AND ts < ?")
        args: list = [since, until]
        if site:
            q += " AND lower(site) = lower(?)"
            args.append(site)
        q += " GROUP BY eid"
        if separated:
            q += " HAVING MAX(utp) = 1"
        q += " ORDER BY MAX(ts) DESC, eid LIMIT ? OFFSET ?"
        with self.lock:
            rows = self.db.execute(q, args + [int(limit), int(offset)]).fetchall()
        return (rows[0][7] if rows else 0), [
            dict(eid=r[0], first_ts=r[1], last_ts=r[2], readings=r[3], rssi=r[4], separated_from_owner=bool(r[5]),
                 site=r[6]) for r in rows]

    def others_around(self, since: float, until: float) -> tuple[float | None, float | None]:
        """When a tracker that isn't yours was last logged before `since`, and
        first logged from `until` on."""
        with self.lock:
            return (self.db.execute("SELECT MAX(ts) FROM sightings WHERE tag IS NULL AND ts < ?", (since,)).fetchone()[0],
                    self.db.execute("SELECT MIN(ts) FROM sightings WHERE tag IS NULL AND ts >= ?", (until,)).fetchone()[0])

    def tag_stats(self, tag: str, now: float) -> dict:
        """Visits and time present over the last day and week, from the log."""
        week = now - 7 * 86400
        with self.lock:
            rows = self.db.execute(
                "SELECT ts, event FROM events WHERE lower(tag) = lower(?) AND ts >= ? ORDER BY ts, id",
                (tag, week - 86400)).fetchall()
            first = self.db.execute("SELECT MIN(ts) FROM events WHERE lower(tag) = lower(?)", (tag,)).fetchone()[0]

        def present_seconds(start: float) -> float:
            total, since = 0.0, None
            for ts, ev in rows:
                if ev == "arrived":
                    since = ts
                elif ev == "left" and since is not None:
                    lo = max(since, start)
                    if ts > lo:
                        total += ts - lo
                    since = None
            if since is not None:
                total += now - max(since, start)
            return total

        def away_hours(start: float) -> float:
            # only count time since the tag was first logged
            if first is None:
                return 0.0
            span = now - max(start, first)
            return round(max(0.0, span - present_seconds(start)) / 3600, 1)

        return {
            "visits_24h": sum(1 for ts, ev in rows if ev == "arrived" and ts >= now - 86400),
            "visits_7d": sum(1 for ts, ev in rows if ev == "arrived" and ts >= week),
            "hours_here_24h": round(present_seconds(now - 86400) / 3600, 1),
            "hours_here_7d": round(present_seconds(week) / 3600, 1),
            "hours_away_24h": away_hours(now - 86400),
            "hours_away_7d": away_hours(week),
            "first_logged": iso(first) if first else None,
            "first_logged_ts": first,
        }

    def prune(self, now: float, keep_sightings_days: float, keep_events_days: float) -> tuple[int, int]:
        """Delete old rows. 0 days means keep forever. Returns (events, sightings) deleted."""
        out = []
        with self.lock:
            for table, days in (("events", keep_events_days), ("sightings", keep_sightings_days)):
                if days and days > 0:
                    out.append(self.db.execute(f"DELETE FROM {table} WHERE ts < ?", (now - days * 86400,)).rowcount)
                else:
                    out.append(0)
            self.db.commit()
        return out[0], out[1]

    def size_bytes(self) -> int:
        try:
            return self.path.stat().st_size
        except OSError:
            return 0

    def counts(self) -> dict:
        with self.lock:
            return {
                "events": self.db.execute("SELECT COUNT(*) FROM events").fetchone()[0],
                "sightings": self.db.execute("SELECT COUNT(*) FROM sightings").fetchone()[0],
            }

    def export_events_csv(self, out, since: float = 0, **filters) -> int:
        """Write a CSV to a path or an open text file."""
        rows = self.events(since, **filters)
        if filters.get("after_id") is None:
            rows.reverse()  # oldest first
        if hasattr(out, "write"):
            return self._write_csv(out, rows)
        with open(out, "w", newline="") as f:
            return self._write_csv(f, rows)

    @staticmethod
    def _write_csv(f, rows) -> int:
        w = csv.writer(f)
        w.writerow(["id", "time", "tag", "event", "rssi", "detail", "site"])
        for r in rows:
            w.writerow([r["id"], r["time"], r["tag"], r["event"], r["rssi"], r["detail"], r["site"] or ""])
        return len(rows)

    def close(self) -> None:
        with self.lock:
            self.db.close()
