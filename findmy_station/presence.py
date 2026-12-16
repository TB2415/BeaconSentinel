"""Arrived / left state machine for owned tags."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class TagState:
    name: str
    present: bool = False
    hits: list[float] = field(default_factory=list)  # recent qualifying sightings
    arrived_at: float | None = None
    last_seen: float | None = None
    last_rssi: float | None = None
    battery: str | None = None
    left_at: float | None = None  # when it last left, for "away for ..." on return
    hold_until: float | None = None  # restored after a restart: don't mark it left before this


@dataclass
class Event:
    time: float
    tag: str
    kind: str  # "arrived" | "left" | "moved" (between sites)
    rssi: float | None
    detail: str = ""
    site: str = ""


class PresenceTracker:
    """A tag *arrives* after `arrive_hits` sightings at or above `min_rssi`
    within `arrive_within` seconds, and *leaves* when no such sighting has
    come for `away_after` seconds.  Tags advertise at least every 2 s, but a
    PC's scanner misses many packets, so keep `away_after` at a few minutes."""

    def __init__(self, away_after: float = 180, min_rssi: float = -100,
                 arrive_hits: int = 2, arrive_within: float = 60):
        self.away_after = away_after
        self.min_rssi = min_rssi
        self.arrive_hits = arrive_hits
        self.arrive_within = arrive_within
        self.states: dict[str, TagState] = {}

    def state(self, name: str) -> TagState:
        return self.states.setdefault(name, TagState(name))

    def sighting(self, name: str, rssi: float, now: float, battery: str | None = None) -> Event | None:
        st = self.state(name)
        st.last_rssi = rssi
        if battery:
            st.battery = battery
        if rssi < self.min_rssi:
            return None
        st.last_seen = now if st.last_seen is None else max(st.last_seen, now)
        st.hold_until = None
        if st.present:
            return None
        st.hits = [t for t in st.hits if now - t <= self.arrive_within] + [now]
        if len(st.hits) >= self.arrive_hits:
            st.present = True
            st.arrived_at = st.hits[0]
            st.hits = []
            detail = ""
            if st.left_at is not None and st.arrived_at >= st.left_at:
                detail = f"away for {_fmt_duration(st.arrived_at - st.left_at)}"
            return Event(st.arrived_at, name, "arrived", rssi, detail)
        return None

    def tick(self, now: float, hold=None) -> list[Event]:
        """`hold(name)` returning True keeps a tag from leaving for now (its
        receiver is offline, so silence doesn't mean it has gone)."""
        events = []
        for st in self.states.values():
            if st.present and st.last_seen is not None and now - st.last_seen > self.away_after:
                if hold is not None and hold(st.name):
                    continue
                if st.hold_until is not None and now < st.hold_until:
                    continue  # just restarted: give it time to be heard again
                st.present = False
                st.hold_until = None
                st.left_at = st.last_seen
                stayed = st.last_seen - (st.arrived_at or st.last_seen)
                events.append(Event(st.last_seen, st.name, "left", st.last_rssi,
                                    f"present for {_fmt_duration(stayed)}"))
        return events


def _fmt_duration(seconds: float) -> str:
    s = int(seconds)
    d, s = divmod(s, 86400)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"
