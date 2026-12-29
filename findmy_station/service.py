"""Runs the scanner on a background thread and calibrates new tags by itself.

Used by both the command line (`run`) and the desktop window (`gui`).
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from .calibrate import calibrate_tag
from .station import Station


@dataclass
class Settings:
    away: float = 180            # seconds unheard before "left"
    min_rssi: float = -100       # ignore weaker sightings
    arrive_hits: int = 2         # sightings needed to count as "arrived"...
    arrive_within: float = 60    # ...within this many seconds
    rssi_at_1m: float = -60.0    # for the distance estimate
    max_years: float = 3.0       # how far back calibration searches a tag's clock
    added: str = ""              # YYYY-MM-DD the tags were added to the account, speeds calibration
    adapter: str = ""            # Linux: e.g. hci1
    http: str = ""               # e.g. 0.0.0.0:8090 to serve the web pages
    keep_sightings_days: float = 30   # delete signal readings older than this (0 = keep forever)
    keep_events_days: float = 0       # delete arrivals/departures older than this (0 = keep forever)
    sighting_every: float = 30   # store at most one signal reading per tag per N seconds
    log_others: bool = False     # also log sightings of trackers that are not yours
    on_event: str = ""           # command to run on each arrival/departure
    api_token: str = ""          # if set, /api/ needs "Authorization: Bearer <token>"
    cors: str = ""               # origin allowed to call /api/ from a browser app, e.g. http://erp.lan
    webhook: str = ""            # URL to POST each arrival/departure to
    webhook_secret: str = ""     # signs webhook bodies (X-Findmy-Signature)
    timezone: str = ""           # e.g. America/New_York; blank = this computer's zone
    web_user: str = ""           # web page login; no login while web_password is empty
    web_password: str = ""       # PBKDF2 hash, never the password itself
    local_scan: bool = True      # listen with this PC's own Bluetooth
    site_name: str = "Main"      # this PC's site, when receivers at other sites send to it
    receiver_token: str = ""     # receivers send this key; blank = don't accept receivers
    site_switch_db: float = 5.0  # a tag changes site when another hears it this much stronger

    @classmethod
    def load(cls, path: Path) -> "Settings":
        try:
            data = json.loads(Path(path).read_text())
        except (OSError, ValueError):
            return cls()
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)

    def save(self, path: Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2))
        try:
            os.chmod(tmp, 0o600)  # holds the API token, webhook secret and login hash
        except OSError:
            pass
        os.replace(tmp, path)

    def added_ts(self) -> float | None:
        return datetime.fromisoformat(self.added).timestamp() if self.added else None

    def copy(self) -> "Settings":
        return Settings(**asdict(self))


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    type: type
    group: str
    secret: bool = False        # never shown back; blank keeps the current value
    restart: bool = False       # takes effect when the station restarts
    web: bool = True            # can be changed from the web page


# One list drives the desktop window, the web settings page and validation.
FIELDS = [
    Field("away", "Count a tag as left after this many seconds unheard", float, "Detection"),
    Field("min_rssi", "Ignore signals weaker than (dBm)", float, "Detection"),
    Field("arrive_hits", "Sightings needed to count as arrived", int, "Detection"),
    Field("arrive_within", "...within this many seconds", float, "Detection"),
    Field("rssi_at_1m", "Signal at 1 m from this PC, for distances (dBm)", float, "Detection"),
    Field("adapter", "Bluetooth adapter (Linux, e.g. hci1; blank = default)", str, "Detection", restart=True),
    Field("local_scan", "Listen with this PC's Bluetooth", bool, "Detection", restart=True),
    Field("timezone", "Time zone (e.g. America/New_York; blank = this computer's)", str, "Log"),
    Field("keep_events_days", "Keep arrivals and departures for (days, 0 = forever)", float, "Log"),
    Field("keep_sightings_days", "Keep signal readings for (days, 0 = forever)", float, "Log"),
    Field("sighting_every", "Store one signal reading per tag every (seconds)", float, "Log"),
    Field("log_others", "Also log trackers that aren't yours", bool, "Log"),
    Field("http", "Web page address (e.g. 0.0.0.0:8090; blank = off)", str, "Web and API", restart=True),
    Field("api_token", "API token (blank = no token)", str, "Web and API", secret=True),
    Field("cors", "Browser app allowed to call the API (e.g. http://erp.lan)", str, "Web and API"),
    Field("webhook", "Send each arrival and departure to (URL)", str, "Web and API"),
    Field("webhook_secret", "Webhook signing secret", str, "Web and API", secret=True),
    Field("receiver_token", "Receiver key (blank = don't accept receivers)", str, "Sites", secret=True),
    Field("site_name", "This station's site name", str, "Sites"),
    Field("site_switch_db", "Move a tag to another site when it hears it stronger by (dB)", float, "Sites"),
    Field("on_event", "Command to run on each arrival and departure", str, "Advanced", web=False),
    Field("max_years", "Search tag clocks back this many years", float, "Advanced"),
    Field("added", "Date tags were added to the account (YYYY-MM-DD)", str, "Advanced"),
]
FIELD_BY_KEY = {f.key: f for f in FIELDS}


def parse_field(key: str, raw) -> object:
    """Turn what someone typed into a setting's value, or raise ValueError
    with a message that says what's wrong."""
    f = FIELD_BY_KEY[key]
    if f.type is bool:
        return raw if isinstance(raw, bool) else str(raw).strip().lower() in ("1", "true", "yes", "on")
    raw = str(raw).strip()
    if f.type in (int, float):
        try:
            v = f.type(raw)
        except ValueError:
            raise ValueError("enter a number" if f.type is float else "enter a whole number") from None
        if key in ("keep_events_days", "keep_sightings_days", "sighting_every", "away", "arrive_within",
                   "max_years", "site_switch_db") and v < 0:
            raise ValueError("can't be negative")
        if key == "arrive_hits" and v < 1:
            raise ValueError("must be at least 1")
        return v
    if key == "http" and raw:
        port = raw.rpartition(":")[2]
        if not port.isdigit() or not 0 < int(port) < 65536:
            raise ValueError("use a port, or address:port, e.g. 0.0.0.0:8090")
    if key in ("webhook", "cors") and raw and not raw.lower().startswith(("http://", "https://")):
        raise ValueError("must start with http:// or https://")
    if key == "site_name":
        from .station import clean_site_name
        return clean_site_name(raw) if raw else "Main"
    if key == "receiver_token" and raw and len(raw) < 16:
        raise ValueError("use at least 16 characters (the receiver-key command makes one)")
    if key == "added" and raw:
        try:
            datetime.fromisoformat(raw)
        except ValueError:
            raise ValueError("use YYYY-MM-DD") from None
    if key == "timezone" and raw:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try:
            ZoneInfo(raw)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("unknown time zone; use a name like America/New_York") from None
    return raw


