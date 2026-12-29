"""The station: turns advertisements into sightings, arrivals and departures.

This part has no Bluetooth code, so it can be driven by the real scanner
(scanner.py), by receivers at other sites (receiver.py, through the web
server), or by the simulator (demo.py / tests).

Sites: everything this PC hears is at `site`.  Receivers at other places send
what they hear with their own site name.  A tag is *here* while any site hears
it; it is *at* the site that hears it most strongly, and changing site logs a
"moved" event.  With no receivers this is exactly the single-PC station.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass, field

from .adparse import FhnFrame, from_service_data, parse_fhn
from .calibrate import Observation
from .presence import Event, PresenceTracker
from .proximity import DEFAULT_RSSI_AT_1M, Smoother, estimate_distance, proximity_label
from .storage import Store, iso
from .tags import Matcher, Tag, TagStore


@dataclass
class Unknown:
    """A Find Hub tracker that is not one of yours (identifier not matched)."""
    eid: bytes
    address: str | None
    first_seen: float
    last_seen: float
    rssi: float
    utp: bool
    site: str = ""


# A receiver that hasn't been in touch for this long counts as offline.  Its
# tags keep their status (they may well still be there) for up to RECEIVER_HOLD
# seconds, then count as left at the time they were last heard.
RECEIVER_OFFLINE = 60.0
RECEIVER_HOLD = 3600.0
# Readings older than this when they reach the station (a receiver catching up
# after being offline) go into the log but don't change who is here right now.
LATE_AFTER = 30.0
MAX_FRAMES_PER_BATCH = 5000
_SITE_OK = re.compile(r"^[^\x00-\x1f\x7f]{1,40}$")


def clean_site_name(name) -> str:
    """A site name as typed, or ValueError."""
    name = str(name or "").strip()
    if not _SITE_OK.match(name):
        raise ValueError("a site name is 1 to 40 characters")
    return name


@dataclass
class Receiver:
    """Another PC that listens at its own site and sends what it hears."""
    site: str
    address: str
    first_seen: float
    last_contact: float
    readings: int = 0
    late: int = 0
    queued: int = 0
    version: str = ""
    offline_logged: bool = False


@dataclass
class Station:
    tag_store: TagStore
    store: Store | None = None
    presence: PresenceTracker = field(default_factory=PresenceTracker)
    rssi_at_1m: float = DEFAULT_RSSI_AT_1M
    on_event: str | None = None  # command to run for each event
    log_others: bool = False  # also log sightings of trackers that are not yours
    log: callable = print
    webhook: object = None  # webhook.Webhook, to push events to an app or ERP
    site: str = "Main"      # name of this PC's own site
    site_switch_db: float = 5.0   # another site must be this much stronger to take a tag
    site_stale: float = 60.0      # a site that hasn't heard a tag for this long can't hold it
    accept_receivers: bool = False
    local_scan: bool = True       # this PC listens with its own Bluetooth

    def __post_init__(self):
        self.matcher = Matcher(self.tag_store.tags)
        self.smooth = Smoother()
        self.site_smooth = Smoother()            # per tag and site
        self.site_seen: dict[str, dict[str, float]] = {}  # tag -> site -> last heard
        self.tag_site: dict[str, str] = {}       # tag -> site it is (or was last) at
        self.receivers: dict[str, Receiver] = {}
        self.unknown: dict[bytes, Unknown] = {}
        self.observations: dict[bytes, Observation] = {}  # unmatched EIDs, for calibration
        self.lock = threading.Lock()
        self.adverts = 0
        self.started = time.time()
        self.last_match: dict[str, float] = {}   # tag -> when a live advert last matched it
        self._resume_from_log()

    def _resume_from_log(self, now: float | None = None) -> None:
        """After a restart, pick up where the log left off: a tag whose last
        event was an arrival (or a move between sites) is still here, so it
        doesn't log a new "arrived" when it is heard again.  It gets
        `away_after` seconds to be heard; if it isn't, it leaves at the time
        it was last heard.  A tag whose last event was "left" remembers when
        it was last heard and where, and its next arrival can say how long it
        was away.  Each tag also keeps the battery level it last reported."""
        if not self.store:
            return
        now = time.time() if now is None else now
        for t in self.tag_store.tags:
            last = self.store.events(tag=t.name, limit=1)
            seen = self.store.sightings(tag=t.name, limit=1)
            st = self.presence.state(t.name)
            if seen:
                st.battery = seen[0]["battery"] or self.store.last_battery(t.name)
            if not last or last[0]["event"] == "left":  # away
                times = [x["ts"] for x in seen if x["rssi"] is None or x["rssi"] >= self.presence.min_rssi]
                if last:
                    st.left_at = last[0]["ts"]
                    times.append(st.left_at)
                    if last[0].get("site"):
                        self.tag_site[t.name] = last[0]["site"]
                st.last_seen = max(times, default=None)
                continue
            ev = last[0]
            if ev["event"] not in ("arrived", "moved"):
                continue
            arrived = ev if ev["event"] == "arrived" else next(
                iter(self.store.events(tag=t.name, event="arrived", limit=1)), None)
            st.present = True
            st.arrived_at = arrived["ts"] if arrived else ev["ts"]
            st.last_seen = max([ev["ts"]] + [x["ts"] for x in seen])
            st.hold_until = max(now, st.last_seen) + self.presence.away_after
            if ev.get("site"):
                self.tag_site[t.name] = ev["site"]

    # ---- input ------------------------------------------------------------
    def handle_service_data(self, address: str | None, rssi: float, service_data: dict,
                            now: float | None = None) -> None:
        frame, _model = from_service_data(service_data)
        if frame is not None:
            self.handle_frame(address, rssi, frame, now)

    def handle_frame(self, address: str | None, rssi: float, frame: FhnFrame,
                     now: float | None = None, site: str | None = None, late: bool = False) -> None:
        """One Find Hub advertisement, heard at `site` (default: this PC).
        `late` readings are logged but don't change who is here now."""
        now = time.time() if now is None else now
        site = site or self.site
        with self.lock:
            self.adverts += 1
            m = self.matcher.match(frame, now)
            if m is None:
                self._unknown(address, rssi, frame, now, site, late)
                return
            if m.offset_changed:
                self.tag_store.save()
            name = m.tag.name
            if not late:
                self.last_match[name] = max(self.last_match.get(name, now), now)
            if self.store:
                self.store.add_sighting(now, name, frame.eid, address, rssi,
                                        m.unwanted_tracking_mode, m.battery, site)
            if late:
                st = self.presence.state(name)
                if st.present and self.tag_site.get(name) == site and rssi >= self.presence.min_rssi:
                    st.last_seen = max(st.last_seen or now, now)
                return
            avg = self.site_smooth.update(f"{name}\n{site}", rssi)
            seen = self.site_seen.setdefault(name, {})
            seen[site] = max(seen.get(site, now), now)
            st = self.presence.state(name)
            was_present = st.present
            ev = self.presence.sighting(name, avg, now, m.battery)
            if avg < self.presence.min_rssi:
                seen.pop(site, None)  # too weak to count here
            old = self.tag_site.get(name)
            best = self._best_site(name, now, old if was_present else None) or site
            self.tag_site[name] = best
            self.smooth.values[name] = self.site_smooth.values.get(f"{name}\n{best}", avg)
            if ev:
                ev.site = best
                self._emit(ev)
            elif was_present and old and best != old:
                self._emit(Event(now, name, "moved", self.smooth.values[name], f"from {old} to {best}", best))

    def _best_site(self, name: str, now: float, current: str | None) -> str | None:
        """The site that hears a tag most strongly.  The current site keeps it
        unless another is `site_switch_db` stronger or it has stopped hearing it."""
        seen = self.site_seen.get(name, {})
        live = {s: self.site_smooth.values.get(f"{name}\n{s}") for s, t in seen.items()
                if now - t <= self.site_stale}
        live = {s: v for s, v in live.items() if v is not None}
        if not live:
            return current
        top = max(live, key=live.get)
        if current in live and live[top] < live[current] + self.site_switch_db:
            return current
        return top

    def _unknown(self, address, rssi, frame: FhnFrame, now: float, site: str = "", late: bool = False) -> None:
        u = self.unknown.get(frame.eid)
        if u is None:
            u = self.unknown[frame.eid] = Unknown(frame.eid, address, now, now, rssi, frame.unwanted_tracking_mode, site)
        if not late or now >= u.last_seen:
            u.last_seen, u.rssi, u.address, u.site = max(u.last_seen, now), rssi, address, site
        obs = self.observations.get(frame.eid)
        if obs is None:
            self.observations[frame.eid] = Observation(now, now)
        else:
            obs.last_seen = now
        if self.store and self.log_others:
            self.store.add_sighting(now, None, frame.eid, address, rssi, frame.unwanted_tracking_mode, site=site)

    # ---- receivers --------------------------------------------------------
    def receive(self, site: str, readings: list, sent: float | None = None, address: str = "",
                version: str = "", queued: int = 0, now: float | None = None) -> dict:
        """A batch from a receiver: [{"t": time, "a": address, "r": rssi,
        "d": hex of the Find Hub service data}].  Times are moved by the
        difference between the receiver's clock (`sent`) and ours."""
        now = time.time() if now is None else now
        site = clean_site_name(site)
        if site.lower() == self.site.lower():
            raise ValueError(f"{site} is this station's own site name; give the receiver another name")
        if not isinstance(readings, list) or len(readings) > MAX_FRAMES_PER_BATCH:
            raise ValueError(f"send a list of at most {MAX_FRAMES_PER_BATCH} readings")
        skew = 0.0
        if isinstance(sent, (int, float)) and abs(now - sent) < 10 * 365 * 86400:
            skew = now - float(sent)
        good, bad = [], 0
        for x in readings:
            try:
                t = min(float(x["t"]) + skew, now)
                rssi = float(x["r"])
                frame = parse_fhn(bytes.fromhex(str(x["d"])))
                addr = str(x.get("a") or "")[:40] or None
            except (KeyError, TypeError, ValueError):
                frame = None
            if frame is None or not -130 <= rssi <= 20:
                bad += 1
                continue
            good.append((t, addr, rssi, frame))
        with self.lock:
            r = self.receivers.get(site)
            if r is None:
                r = self.receivers[site] = Receiver(site, address, now, now)
                self.log(f"Receiver {site} connected from {address or 'unknown address'}.")
            elif r.offline_logged:
                self.log(f"Receiver {site} is back online.")
            r.address, r.last_contact, r.version, r.offline_logged = address, now, str(version)[:20], False
            r.queued = max(0, int(queued)) if isinstance(queued, (int, float)) else 0
        late = 0
        for t, addr, rssi, frame in sorted(good, key=lambda g: g[0]):
            is_late = now - t > LATE_AFTER
            late += is_late
            self.handle_frame(addr, rssi, frame, t, site=site, late=is_late)
        with self.lock:
            r.readings += len(good)
            r.late += late
        return {"ok": True, "accepted": len(good), "late": late, "rejected": bad}

    def _held(self, name: str, now: float) -> bool:
        r = self.receivers.get(self.tag_site.get(name, ""))
        return r is not None and RECEIVER_OFFLINE < now - r.last_contact <= RECEIVER_HOLD

    @property
    def multi_site(self) -> bool:
        return self.accept_receivers or bool(self.receivers)

    # ---- time -------------------------------------------------------------
    def tick(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self.lock:
            for r in self.receivers.values():
                if now - r.last_contact > RECEIVER_OFFLINE and not r.offline_logged:
                    r.offline_logged = True
                    self.log(f"Receiver {r.site} is offline (last heard from {iso(r.last_contact)}). "
                             "Its tags keep their status for up to an hour.")
            for ev in self.presence.tick(now, hold=lambda n: self._held(n, now)):
                ev.site = self.tag_site.get(ev.tag, "")
                self.smooth.reset(ev.tag)
                for key in [k for k in self.site_smooth.values if k.startswith(ev.tag + "\n")]:
                    self.site_smooth.reset(key)
                self.site_seen.pop(ev.tag, None)
                self._emit(ev)
            # forget unknown identifiers not heard for 30 minutes
            for eid in [e for e, u in self.unknown.items() if now - u.last_seen > 1800]:
                del self.unknown[eid]
            for eid in [e for e, o in self.observations.items() if now - o.last_seen > 3 * 3600]:
                del self.observations[eid]

    def _emit(self, ev: Event) -> None:
        msg = f"{iso(ev.time)}  {ev.tag:<20} {ev.kind.upper():<8}"
        if ev.site and self.multi_site and ev.kind != "moved":
            msg += f" at {ev.site}"
        if ev.rssi is not None:
            msg += f" rssi {ev.rssi:.0f} dBm"
        if ev.detail:
            msg += f"  ({ev.detail})"
        self.log(msg)
        event_id = None
        if self.store:
            event_id = self.store.add_event(ev.time, ev.tag, ev.kind, ev.rssi, ev.detail, ev.site)
        if self.webhook:
            self.webhook.send({"id": event_id, "tag": ev.tag, "event": ev.kind, "time": iso(ev.time),
                               "ts": ev.time, "rssi": None if ev.rssi is None else round(ev.rssi),
                               "detail": ev.detail or "", "site": ev.site or ""})
        if self.on_event:
            env = dict(os.environ, FINDMY_TAG=ev.tag, FINDMY_EVENT=ev.kind,
                       FINDMY_TIME=iso(ev.time), FINDMY_RSSI="" if ev.rssi is None else f"{ev.rssi:.0f}",
                       FINDMY_DETAIL=ev.detail, FINDMY_SITE=ev.site or "")
            try:
                subprocess.Popen(shlex.split(self.on_event), env=env)
            except OSError as e:
                self.log(f"on-event command failed: {e}")

    # ---- views ------------------------------------------------------------
    def snapshot(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        with self.lock:
            tags = []
            for t in self.tag_store.tags:
                st = self.presence.state(t.name)
                rssi = self.smooth.values.get(t.name)
                heard = [{"site": s, "rssi": round(self.site_smooth.values[f"{t.name}\n{s}"]),
                          "seconds_ago": int(now - ts)}
                         for s, ts in sorted(self.site_seen.get(t.name, {}).items(), key=lambda x: -x[1])
                         if now - ts <= self.site_stale and f"{t.name}\n{s}" in self.site_smooth.values]
                tags.append({
                    "name": t.name,
                    "calibrated": t.clock_offset is not None,
                    "present": st.present,
                    "since": iso(st.arrived_at) if st.present and st.arrived_at else None,
                    "since_ts": st.arrived_at if st.present else None,
                    "last_seen_ts": st.last_seen,
                    "last_seen": iso(st.last_seen) if st.last_seen else None,
                    "seconds_since_seen": None if st.last_seen is None else int(now - st.last_seen),
                    "rssi": None if rssi is None else round(rssi),
                    "distance_m": None if rssi is None or not st.present else estimate_distance(rssi, self.rssi_at_1m),
                    "proximity": None if rssi is None or not st.present else proximity_label(rssi, self.rssi_at_1m),
                    "battery": st.battery,
                    "site": self.tag_site.get(t.name) if st.present else None,
                    "last_site": self.tag_site.get(t.name),
                    "heard_at": heard,
                })
            others = [
                {"eid": u.eid.hex()[:12], "address": u.address, "last_seen_ts": u.last_seen, "rssi": round(u.rssi), "utp": u.utp,
                 "seen_for_s": int(u.last_seen - u.first_seen), "site": u.site}
                for u in self.unknown.values() if now - u.last_seen < 300
            ]
            sites = self._sites(now, tags)
        return {"time": iso(now), "adverts": self.adverts, "tags": tags, "other_trackers": others,
                "multi_site": self.multi_site, "sites": sites}

    def _sites(self, now: float, tags: list[dict]) -> list[dict]:
        here = {}
        for t in tags:
            if t["site"]:
                here[t["site"]] = here.get(t["site"], 0) + 1
        out = []
        if self.local_scan:
            out.append({"site": self.site, "kind": "this station", "online": True, "last_contact_ts": now,
                        "tags_here": here.get(self.site, 0), "readings": None, "queued": 0})
        for r in sorted(self.receivers.values(), key=lambda r: r.site.lower()):
            out.append({"site": r.site, "kind": "receiver", "online": now - r.last_contact <= RECEIVER_OFFLINE,
                        "last_contact_ts": r.last_contact, "last_contact": iso(r.last_contact),
                        "address": r.address, "version": r.version, "tags_here": here.get(r.site, 0),
                        "readings": r.readings, "late_readings": r.late, "queued": r.queued})
        return out

    def sites(self, now: float | None = None) -> list[dict]:
        return self.snapshot(now)["sites"]
