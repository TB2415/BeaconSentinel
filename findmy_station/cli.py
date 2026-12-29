"""Command line: python -m findmy_station <command> --help"""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

from .presence import PresenceTracker
from .storage import Store, iso
from .station import Station
from .service import Settings, StationService, calibrate_pending
from .tags import Tag, TagStore, normalise_eik

DEFAULT_DATA = Path(os.environ.get("FINDMY_DATA", Path.home() / ".findmy-station"))


def _paths(args):
    d = Path(args.data_dir).expanduser()
    return d / "tags.json", d / "station.db"


# ---------------------------------------------------------------- tag admin
def cmd_add_tag(args):
    tags_path, _ = _paths(args)
    ts = TagStore(tags_path)
    eik = args.eik or input("Paste the tag's 32-byte identity key (hex): ")
    try:
        key = normalise_eik(eik)
    except ValueError as e:
        sys.exit(f"That key wasn't accepted: {e}")
    try:
        ts.add(Tag(args.name, key, curve=args.curve))
    except ValueError as e:
        sys.exit(str(e).capitalize() + ".")
    ts.save()
    print(f"Added {args.name}. Keys are stored in {tags_path} (readable only by you).")
    print("Next: bring the tag near this PC and run `calibrate`, or just start `run`.")


def cmd_import_keys(args):
    """Read the file written by tools/export_keys.py (GoogleFindMyTools)."""
    import json
    tags_path, _ = _paths(args)
    src = Path(args.file).expanduser()
    try:
        data = json.loads(src.read_text())
    except (OSError, ValueError) as e:
        sys.exit(f"Couldn't read {src}: {e}")
    entries = data.get("tags") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not entries:
        sys.exit(f"{src} has no tags in it. Make it with tools/export_keys.py.")
    ts = TagStore(tags_path)
    added, changed, same = [], [], []
    for i, e in enumerate(entries, 1):
        name = str(e.get("name") or f"Tag {i}").strip()
        try:
            key = normalise_eik(str(e.get("eik", "")))
        except ValueError as err:
            print(f"Skipped {name}: {err}")
            continue
        paired = e.get("paired")
        paired = int(paired) if isinstance(paired, (int, float)) and paired > 0 else None
        old = ts.get(name)
        if old:
            if old.eik != key:
                old.eik, old.clock_offset = key, None
                changed.append(old.name)
            else:
                same.append(old.name)
            old.paired = paired or old.paired
        else:
            ts.add(Tag(name, key, paired=paired))
            added.append(name)
    ts.save()
    if added:
        print("Added: " + ", ".join(added))
    if changed:
        print("New key (the station will find its clock again): " + ", ".join(changed))
    if same:
        print("Key unchanged: " + ", ".join(same))
    print(f"Keys are stored in {tags_path} (readable only by you).")
    print(f"You can delete {src} now; it holds the same keys.")


def cmd_tags(args):
    ts = TagStore(_paths(args)[0])
    if not ts.tags:
        print("No tags yet. Add one with: add-tag NAME")
    for t in ts.tags:
        cal = "clock known" if t.clock_offset is not None else "needs calibration"
        print(f"{t.name:<20} key {t.eik[:8]}...  {t.curve:<9}  {cal}")


def cmd_remove_tag(args):
    ts = TagStore(_paths(args)[0])
    if ts.remove(args.name):
        ts.save()
        print(f"Removed {args.name}.")
    else:
        sys.exit(f"No tag called {args.name!r}.")


# --------------------------------------------------------------- calibrate
def _since(args):
    if getattr(args, "added", None):
        return datetime.fromisoformat(args.added).timestamp()
    return None


def _calibrate_pending(station: Station, args, log=print) -> int:
    return calibrate_pending(station, args.max_years, _since(args), log=log)