def apply_settings(station: Station, current: Settings, new: Settings, log=print) -> list[str]:
    """Copy `new` into `current` (the object everything else reads) and
    apply what can change while running.  Returns the labels of changed
    settings that only take effect after a restart."""
    from .storage import set_timezone
    restart = [f.label for f in FIELDS if f.restart and getattr(new, f.key) != getattr(current, f.key)]
    webhook_changed = (new.webhook, new.webhook_secret) != (current.webhook, current.webhook_secret)
    current.__dict__.update(new.copy().__dict__)
    p = station.presence
    p.away_after, p.min_rssi = current.away, current.min_rssi
    p.arrive_hits, p.arrive_within = current.arrive_hits, current.arrive_within
    station.rssi_at_1m = current.rssi_at_1m
    station.log_others = current.log_others
    station.site = current.site_name or "Main"
    station.site_switch_db = current.site_switch_db
    station.accept_receivers = bool(current.receiver_token)
    station.on_event = current.on_event or None
    if station.store:
        station.store.sighting_every = current.sighting_every
    set_timezone(current.timezone)
    if webhook_changed or (current.webhook and station.webhook is None):
        from .webhook import Webhook
        station.webhook = Webhook(current.webhook, current.webhook_secret, log=log) if current.webhook else None
    return restart


