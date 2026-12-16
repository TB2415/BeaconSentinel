"""Find a tag's clock by brute force.

The tag counts seconds on its own clock, which nothing outside the owner's
account tells us.  Given identifiers seen over the air and the tag's key, we
try every 1024-second window in likely ranges until one produces an identifier
we saw.  That fixes `clock_offset` (tag counter minus Unix time) and after that
matching is instant.
"""

from __future__ import annotations

import multiprocessing
import os
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass

from .curves import CURVE_BY_EID_LEN, CURVES
from .eid import ROTATION_SECONDS, search_counter

YEAR = 365 * 86400


@dataclass
class Observation:
    first_seen: float
    last_seen: float


def _search_chunk(args):
    eik, eids, start, end, curve_name = args
    return search_counter(eik, set(eids), start, end, CURVES[curve_name])


def candidate_ranges(now: float, max_years: float, since: float | None,
                     stage: str = "all", near: int | None = None) -> list[tuple[int, int]]:
    """Most likely ranges first.

    * the tag's counter started near when it was added to the account
      (if `since` is given, search +-14 days around now - since)
    * the counter counts Unix time (+-14 days)
    * anything from 0 up to `max_years` of running time

    `stage` "quick" gives only the first two (seconds per tag), "long" only the
    last (about a minute per tag on 4 cores), "all" gives all three.

    `stage` "near" is for a tag that had a clock but stopped matching: +-30
    days around the counter it should have now (`near`), and the first 60
    days of running time, in case its counter started again (a few seconds).
    """
    if stage == "near":
        pad = 30 * 86400
        out = []
        if near is not None:
            out.append((max(0, near - pad), near + pad))
        out.append((0, 60 * 86400))
        return out
    ranges = []
    pad = 14 * 86400
    if since is not None:
        approx = int(now - since)
        ranges.append((max(0, approx - pad), approx + pad))
    ranges.append((int(now) - pad, int(now) + pad))
    if stage == "quick":
        return ranges
    long = (0, int(max_years * YEAR))
    return [long] if stage == "long" else ranges + [long]


def calibrate_tag(
    eik: bytes,
    observations: dict[bytes, Observation],
    curve_name: str = "auto",
    max_years: float = 3.0,
    since: float | None = None,
    workers: int | None = None,
    now: float | None = None,
    log=print,
    stage: str = "all",
    near: int | None = None,
) -> int | None:
    """Return the clock offset for this key, or None if no observed identifier
    belongs to it."""
    now = time.time() if now is None else now
    by_len: dict[int, list[bytes]] = {}
    for eid in observations:
        by_len.setdefault(len(eid), []).append(eid)
    curves = [CURVES[curve_name]] if curve_name != "auto" else [CURVE_BY_EID_LEN[n] for n in by_len if n in CURVE_BY_EID_LEN]
    workers = workers or (os.cpu_count() or 2)
    chunk = 4096 * ROTATION_SECONDS  # ~4096 windows per job

    for curve in curves:
        eids = by_len.get(curve.size, [])
        if not eids:
            continue
        for lo, hi in candidate_ranges(now, max_years, since, stage, near):
            jobs = [(eik, eids, s, min(s + chunk, hi), curve.name) for s in range(lo, hi, chunk)]
            log(f"  searching {curve.name} counters {lo:,}..{hi:,} ({(hi - lo) // ROTATION_SECONDS:,} windows, {workers} workers)")
            # spawn, not fork: `run` calibrates from a thread beside the scanner
            ctx = multiprocessing.get_context("spawn")
            with ProcessPoolExecutor(max_workers=workers, mp_context=ctx) as pool:
                futures = [pool.submit(_search_chunk, j) for j in jobs]
                for fut in as_completed(futures):
                    res = fut.result()
                    if res:
                        for f in futures:
                            f.cancel()
                        ts, eid = res
                        obs = observations[eid]
                        # counter was inside [ts, ts+1024+204] while we saw it
                        low = ts - obs.first_seen
                        high = ts + ROTATION_SECONDS + 204 - obs.last_seen
                        return int(round((low + high) / 2))
    return None