def cmd_calibrate(args):
    tags_path, _ = _paths(args)
    ts = TagStore(tags_path)
    if args.tag:
        t = ts.get(args.tag)
        if not t:
            sys.exit(f"No tag called {args.tag!r}.")
        t.clock_offset = None
    if not any(t.clock_offset is None for t in ts.tags):
        print("All tags already calibrated. Use --tag NAME to redo one.")
        return
    station = Station(ts, None, log=lambda m: None)
    print(f"Listening for {args.seconds} s; keep your tags near this PC...")
    asyncio.run(_listen(station, args.seconds, args.adapter))
    print(f"Heard {len(station.observations)} Find Hub identifiers.")
    if not station.observations:
        sys.exit("Nothing heard. Check Bluetooth is on and the tags are nearby and not in a pocket of foil.")
    _calibrate_pending(station, args)


async def _listen(station, seconds, adapter):
    from .scanner import run_scanner
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(seconds, stop.set)
    await run_scanner(station, stop, adapter=adapter)


# ---------------------------------------------------------------------- run
# Command-line options that are also settings.  An option given on the command
# line (or by its environment variable) wins over settings.json, and the web
# settings page shows it as fixed.
RUN_OPTIONS = ["away", "min_rssi", "arrive_hits", "rssi_at_1m", "max_years", "added", "adapter", "http",
               "keep_sightings_days", "keep_events_days", "sighting_every", "log_others", "on_event",
               "api_token", "cors", "webhook", "webhook_secret", "timezone", "site_name", "receiver_token",
               "local_scan"]


def run_settings(args, settings_path: Path) -> tuple[Settings, list[str]]:
    """settings.json, overridden by what was given on the command line."""
    settings = Settings.load(settings_path)
    locked = []
    for key in RUN_OPTIONS:
        val = getattr(args, key, None)
        if val is None or val == "":
            continue
        setattr(settings, key, val)
        locked.append(key)
    return settings, locked


def cmd_run(args):
    from .storage import set_timezone
    tags_path, db_path = _paths(args)
    settings_path = tags_path.parent / "settings.json"
    ts = TagStore(tags_path)
    if not ts.tags:
        sys.exit("No tags configured. Add them with: import-keys FILE (or add-tag NAME)")
    settings, locked = run_settings(args, settings_path)
    try:
        set_timezone(settings.timezone)
    except ValueError as e:
        sys.exit(f"Time zone: {e}.")
    if settings.http and ":" not in settings.http:
        settings.http = "127.0.0.1:" + settings.http
    if not settings_path.exists():
        Settings().save(settings_path)  # a file for the settings page and set-password to work with
    store = Store(db_path, sighting_every=settings.sighting_every)
    log = lambda m: print(m, flush=True)
    webhook = None
    if settings.webhook:
        from .webhook import Webhook
        try:
            webhook = Webhook(settings.webhook, settings.webhook_secret, log=log)
        except ValueError as e:
            sys.exit(f"Webhook: {e}.")
        print(f"Sending arrivals and departures to {settings.webhook}", flush=True)
    station = Station(
        ts, store,
        PresenceTracker(away_after=settings.away, min_rssi=settings.min_rssi, arrive_hits=settings.arrive_hits,
                        arrive_within=settings.arrive_within),
        rssi_at_1m=settings.rssi_at_1m, on_event=settings.on_event or None, log_others=settings.log_others,
        log=log, webhook=webhook,
    )
    service = StationService(station, settings, log=log)
    httpd = None
    if settings.http:
        from .web import serve
        host, _, port = settings.http.rpartition(":")
        try:
            httpd = serve(station, store, host or "127.0.0.1", int(port), settings=settings, service=service,
                          settings_path=settings_path, locked=locked)
        except OSError as e:
            sys.exit(f"Couldn't open the web page on port {port} ({e.strerror}). "
                     "Is another program using it? Pick another port with --http.")
        print(f"Web page on http://{host or '127.0.0.1'}:{port}/"
              + ("" if settings.web_password else " (no login set; run set-password to add one)"), flush=True)
    if settings.receiver_token:
        if httpd:
            print(f"Accepting receivers; this PC's site is {settings.site_name or 'Main'}.", flush=True)
        else:
            print("A receiver key is set, but receivers can only connect when the web page is on (--http).",
                  flush=True)
    if not settings.local_scan and not settings.receiver_token:
        print("This PC's Bluetooth is off and no receiver key is set, so nothing will be heard. "
              "Run receiver-key to make one.", flush=True)
    names = ", ".join(t.name for t in ts.tags)
    print(f"Watching for {names}. Log: {db_path}. Ctrl+C to stop.", flush=True)

    signal.signal(signal.SIGTERM, lambda *_: service.stop(timeout=0))
    service.start()
    try:
        while service.is_alive():
            service.thread.join(0.5)
    except KeyboardInterrupt:
        service.stop()
    finally:
        if httpd:
            httpd.shutdown()
        store.close()
    if service.error:
        sys.exit(1)


