"""The station: turns advertisements into sightings, arrivals and departures.

This part has no Bluetooth code, so it can be driven by the real scanner
(scanner.py) or by the simulator (demo.py / tests).
"""

from __future__ import annotations

import os
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass, field

from .adparse import FhnFrame, from_service_data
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

    def __post_init__(self):
        self.matcher = Matcher(self.tag_store.tags)
        self.smooth = Smoother()
        self.unknown: dict[bytes, Unknown] = {}
        self.observations: dict[bytes, Observation] = {}  # unmatched EIDs, for calibration
        self.lock = threading.Lock()
        self.adverts = 0
        self._resume_from_log()

    def _resume_from_log(self) -> None:
        """After a restart, remember when each tag last left, so its next
        arrival can say how long it was away."""
        if not self.store:
            return
        for t in self.tag_store.tags:
            last = self.store.events(tag=t.name, limit=1)
            if last and last[0]["event"] == "left":
                self.presence.state(t.name).left_at = last[0]["ts"]

    # ---- input ------------------------------------------------------------
    def handle_service_data(self, address: str | None, rssi: float, service_data: dict,
                            now: float | None = None) -> None:
        frame, _model = from_service_data(service_data)
        if frame is not None:
            self.handle_frame(address, rssi, frame, now)

    def handle_frame(self, address: str | None, rssi: float, frame: FhnFrame,
                     now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self.lock:
            self.adverts += 1
            m = self.matcher.match(frame, now)
            if m is None:
                self._unknown(address, rssi, frame, now)
                return
            if m.offset_changed:
                self.tag_store.save()
            name = m.tag.name
            avg = self.smooth.update(name, rssi)
            if self.store:
                self.store.add_sighting(now, name, frame.eid, address, rssi,
                                        m.unwanted_tracking_mode, m.battery)
            ev = self.presence.sighting(name, avg, now, m.battery)
            if ev:
                self._emit(ev)

    def _unknown(self, address, rssi, frame: FhnFrame, now: float) -> None:
        u = self.unknown.get(frame.eid)
        if u is None:
            u = self.unknown[frame.eid] = Unknown(frame.eid, address, now, now, rssi, frame.unwanted_tracking_mode)
        u.last_seen, u.rssi, u.address = now, rssi, address
        obs = self.observations.get(frame.eid)
        if obs is None:
            self.observations[frame.eid] = Observation(now, now)
        else:
            obs.last_seen = now
        if self.store and self.log_others:
            self.store.add_sighting(now, None, frame.eid, address, rssi, frame.unwanted_tracking_mode)

    # ---- time -------------------------------------------------------------
    def tick(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self.lock:
            for ev in self.presence.tick(now):
                self.smooth.reset(ev.tag)
                self._emit(ev)
            # forget unknown identifiers not heard for 30 minutes
            for eid in [e for e, u in self.unknown.items() if now - u.last_seen > 1800]:
                del self.unknown[eid]
            for eid in [e for e, o in self.observations.items() if now - o.last_seen > 3 * 3600]:
                del self.observations[eid]

    def _emit(self, ev: Event) -> None:
        msg = f"{iso(ev.time)}  {ev.tag:<20} {ev.kind.upper():<8}"
        if ev.rssi is not None:
            msg += f" rssi {ev.rssi:.0f} dBm"
        if ev.detail:
            msg += f"  ({ev.detail})"
        self.log(msg)
        event_id = None
        if self.store:
            event_id = self.store.add_event(ev.time, ev.tag, ev.kind, ev.rssi, ev.detail)
        if self.webhook:
            self.webhook.send({"id": event_id, "tag": ev.tag, "event": ev.kind, "time": iso(ev.time),
                               "ts": ev.time, "rssi": None if ev.rssi is None else round(ev.rssi),
                               "detail": ev.detail or ""})
        if self.on_event:
            env = dict(os.environ, FINDMY_TAG=ev.tag, FINDMY_EVENT=ev.kind,
                       FINDMY_TIME=iso(ev.time), FINDMY_RSSI="" if ev.rssi is None else f"{ev.rssi:.0f}",
                       FINDMY_DETAIL=ev.detail)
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
                })
            others = [
                {"eid": u.eid.hex()[:12], "address": u.address, "last_seen_ts": u.last_seen, "rssi": round(u.rssi), "utp": u.utp,
                 "seen_for_s": int(u.last_seen - u.first_seen)}
                for u in self.unknown.values() if now - u.last_seen < 300
            ]
        return {"time": iso(now), "adverts": self.adverts, "tags": tags, "other_trackers": others}