def calibrate_pending(station: Station, max_years: float = 3.0, since: float | None = None,
                      log=print, on_start=None, long_last: dict | None = None,
                      long_every: float = 0.0) -> int:
    """Try to find the clock of every tag that has none yet, using the
    identifiers the station has heard but not matched.  Returns how many
    tags were calibrated.  With `long_last` (tag name -> when its full search
    last ran), a tag's full search runs at most every `long_every` seconds,
    so tags that are out of range don't keep every CPU core busy."""
    found = 0
    obs = dict(station.observations)
    # Quick guesses for every tag first, so tags with a good hint match within
    # seconds; then the long search, tag by tag.
    for stage in ("quick", "long"):
        for tag in list(station.tag_store.tags):
            if tag.clock_offset is not None:
                continue
            if stage == "long" and long_last is not None:
                if time.time() - long_last.get(tag.name, 0.0) < long_every:
                    continue
                long_last[tag.name] = time.time()
            if on_start:
                on_start(tag.name)
            if stage == "quick":
                log(f"Calibrating {tag.name} against {len(obs)} identifiers heard (quick check)...")
            else:
                log(f"Calibrating {tag.name}: full search...")
            hint = tag.paired if tag.paired else since
            off = calibrate_tag(tag.key, obs, tag.curve, max_years=max_years, since=hint, log=log, stage=stage)
            if off is None:
                if stage == "long":
                    log(f"  {tag.name}: no match yet (is it in range? is the key right?)"
                        + (f" Next full search in {int(long_every // 60)} minutes." if long_last is not None and long_every else ""))
                continue
            with station.lock:
                tag.clock_offset = off
                station.tag_store.save()
            found += 1
            log(f"  {tag.name}: matched. Clock offset {off:+,} s.")
    return found


def refind_quiet(station: Station, tags: list, log=print, on_start=None, now: float | None = None) -> int:
    """Look again for the clock of tags that had one but stopped matching
    while other Find Hub identifiers were heard.  Returns how many were found."""
    now = time.time() if now is None else now
    found = 0
    obs = dict(station.observations)
    for tag in tags:
        if tag.clock_offset is None:
            continue
        if on_start:
            on_start(tag.name)
        log(f"{tag.name} hasn't matched for a while; checking whether its clock moved "
            f"({len(obs)} identifiers heard)...")
        near = int(now) + tag.clock_offset
        off = calibrate_tag(tag.key, obs, tag.curve, since=None, log=log, stage="near", near=near, now=now)
        if off is None:
            log(f"  {tag.name}: no clock change found (it's probably just out of range).")
            continue
        with station.lock:
            old = tag.clock_offset
            tag.clock_offset = off
            station.tag_store.save()
        found += 1
        log(f"  {tag.name}: found again. Its clock moved by {off - old:+,} s.")
    return found