# -------------------------------------------------------------- set-password
def cmd_set_password(args):
    """Set or remove the web page login.  The running station picks it up."""
    import getpass
    from .auth import hash_password
    path = Path(args.data_dir).expanduser() / "settings.json"
    settings = Settings.load(path)
    if args.clear:
        settings.web_user, settings.web_password = "", ""
        settings.save(path)
        print("Login removed. The web pages are open to anyone who can reach them, and the settings page is off.")
        return
    user = args.username or input(f"Username [{settings.web_user or 'admin'}]: ").strip() or settings.web_user or "admin"
    pw = getpass.getpass("New password: ")
    if pw != getpass.getpass("Same password again: "):
        sys.exit("The passwords don't match. Nothing changed.")
    try:
        settings.web_password = hash_password(pw)
    except ValueError as e:
        sys.exit(f"That password wasn't accepted: {e}.")
    settings.web_user = user
    settings.save(path)
    print(f"Login set for {user}. Saved in {path}; the running station uses it from the next page load.")


# ---------------------------------------------------------------- receivers
def cmd_receiver_key(args):
    """Make (or show, or remove) the key receivers use to send to this station."""
    import secrets
    path = Path(args.data_dir).expanduser() / "settings.json"
    settings = Settings.load(path)
    if args.clear:
        settings.receiver_token = ""
        settings.save(path)
        print("Receiver key removed. This station no longer accepts receivers.")
        return
    if settings.receiver_token and not args.new:
        print("This station's receiver key (use it in receiver-setup on each receiver):")
        print(settings.receiver_token)
        return
    settings.receiver_token = secrets.token_urlsafe(24)
    settings.save(path)
    print("New receiver key (receivers using an older key stop until you give them this one):" if args.new
          else "Receiver key made. Use it in receiver-setup on each receiver:")
    print(settings.receiver_token)
    print(f"Saved in {path}. A running station uses it from the next request; "
          "receivers also need the station's web page on (--http).")


def _receiver_paths(args):
    d = Path(args.data_dir).expanduser()
    return d / "receiver.json", d / "receiver-queue.db"


def _receiver_settings(args):
    from .receiver import ReceiverSettings
    path, _ = _receiver_paths(args)
    s = ReceiverSettings.load(path)
    for key in ("main", "site", "adapter", "send_every"):
        val = getattr(args, key, None)
        if val not in (None, ""):
            setattr(s, key, val)
    tok = getattr(args, "token", None) or os.environ.get("FINDMY_RECEIVER_TOKEN")
    if tok:
        s.token = tok
    return s


def cmd_receiver_setup(args):
    """Ask for the main station's address, this site's name and the receiver
    key, test them, and save them for `receiver`."""
    import getpass
    from .receiver import Queue, Receiver
    path, queue_path = _receiver_paths(args)
    s = _receiver_settings(args)
    if not args.main:
        s.main = input(f"Main station's web address [{s.main or 'e.g. http://192.168.1.10:8090'}]: ").strip() or s.main
    if s.main and "://" not in s.main:
        s.main = "http://" + s.main
    if not args.site:
        s.site = input(f"This receiver's site name [{s.site or 'e.g. Garage'}]: ").strip() or s.site
    if not (args.token or os.environ.get("FINDMY_RECEIVER_TOKEN")):
        tok = getpass.getpass("Receiver key (from receiver-key on the main station; Enter keeps the saved one): ").strip()
        s.token = tok or s.token
    bad = s.problems()
    if bad:
        sys.exit("Not saved: " + "; ".join(bad) + ".")
    s.save(path)
    print(f"Saved in {path}.")
    q = Queue(queue_path)
    r = Receiver(s, q, log=lambda m: None)
    if r.send_once():
        print(f"The main station accepted this receiver as {s.site}. Start it with: python -m findmy_station receiver")
    else:
        print(f"Saved, but the test didn't work: {r.last_error}.")
        print("Check the address and key, that the main station runs with --http and a receiver key, "
              "and that its firewall lets this PC in. Then run receiver-setup again.")
    q.close()


def cmd_receiver(args):
    """Listen at this site and send what's heard to the main station."""
    from .receiver import Queue, Receiver, run_receiver
    path, queue_path = _receiver_paths(args)
    s = _receiver_settings(args)
    bad = s.problems()
    if bad:
        sys.exit("Can't start: " + "; ".join(bad) + ". Run receiver-setup first.")
    log = lambda m: print(m, flush=True)
    q = Queue(queue_path)
    r = Receiver(s, q, log=log)
    waiting = q.count()
    print(f"Receiver {s.site}: listening and sending to {s.main} every {s.send_every:g} s"
          + (f" ({waiting:,} readings waiting from before)" if waiting else "") + ". Ctrl+C to stop.", flush=True)

    async def main():
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        try:
            loop.add_signal_handler(signal.SIGTERM, stop.set)
        except (NotImplementedError, RuntimeError):
            pass  # Windows
        await run_receiver(r, stop)

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    finally:
        q.close()


def cmd_receiver_gui(args):
    try:
        from .gui import run_receiver_gui
    except ImportError as e:
        if "tkinter" in str(e).lower():
            sys.exit("The window needs Tkinter. On Debian, Ubuntu or Raspberry Pi OS: sudo apt install python3-tk")
        raise
    run_receiver_gui(Path(args.data_dir).expanduser())


# --------------------------------------------------------------------- scan
def cmd_scan(args):
    """Live view of every Find Hub tracker in range, yours by name."""
    ts = TagStore(_paths(args)[0])
    station = Station(ts, None, rssi_at_1m=args.rssi_at_1m, log=lambda m: None)

    def show():
        snap = station.snapshot()
        lines = [f"{snap['time']}   adverts heard: {snap['adverts']}", ""]
        for t in snap["tags"]:
            if t["seconds_since_seen"] is not None and t["seconds_since_seen"] < 60:
                lines.append(f"  YOURS  {t['name']:<18} {t['rssi']:>4} dBm  ~{t['distance_m']} m  {t['proximity']}"
                             + (f"  battery {t['battery']}" if t["battery"] else ""))
        for o in sorted(snap["other_trackers"], key=lambda o: -o["rssi"]):
            utp = "  SEPARATED FROM OWNER" if o["utp"] else ""
            lines.append(f"  other  id {o['eid']}  {o['rssi']:>4} dBm  heard for {o['seen_for_s']} s{utp}")
        if len(lines) == 2:
            lines.append("  (no Find Hub trackers heard yet)")
        sys.stdout.write("\x1b[2J\x1b[H" + "\n".join(lines) + "\n")
        sys.stdout.flush()

    async def main():
        from .scanner import run_scanner
        stop = asyncio.Event()
        if args.seconds:
            asyncio.get_running_loop().call_later(args.seconds, stop.set)
        await run_scanner(station, stop, tick_every=2, on_tick=show, adapter=args.adapter)

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass


# ------------------------------------------------------------------- events
def cmd_events(args):
    _, db_path = _paths(args)
    if not db_path.exists():
        sys.exit("No log yet. Start the station with: run")
    store = Store(db_path)
    since = time.time() - args.days * 86400
    if args.csv:
        n = store.export_events_csv(Path(args.csv), since, tag=args.tag)
        print(f"Wrote {n} events to {args.csv}")
        return
    rows = store.events(since, args.tag)
    for r in reversed(rows):
        print(f"{r['time']}  {r['tag']:<20} {r['event']:<8} {r['detail'] or ''}")
    if not rows:
        print("No arrivals or departures in that period.")