class StationService:
    def __init__(self, station: Station, settings: Settings | None = None, log=print, feeder=None,
                 retry_every: float = 120):
        self.station = station
        self.settings = settings or Settings()
        station.site = self.settings.site_name or "Main"
        station.site_switch_db = self.settings.site_switch_db
        station.accept_receivers = bool(self.settings.receiver_token)
        station.local_scan = self.settings.local_scan or feeder is not None
        self.log = log
        self.feeder = feeder  # async callable replacing the Bluetooth scanner (demo/tests)
        self.retry_every = retry_every
        self.thread: threading.Thread | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.stop_event: asyncio.Event | None = None
        self.error: str | None = None
        self.running = False
        self.calibrating: str | None = None
        self._cal_busy = False
        self._cal_last = 0.0
        self._cal_tried: set[bytes] = set()
        self.refind_after = 600.0    # a tag with a clock, unmatched this long...
        self.refind_every = 1800.0   # ...has its clock checked again at most this often
        self._refind_last: dict[str, float] = {}
        self.long_every = 1800.0     # full clock search for one tag at most this often
        self._long_last: dict[str, float] = {}
        self._pruned_at = 0.0
        self.prune_every = 3600.0

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.error = None
        self.thread = threading.Thread(target=self._thread_main, name="scanner", daemon=True)
        self.thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        if self.loop and self.stop_event:
            try:
                self.loop.call_soon_threadsafe(self.stop_event.set)
            except RuntimeError:
                pass
        if self.thread:
            self.thread.join(timeout)

    def is_alive(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def _thread_main(self) -> None:
        try:
            asyncio.run(self._main())
        except BaseException as e:  # SystemExit from the scanner carries a readable message
            self.error = str(e) if isinstance(e, SystemExit) else f"{type(e).__name__}: {e}"
            self.log(self.error)
        finally:
            self.running = False

    async def _main(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.stop_event = asyncio.Event()
        self.running = True
        if self.feeder:
            await self.feeder(self.station, self.stop_event, self.on_tick)
        elif not self.settings.local_scan:
            await self._tick_only()
        else:
            from .scanner import run_scanner
            await run_scanner(self.station, self.stop_event, on_tick=self.on_tick,
                              adapter=self.settings.adapter or None)

    async def _tick_only(self, every: float = 5.0) -> None:
        """No Bluetooth on this PC: only receivers feed the station."""
        self.log("This PC's Bluetooth is off in the settings; listening only to receivers.")
        while not self.stop_event.is_set():
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=every)
            except asyncio.TimeoutError:
                pass
            self.station.tick(time.time())
            self.on_tick()

    def apply(self, new: Settings) -> list[str]:
        """Change settings while running; returns what needs a restart."""
        restart = apply_settings(self.station, self.settings, new, self.log)
        self._pruned_at = 0.0  # tidy with the new retention soon
        return restart

    def on_tick(self) -> None:
        self.maybe_calibrate()
        self.maybe_prune()

    # ---------------------------------------------------------- log storage
    def maybe_prune(self, now: float | None = None) -> None:
        store = self.station.store
        now = time.time() if now is None else now
        if store is None or now - self._pruned_at < self.prune_every:
            return
        self._pruned_at = now
        try:
            ev, si = store.prune(now, self.settings.keep_sightings_days, self.settings.keep_events_days)
        except Exception as e:  # a locked or damaged database shouldn't stop the scanner
            self.log(f"Couldn't tidy the log: {type(e).__name__}: {e}")
            return
        if ev or si:
            self.log(f"Tidied the log: removed {si:,} old signal readings and {ev:,} old arrivals/departures.")

    # ---------------------------------------------------------- calibration
    def recalibrate(self, name: str) -> None:
        tag = self.station.tag_store.get(name)
        if tag is None:
            return
        with self.station.lock:
            tag.clock_offset = None
            self.station.tag_store.save()
        self._cal_tried.clear()
        self._cal_last = 0.0
        self._long_last.pop(name, None)

    def quiet_tags(self, now: float | None = None) -> list:
        """Tags with a clock that no advert has matched for `refind_after`
        seconds while unmatched Find Hub identifiers were heard.  Their clock
        may have moved (or restarted, e.g. after a battery change); a tag that
        is simply away is checked at most every `refind_every` seconds."""
        now = time.time() if now is None else now
        st = self.station
        out = []
        for t in st.tag_store.tags:
            if t.clock_offset is None:
                continue
            quiet_since = st.last_match.get(t.name, st.started)
            if now - quiet_since < self.refind_after:
                continue
            if now - self._refind_last.get(t.name, 0.0) < self.refind_every:
                continue
            if any(o.last_seen > quiet_since for o in st.observations.values()):
                out.append(t)
        return out

    def maybe_calibrate(self) -> None:
        if self._cal_busy:
            return
        now = time.time()
        quiet = self.quiet_tags(now)
        pending = any(t.clock_offset is None for t in self.station.tag_store.tags)
        heard = set(self.station.observations)
        if pending and (heard - self._cal_tried) and now - self._cal_last >= self.retry_every:
            self._cal_last = now
            self._cal_tried |= heard
        else:
            pending = False
        if not pending and not quiet:
            return
        self._cal_busy = True
        for t in quiet:
            self._refind_last[t.name] = now

        def work():
            try:
                if quiet:
                    refind_quiet(self.station, quiet, log=self.log,
                                 on_start=lambda n: setattr(self, "calibrating", n))
                if pending:
                    calibrate_pending(self.station, self.settings.max_years, self.settings.added_ts(),
                                      log=self.log, on_start=lambda n: setattr(self, "calibrating", n),
                                      long_last=self._long_last, long_every=self.long_every)
            except Exception as e:
                self.log(f"Calibration failed: {type(e).__name__}: {e}")
            finally:
                self.calibrating = None
                self._cal_busy = False

        threading.Thread(target=work, name="calibrate", daemon=True).start()