def cmd_gui(args):
    try:
        from .gui import run_gui
    except ImportError as e:
        if "tkinter" in str(e).lower():
            sys.exit("The window needs Tkinter. On Debian, Ubuntu or Raspberry Pi OS: sudo apt install python3-tk")
        raise
    run_gui(Path(args.data_dir).expanduser(), demo=args.demo)


def cmd_demo(args):
    from .demo import run_demo
    run_demo()


# ------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="findmy_station",
                                description="Log when your Google Find Hub (Find My Device) tags arrive and leave.")
    p.add_argument("--data-dir", default=str(DEFAULT_DATA), help="where tags.json and station.db live (default %(default)s)")
    tz_help = ("show times in this time zone, e.g. America/New_York for EST/EDT "
               "(default: FINDMY_TIMEZONE, else this computer's zone)")
    p.add_argument("--timezone", default=os.environ.get("FINDMY_TIMEZONE", ""), help=tz_help)
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("add-tag", help="add one of your tags by name and identity key")
    a.add_argument("name")
    a.add_argument("eik", nargs="?", help="64 hex chars; omit to be prompted (keeps it out of shell history)")
    a.add_argument("--curve", default="auto", choices=["auto", "secp160r1", "secp256r1"])
    a.set_defaults(func=cmd_add_tag)

    im = sub.add_parser("import-keys", help="add tags from the file tools/export_keys.py writes")
    im.add_argument("file", help="e.g. findmy-keys.json")
    im.set_defaults(func=cmd_import_keys)

    sub.add_parser("tags", help="list configured tags").set_defaults(func=cmd_tags)

    r = sub.add_parser("remove-tag", help="remove a tag")
    r.add_argument("name")
    r.set_defaults(func=cmd_remove_tag)

    def scan_opts(x):
        x.add_argument("--adapter", help="Linux only: Bluetooth adapter, e.g. hci1")
        x.add_argument("--rssi-at-1m", type=float, default=-60.0, help="RSSI your tag gives at 1 m (default %(default)s)")

    def cal_opts(x):
        x.add_argument("--max-years", type=float, default=3.0, help="how far back to search the tag's clock (default %(default)s)")
        x.add_argument("--added", help="date the tag was added to your account, YYYY-MM-DD; speeds up calibration")

    c = sub.add_parser("calibrate", help="listen briefly, then work out each new tag's clock")
    c.add_argument("--seconds", type=int, default=45)
    c.add_argument("--tag", help="recalibrate just this tag")
    scan_opts(c); cal_opts(c)
    c.set_defaults(func=cmd_calibrate)

    run = sub.add_parser("run", help="run the station and log arrivals/departures",
                         description="Settings come from settings.json in the data folder (change them on the "
                                     "web settings page or in the window). Options given here win over the file.")
    run.add_argument("--timezone", default=argparse.SUPPRESS, help=tz_help)
    run.add_argument("--away", type=float, help="seconds unheard before a tag counts as left (default 180)")
    run.add_argument("--min-rssi", type=float, help="ignore sightings weaker than this, to shrink the zone (default -100)")
    run.add_argument("--arrive-hits", type=int, help="sightings within a minute needed to count as arrived (default 2)")
    run.add_argument("--http", metavar="[HOST:]PORT", help="serve the web pages, e.g. 8090 or 0.0.0.0:8090 for your LAN")
    run.add_argument("--on-event", metavar="CMD", help="run CMD on each arrival/departure, with FINDMY_TAG, FINDMY_EVENT, FINDMY_TIME, FINDMY_RSSI set")
    run.add_argument("--sighting-every", type=float, help="log at most one sighting per tag per N s (default 30)")
    run.add_argument("--log-others", action="store_true", default=None, help="also log anonymous sightings of trackers that are not yours")
    run.add_argument("--keep-sightings-days", type=float,
                     help="delete signal readings older than this many days; 0 keeps them forever (default 30)")
    run.add_argument("--keep-events-days", type=float,
                     help="delete arrivals/departures older than this many days; 0 keeps them forever (default 0)")
    run.add_argument("--api-token", default=os.environ.get("FINDMY_API_TOKEN"),
                     help="require this token for /api/ (or set FINDMY_API_TOKEN, which keeps it out of `ps`)")
    run.add_argument("--cors", metavar="ORIGIN", help="let a browser app at ORIGIN call /api/, e.g. http://erp.lan:8069")
    run.add_argument("--webhook", metavar="URL", help="POST each arrival/departure as JSON to URL")
    run.add_argument("--webhook-secret", default=os.environ.get("FINDMY_WEBHOOK_SECRET"),
                     help="sign webhook bodies with HMAC-SHA256 (or set FINDMY_WEBHOOK_SECRET)")
    run.add_argument("--adapter", help="Linux only: Bluetooth adapter, e.g. hci1")
    run.add_argument("--rssi-at-1m", type=float, help="RSSI your tag gives at 1 m (default -60)")
    run.add_argument("--max-years", type=float, help="how far back to search the tag's clock (default 3)")
    run.add_argument("--added", help="date the tags were added to your account, YYYY-MM-DD; speeds up calibration")
    run.add_argument("--site-name", help="this PC's site name, shown when receivers send to it (default Main)")
    run.add_argument("--receiver-token", default=os.environ.get("FINDMY_RECEIVER_TOKEN"),
                     help="accept receivers that send this key (or set FINDMY_RECEIVER_TOKEN); "
                          "usually made with receiver-key instead")
    run.add_argument("--no-local-scan", dest="local_scan", action="store_const", const=False, default=None,
                     help="don't use this PC's Bluetooth; only receivers feed it")
    run.set_defaults(func=cmd_run)

    rk = sub.add_parser("receiver-key", help="make or show the key receivers use to send to this station")
    rk.add_argument("--new", action="store_true", help="replace the key (receivers then need the new one)")
    rk.add_argument("--clear", action="store_true", help="remove the key and stop accepting receivers")
    rk.set_defaults(func=cmd_receiver_key)

    def recv_opts(x):
        x.add_argument("--main", help="the main station's web address, e.g. http://192.168.1.10:8090")
        x.add_argument("--site", help="this receiver's site name, e.g. Garage")
        x.add_argument("--token", help="the receiver key (better: FINDMY_RECEIVER_TOKEN, or let setup ask)")
        x.add_argument("--adapter", help="Linux only: Bluetooth adapter, e.g. hci1")
        x.add_argument("--send-every", type=float, help="seconds between sends (default 5)")

    rs = sub.add_parser("receiver-setup", help="on another PC: set up a receiver that sends to the main station")
    recv_opts(rs)
    rs.set_defaults(func=cmd_receiver_setup)

    rr = sub.add_parser("receiver", help="on another PC: listen and send to the main station (no keys needed)")
    recv_opts(rr)
    rr.set_defaults(func=cmd_receiver)

    sub.add_parser("receiver-gui", help="on another PC: the receiver in a window").set_defaults(func=cmd_receiver_gui)

    sp = sub.add_parser("set-password", help="set the login for the web pages (turns on the settings page)")
    sp.add_argument("--username", help="default: the current one, or admin")
    sp.add_argument("--clear", action="store_true", help="remove the login")
    sp.set_defaults(func=cmd_set_password)

    s = sub.add_parser("scan", help="live view of every Find Hub tracker in range")
    s.add_argument("--seconds", type=int, default=0, help="stop after N s (default: until Ctrl+C)")
    scan_opts(s)
    s.set_defaults(func=cmd_scan)

    e = sub.add_parser("events", help="show or export the arrival/departure log")
    e.add_argument("--timezone", default=argparse.SUPPRESS, help=tz_help)
    e.add_argument("--days", type=float, default=7)
    e.add_argument("--tag")
    e.add_argument("--csv", help="write to this CSV file instead of printing")
    e.set_defaults(func=cmd_events)

    g = sub.add_parser("gui", help="open the desktop window")
    g.add_argument("--demo", action="store_true", help="show the window with simulated tags, no Bluetooth needed")
    g.set_defaults(func=cmd_gui)

    sub.add_parser("demo", help="simulated run, no Bluetooth needed").set_defaults(func=cmd_demo)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    from .storage import set_timezone
    try:
        set_timezone(args.timezone)
    except ValueError as e:
        sys.exit(f"--timezone: {e}.")
    args.func(args)
