"""Web pages and a read-only JSON API for apps and ERPs.

Pages (behind a login once one is set with `set-password` or in the window):
  GET  /                  dashboard: tags, and the log filtered by ?tag= ?event= ?limit=
  GET  /tag/<name>        one tag: status, stats, its log and recent signal readings
  GET  /others            trackers that aren't yours: in range now, and the log of
                          them by ?day= ?show=separated ?site= ?page=
  GET  /settings          change the station's settings
  GET  /login, POST /login, POST /logout

API (read-only).  If an API token is set, send "Authorization: Bearer <token>"
or "X-API-Key: <token>".  With no token, the API follows the pages: open when
no login is set, otherwise it needs a signed-in browser session.
  GET /api/health            {"ok": true}; always open
  GET /api/info              version, uptime, log size, retention settings
  GET /api/status            everything the dashboard shows
  GET /api/tags              your tags with their current status
  GET /api/tags/<name>       one tag: status, stats, recent events
  GET /api/events            arrivals/departures; filters below
  GET /api/events.csv        the same as CSV
  GET /api/sightings         signal readings; ?tag= ?since= ?until= ?limit=
  GET /api/sites             this station and its receivers, online or not

Receivers (other PCs at other sites, see receiver.py) send what they hear to
  POST /api/receiver         with "Authorization: Bearer <receiver key>"
It is off until a receiver key is set, and that key only lets a receiver send
readings: it can't read anything.

/api/events filters: tag, event (arrived|left|moved), site, since, until (Unix seconds or
ISO date/time), limit (default 200, max 5000), after_id (returns events with
a higher id, oldest first: poll with the last id you stored to sync).

The keys, the API token, the webhook secret and the password never appear in
any page or API answer.
"""

from __future__ import annotations

import hmac
import html
import io
import json
import threading
import time
from datetime import date, datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

from . import __version__, look
from .auth import COOKIE, SESSION_MAX, Sessions, Throttle, hash_password, verify_password
from .presence import _fmt_duration
from .proximity import proximity_label
from .storage import day_bounds, day_of, display_time as dt, iso, short_time

REFRESH_S = 15
OTHERS_PER_PAGE = 100


def _page(title: str, body: str, refresh: bool = True, nav: str = "") -> str:
    meta = f'<meta http-equiv="refresh" content="{REFRESH_S}">' if refresh else ""
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">{meta}'
            f"<title>{html.escape(title)}</title><link rel=\"icon\" href=\"{look.FAVICON}\">"
            f"<style>{look.STYLE}</style></head><body>"
            f"<header class='bar'><div><a class='brand' href='/'>{look.icon('beacon', 24)}BeaconSentinel</a>{nav}</div></header>"
            f"<main>{body}</main></body></html>")


def _tag_url(name: str) -> str:
    return f"/tag/{quote(name, safe='')}"


def _tag_link(name: str) -> str:
    return f'<a href="{_tag_url(name)}">{html.escape(name)}</a>'


def _state(t: dict) -> str:
    """here, away, or wait: no clock yet, so the station can't recognise it."""
    if not t["calibrated"]:
        return "wait"
    return "here" if t["present"] else "away"


def _status_pill(t: dict) -> str:
    kind = _state(t)
    return look.pill(kind, kind, {"here": "Here", "away": "Away", "wait": "Waiting for first sighting"}[kind])


def _card(t: dict, now: float, sites: bool = False) -> str:
    """One tag on the dashboard.  The whole card is a link to its page."""
    e = html.escape
    kind = _state(t)
    facts = []
    seen = t.get("last_seen_ts")
    if kind == "here":
        since = t.get("since_ts")
        if since:
            facts.append(look.icon("clock") + f"Here for <b>{look.span(now - since)}</b>, "
                                              f"since {e(short_time(since, now))}")
        if t["rssi"] is not None:
            facts.append(look.bars(look.BARS.get(t["proximity"], 1))
                         + f"{e(t['proximity'].capitalize())} ({t['rssi']} dBm)")
    elif seen:
        ago = f"Away for <b>{look.span(now - seen)}</b>, last" if kind == "away" else "Last"
        facts.append(look.icon("clock") + f"{ago} seen {e(short_time(seen, now))}")
    elif kind == "away":
        facts.append(look.icon("clock") + "Never seen yet")
    if sites and kind != "wait":
        if t.get("site"):
            facts.append(look.icon("site") + f"At {e(t['site'])}")
        elif t.get("last_site") and seen:
            facts.append(look.icon("site") + f"Last at {e(t['last_site'])}")
    return (f"<li><a class='card {kind}' href=\"{_tag_url(t['name'])}\">"
            f"<span class='top'><span class='glyph'>{look.tag_icon(t['name'])}</span>"
            f"<span><span class='name'>{e(t['name'])}</span>{_status_pill(t)}{look.battery_pill(t['battery'])}</span></span>"
            + (f"<span class='facts'>{''.join(f'<span>{f}</span>' for f in facts)}</span>" if facts else "")
            + "</a></li>")


def _summary(tags: list[dict]) -> str:
    here = sum(1 for t in tags if _state(t) == "here")
    low = sum(1 for t in tags if look.battery_pill(t["battery"]))
    return (f"{here} of {len(tags)} here"
            + (f", {low} with a low battery" if low else "") + ". Select a tag for its details.")


def _event_table(ev: list[dict], show_tag: bool = True, show_site: bool = False) -> str:
    e = html.escape
    out = []
    for x in ev:
        tag = f"<td class='a'>{_tag_link(x['tag'])}</td>" if show_tag else ""
        site = f"<td class='c'>{e(x.get('site') or '')}</td>" if show_site else ""
        out.append(f"<tr><td class='{'c' if show_tag else 'a'} t'>{e(dt(x['ts']))}</td>{tag}"
                   f"<td class='b'>{look.event_pill(x['event'])}</td>{site}<td class='c'>{e(x['detail'] or '')}</td></tr>")
    if not out:
        return "<div class='panel'><p class='muted'>Nothing logged yet.</p></div>"
    return ("<div class='panel'><table class='stack'><tr class='h'><th>Time</th>" + ("<th>Tag</th>" if show_tag else "")
            + "<th>Event</th>" + ("<th>Site</th>" if show_site else "") + "<th>Detail</th></tr>"
            + "".join(out) + "</table></div>")


def _sites_table(sites: list[dict]) -> str:
    e = html.escape
    rows = []
    for x in sites:
        if x["kind"] == "this station":
            state, last = look.pill("here", "here", "This station"), ""
        elif x["online"]:
            state, last = look.pill("here", "here", "Online"), dt(x["last_contact_ts"])
        else:
            state, last = look.pill("bad", "offline", "Offline"), dt(x["last_contact_ts"])
        waiting = f"{x['queued']:,}" if x.get("queued") else ""
        got = "" if x.get("readings") is None else f"{x['readings']:,}"
        rows.append(f"<tr><td class='a'>{e(x['site'])}</td><td class='b'>{state}</td>"
                    f"<td class='c t' data-l='Last heard from'>{e(last)}</td>"
                    f"<td class='c' data-l='Tags here'>{x['tags_here']}</td>"
                    f"<td class='c' data-l='Readings received'>{got}</td>"
                    f"<td class='c' data-l='Waiting to send'>{waiting}</td></tr>")
    if not rows:
        return "<h2>Sites</h2><div class='panel'><p class='muted'>No receivers have connected yet.</p></div>"
    return ("<h2>Sites</h2><div class='panel'><table class='stack'><tr class='h'><th>Site</th><th>Status</th>"
            "<th>Last heard from</th><th>Tags here</th><th>Readings received</th><th>Waiting to send</th></tr>"
            + "".join(rows) + "</table></div>")


def _identifier(eid: str) -> str:
    """Enough of an identifier to tell rows apart, the same as in /api/status."""
    return f"<span class='id'>{html.escape(eid[:12])}</span>"


def parse_time(value: str | None) -> float | None:
    """Unix seconds, or an ISO date/time (local time if no zone is given)."""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        raise ValueError(f"can't read the time {value!r}; use Unix seconds or e.g. 2026-12-10T08:00") from None


def tag_info(station, name: str, store=None) -> dict | None:
    """A tag's settings and current status, without its key.  After a restart
    the station hasn't heard a tag yet, so "last seen" falls back to the log."""
    tag = station.tag_store.get(name)
    if tag is None:
        return None
    snap = dict(next((t for t in station.snapshot()["tags"] if t["name"] == tag.name), {}))
    if store is not None and not snap.get("last_seen"):
        seen = store.sightings(tag=tag.name, limit=1) or store.events(tag=tag.name, limit=1)
        if seen:
            snap["last_seen"], snap["last_seen_ts"] = seen[0]["time"], seen[0]["ts"]
    return {
        **snap,
        "clock_known": tag.clock_offset is not None,
        "curve": tag.curve,
        "paired": iso(tag.paired) if tag.paired else None,
        "notes": tag.notes,
    }


def _safe_next(target: str | None) -> str:
    """Only send people back to a page on this site after signing in."""
    if (not target or not target.startswith("/") or target.startswith("//") or target.startswith("/\\")
            or any(c in target for c in "\r\n")):
        return "/"
    return target


def serve(station, store, host: str = "127.0.0.1", port: int = 8080, api_token: str = "",
          cors: str = "", settings=None, webhook=None, service=None, settings_path=None,
          locked=()) -> ThreadingHTTPServer:
    """Serve the pages and the API on a background thread.

    `settings` is the live Settings object (the API token, CORS origin and
    login are read from it on every request).  `settings_path` is where the
    settings page saves; the login is re-read from it when it changes, so
    `set-password` works while the station runs.  `locked` names settings
    given on the command line, which the page shows but can't change.
    """
    from .service import FIELDS, Settings, apply_settings, parse_field
    started = time.time()
    if settings is None:
        settings = Settings()
    if api_token and not settings.api_token:
        settings.api_token = api_token
    if cors and not settings.cors:
        settings.cors = cors
    locked = set(locked)
    sessions = Sessions()
    throttle = Throttle()
    receiver_throttle = Throttle()
    lock = threading.Lock()
    state = {"mtime": None, "login": (settings.web_user, settings.web_password), "restart": []}

    def refresh_login():
        """Pick up a login changed with `set-password` while we run."""
        with lock:
            if settings_path:
                try:
                    m = Path(settings_path).stat().st_mtime
                except OSError:
                    m = None
                if m is not None and m != state["mtime"]:
                    state["mtime"] = m
                    disk = Settings.load(Path(settings_path))
                    settings.web_user, settings.web_password = disk.web_user, disk.web_password
                    if "receiver_token" not in locked:  # `receiver-key` while we run
                        settings.receiver_token = disk.receiver_token
                        station.accept_receivers = bool(disk.receiver_token)
            login = (settings.web_user, settings.web_password)
            if login != state["login"]:
                state["login"] = login
                sessions.drop_all()  # a new password signs everyone out

    def save_settings():
        """Save to settings.json, leaving out values that came from the
        command line (such as a token from an environment variable)."""
        if settings_path:
            disk = Settings.load(Path(settings_path)) if locked else Settings()
            for k in vars(settings):
                if k not in locked:
                    setattr(disk, k, getattr(settings, k))
            disk.save(Path(settings_path))
            try:
                state["mtime"] = Path(settings_path).stat().st_mtime
            except OSError:
                pass

    class Handler(BaseHTTPRequestHandler):
        server_version = f"findmy-station/{__version__}"

        def log_message(self, *a):
            pass

        # ---------------------------------------------------------- output
        def _send(self, body: bytes, ctype: str, status: int = 200, extra: dict | None = None,
                  cookies: list[str] | None = None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if ctype.startswith("text/html"):
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "same-origin")
            if settings.cors and self.path.startswith("/api/"):
                self.send_header("Access-Control-Allow-Origin", settings.cors)
                self.send_header("Vary", "Origin")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            for c in cookies or []:
                self.send_header("Set-Cookie", c)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, data, status: int = 200):
            self._send(json.dumps(data, indent=1).encode(), "application/json", status)

        def _html(self, title: str, body: str, status: int = 200, refresh: bool = True,
                  sess=None, cookies=None):
            self._send(_page(title, body, refresh, self._nav(sess)).encode(), "text/html; charset=utf-8",
                       status, cookies=cookies)

        def _redirect(self, location: str, cookies: list[str] | None = None):
            self._send(b"", "text/plain", 303, {"Location": location}, cookies)

        def _error(self, status: int, message: str):
            if self.path.startswith("/api/"):
                return self._json({"error": message}, status)
            title = {400: "Can't do that", 403: "Not allowed", 404: "Not found"}.get(status, "Error")
            self._html(title, f"<p>{html.escape(message)}</p><p><a href='/'>Back to the dashboard</a></p>",
                       status, refresh=False, sess=self._session())

        def _nav(self, sess) -> str:
            if settings.web_password and not sess:
                return ""
            here = urlparse(self.path).path.rstrip("/") or "/"
            out = "<nav>" + "".join(
                f"<a href='{path}'{' aria-current=page' if path == here else ''}>{label}</a>"
                for path, label in (("/", "Dashboard"), ("/others", "Other trackers"), ("/settings", "Settings")))
            if sess:
                out += (f"<form method='post' action='/logout'><input type='hidden' name='csrf' "
                        f"value='{html.escape(sess.csrf)}'><button>Sign out {html.escape(sess.user)}</button></form>")
            return out + "</nav>"

        # ------------------------------------------------------- sessions
        def _cookie(self) -> str | None:
            c = SimpleCookie()
            try:
                c.load(self.headers.get("Cookie", ""))
            except Exception:
                return None
            m = c.get(COOKIE)
            return m.value if m else None

        def _session(self):
            return sessions.get(self._cookie())

        def _secure(self) -> bool:
            return self.headers.get("X-Forwarded-Proto", "").lower() == "https"

        def _set_cookie(self, token: str, max_age: int) -> str:
            return (f"{COOKIE}={token}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax"
                    + ("; Secure" if self._secure() else ""))

        def _who(self) -> str:
            return self.client_address[0]

        def _token_ok(self) -> bool:
            token = settings.api_token
            got = self.headers.get("Authorization", "")
            if got.lower().startswith("bearer "):
                got = got[7:].strip()
            else:
                got = self.headers.get("X-API-Key", "")
            return bool(got) and hmac.compare_digest(got.encode(), token.encode())

        def _api_allowed(self) -> bool:
            if settings.api_token and self._token_ok():
                return True
            if self._session():
                return True
            return not settings.api_token and not settings.web_password

        # --------------------------------------------------------- routing
        def do_OPTIONS(self):
            if not (settings.cors and self.path.startswith("/api/")):
                return self._error(404, "not found")
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", settings.cors)
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, X-API-Key")
            self.send_header("Access-Control-Max-Age", "600")
            self.end_headers()

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            path = url.path.rstrip("/") or "/"
            refresh_login()
            try:
                if path.startswith("/api/"):
                    if path == "/api/health":
                        return self._json({"ok": True})
                    if not self._api_allowed():
                        msg = "missing or wrong API token" if settings.api_token else "sign in first"
                        return self._send(json.dumps({"error": msg}).encode(), "application/json", 401,
                                          {"WWW-Authenticate": "Bearer"})
                    return self._api(path, q)
                if path == "/login":
                    return self._login_page(q.get("next"))
                sess = self._session()
                if settings.web_password and not sess:
                    target = url.path + (f"?{url.query}" if url.query else "")
                    return self._redirect("/login?" + urlencode({"next": target}))
                if path == "/":
                    return self._dashboard(q, sess)
                if path == "/others":
                    return self._others_page(q, sess)
                if path == "/settings":
                    return self._settings_page(sess, q)
                if path.startswith("/tag/"):
                    return self._tag_page(unquote(path[5:]), sess)
                return self._error(404, "not found")
            except ValueError as e:
                return self._error(400, str(e))

        def do_POST(self):
            url = urlparse(self.path)
            path = url.path.rstrip("/") or "/"
            refresh_login()
            if path == "/api/receiver":
                return self._receiver_post()
            origin = self.headers.get("Origin")
            if origin and origin != "null" and urlparse(origin).netloc != self.headers.get("Host", ""):
                return self._error(403, "That form came from another site.")
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if n > 65536:
                return self._error(400, "That form is too large.")
            raw = self.rfile.read(n).decode("utf-8", "replace") if n > 0 else ""
            form = {k: v[-1] for k, v in parse_qs(raw, keep_blank_values=True).items()}
            if path == "/login":
                return self._do_login(form, q_next=form.get("next"))
            sess = self._session()
            if not sess or not hmac.compare_digest(form.get("csrf", "").encode(), sess.csrf.encode()):
                if path == "/logout":
                    return self._redirect("/login" if settings.web_password else "/")
                return self._error(403, "Your session ended. Sign in again and retry.")
            if path == "/logout":
                sessions.drop(self._cookie())
                return self._redirect("/login", [self._set_cookie("", 0)])
            if path == "/settings":
                action = form.get("action")
                if action == "save":
                    return self._save_settings(form, sess)
                if action == "login":
                    return self._change_login(form, sess)
                if action == "tag":
                    return self._tag_action(form, sess)
            return self._error(404, "not found")

        # -------------------------------------------------------- receivers
        def _receiver_post(self):
            def answer(status, msg, extra=None):
                return self._send(json.dumps({"error": msg}).encode(), "application/json", status, extra)
            key = settings.receiver_token
            if not key:
                return answer(403, "this station isn't accepting receivers; set a receiver key on it first")
            who = self._who()
            if receiver_throttle.blocked(who):
                return answer(429, "too many tries with a wrong key; wait 10 minutes")
            got = self.headers.get("Authorization", "")
            got = got[7:].strip() if got.lower().startswith("bearer ") else ""
            if not got or not hmac.compare_digest(got.encode(), key.encode()):
                receiver_throttle.fail(who)
                return answer(401, "wrong receiver key", {"WWW-Authenticate": "Bearer"})
            receiver_throttle.ok(who)
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if not 0 < n <= 4_000_000:
                return answer(413 if n > 0 else 400, "send a JSON body of at most 4 MB")
            try:
                body = json.loads(self.rfile.read(n))
                if not isinstance(body, dict):
                    raise ValueError("send a JSON object")
                result = station.receive(body.get("site"), body.get("readings", []), sent=body.get("sent"),
                                         address=who, version=body.get("version", ""),
                                         queued=body.get("queued", 0))
            except ValueError as err:
                return answer(400, str(err))
            return self._json(result)

        # ----------------------------------------------------------- login
        def _login_page(self, nxt, error: str = "", status: int = 200):
            e = html.escape
            if not settings.web_password:
                return self._redirect("/")
            left = throttle.blocked(self._who())
            if left and not error:
                error = f"Too many wrong tries. Try again in {max(1, round(left / 60))} min."
            body = ("<h2>Sign in</h2>"
                    + (f"<p class='err'>{e(error)}</p>" if error else "")
                    + "<form method='post' action='/login'>"
                    f"<input type='hidden' name='next' value='{e(_safe_next(nxt))}'>"
                    "<label for='u'>Username</label><input type='text' id='u' name='username' autocomplete='username' autofocus>"
                    "<label for='p'>Password</label><input type='password' id='p' name='password' autocomplete='current-password'>"
                    "<p><button>Sign in</button></p></form>")
            self._html("Sign in", body, status, refresh=False)

        def _do_login(self, form, q_next):
            if not settings.web_password:
                return self._redirect("/")
            who = self._who()
            if throttle.blocked(who):
                return self._login_page(q_next, status=429)
            user = form.get("username", "").strip()
            pw_ok = verify_password(form.get("password", ""), settings.web_password)
            user_ok = hmac.compare_digest(user.lower().encode(), settings.web_user.lower().encode()) \
                if settings.web_user else True
            if not (pw_ok and user_ok):
                throttle.fail(who)
                return self._login_page(q_next, "Wrong username or password.", 401)
            throttle.ok(who)
            token, _ = sessions.create(settings.web_user or user)
            return self._redirect(_safe_next(q_next), [self._set_cookie(token, SESSION_MAX)])

        # --------------------------------------------------------- settings
        def _settings_page(self, sess, q, errors=None, typed=None, login_error="", status=200):
            e = html.escape
            if not settings.web_password:
                body = ("<h2>Settings</h2>"
                        "<p>The settings page needs a login, so that nobody else on your network can change them.</p>"
                        "<p>To set one, run this on the station as the user it runs as, then reload this page:</p>"
                        "<pre>python -m findmy_station set-password</pre>"
                        "<p>Or use Settings in the desktop window.</p>")
                return self._html("Settings", body, refresh=False, sess=sess)
            errors, typed = errors or {}, typed or {}
            csrf = f"<input type='hidden' name='csrf' value='{e(sess.csrf)}'>"
            msg = ""
            saved = q.get("saved")
            if saved == "1":
                msg = "<p class='ok'>Saved.</p>"
            elif saved == "login":
                msg = "<p class='ok'>Login changed. Other browsers have been signed out.</p>"
            elif saved == "tag":
                msg = "<p class='ok'>Done.</p>"
            if errors:
                msg = "<p class='err'>Nothing was saved. Fix the fields marked below.</p>"
            if state["restart"]:
                msg += ("<p class='note'>These take effect after the station restarts: "
                        + e(", ".join(state["restart"])) + ".</p>")
            if not settings_path:
                msg += "<p class='note'>Changes here last until the station stops.</p>"
            groups: dict[str, list[str]] = {}
            for f in FIELDS:
                cur = getattr(settings, f.key)
                fid = f"f_{f.key}"
                err = f"<div class='err'>{e(errors[f.key])}</div>" if f.key in errors else ""
                if not f.web:
                    shown = e(str(cur)) if cur else "<span class='muted'>not set</span>"
                    groups.setdefault(f.group, []).append(
                        f"<label>{e(f.label)}</label><div>{shown} <span class='muted'>(runs a command on the "
                        "station, so it can only be changed there)</span></div>")
                    continue
                if f.key in locked:
                    shown = "set" if f.secret and cur else ("not set" if f.secret else e(str(cur)))
                    groups.setdefault(f.group, []).append(
                        f"<label>{e(f.label)}</label><div>{shown or '<span class=muted>blank</span>'} "
                        "<span class='muted'>(set on the station's command line, so it can only be changed there)</span></div>")
                    continue
                if f.type is bool:
                    val = typed.get(f.key, cur)
                    ctl = (f"<label><input type='checkbox' name='{f.key}'{' checked' if val else ''}> "
                           f"{e(f.label)}</label>")
                    if f.key == "log_others":
                        ctl += "<div class='muted'>They're listed on the <a href='/others'>Other trackers</a> page.</div>"
                elif f.secret:
                    hint = "set; leave blank to keep it" if cur else "not set"
                    ctl = (f"<label for='{fid}'>{e(f.label)}</label>"
                           f"<input type='password' id='{fid}' name='{f.key}' placeholder='{hint}' autocomplete='new-password'>"
                           + (f" <label style='display:inline'><input type='checkbox' name='{f.key}_clear'> remove</label>"
                              if cur else ""))
                else:
                    val = typed.get(f.key, "" if cur is None else (f"{cur:g}" if isinstance(cur, float) else str(cur)))
                    ctl = (f"<label for='{fid}'>{e(f.label)}</label>"
                           f"<input type='text' id='{fid}' name='{f.key}' value='{e(str(val))}'>")
                if f.restart:
                    ctl += " <span class='muted'>(after a restart)</span>"
                groups.setdefault(f.group, []).append(ctl + err)
            form = ("<form method='post' action='/settings'>" + csrf + "<input type='hidden' name='action' value='save'>"
                    + "".join(f"<fieldset><legend>{e(g)}</legend>{''.join(items)}</fieldset>"
                              for g, items in groups.items())
                    + "<p><button>Save settings</button></p></form>")
            login = ("<h2>Web login</h2>"
                     + (f"<p class='err'>{e(login_error)}</p>" if login_error else "")
                     + "<form method='post' action='/settings'>" + csrf + "<input type='hidden' name='action' value='login'>"
                     "<fieldset><legend>Change the login</legend>"
                     f"<label for='lu'>Username</label><input type='text' id='lu' name='web_user' value='{e(settings.web_user)}' autocomplete='username'>"
                     "<label for='lc'>Current password</label><input type='password' id='lc' name='current' autocomplete='current-password'>"
                     "<label for='ln'>New password (blank keeps it; at least 8 characters)</label>"
                     "<input type='password' id='ln' name='new' autocomplete='new-password'>"
                     "<label for='lr'>New password again</label><input type='password' id='lr' name='confirm' autocomplete='new-password'>"
                     "<label><input type='checkbox' name='remove'> Turn the login off (anyone on your network can then see the pages)</label>"
                     "</fieldset><p><button>Change login</button></p></form>")
            rows = []
            for t in station.tag_store.tags:
                n = e(t.name)
                clock = "known" if t.clock_offset is not None else "not found yet"
                rows.append(
                    f"<tr><td>{_tag_link(t.name)}</td><td data-l='Clock'>{clock}</td><td>"
                    f"<form method='post' action='/settings' style='margin:0'>{csrf}"
                    f"<input type='hidden' name='action' value='tag'><input type='hidden' name='name' value='{n}'>"
                    f"<input type='text' name='notes' value='{e(t.notes)}' style='width:14rem'> "
                    "<button name='op' value='notes'>Save notes</button> "
                    "<button name='op' value='recalibrate'>Find clock again</button> "
                    f"<button name='op' value='remove' onclick=\"return confirm('Remove {n}? Its log stays.')\">Remove</button>"
                    "</form></td></tr>")
            tags = ("<h2>Tags</h2><div class='panel'><table class='set'><tr class='h'><th>Tag</th><th>Clock</th><th>Notes</th></tr>"
                    + "".join(rows) + "</table></div>"
                    "<p class='muted'>Add tags on the station with <code>import-keys</code> or <code>add-tag</code>, "
                    "so the keys never cross the network.</p>")
            body = "<h2>Settings</h2>" + msg + form + login + tags
            self._html("Settings", body, status, refresh=False, sess=sess)

        def _save_settings(self, form, sess):
            new = settings.copy()
            errors, typed = {}, {}
            for f in FIELDS:
                if not f.web or f.key in locked:
                    continue
                if f.type is bool:
                    setattr(new, f.key, f.key in form)
                    typed[f.key] = f.key in form
                    continue
                raw = form.get(f.key, "")
                if f.secret:
                    if form.get(f.key + "_clear"):
                        setattr(new, f.key, "")
                        continue
                    if raw == "":
                        continue
                else:
                    typed[f.key] = raw
                try:
                    setattr(new, f.key, parse_field(f.key, raw))
                except ValueError as err:
                    errors[f.key] = str(err).capitalize() + "."
            if errors:
                return self._settings_page(sess, {}, errors, typed, status=400)
            with lock:
                if service is not None:
                    restart = service.apply(new)
                else:
                    restart = apply_settings(station, settings, new, log=lambda m: None)
                state["restart"] = sorted(set(state["restart"]) | set(restart))
                save_settings()
            return self._redirect("/settings?saved=1")

        def _change_login(self, form, sess):
            who = self._who()
            if throttle.blocked(who):
                return self._settings_page(sess, {}, login_error="Too many wrong tries. Wait a few minutes.", status=429)
            if not verify_password(form.get("current", ""), settings.web_password):
                throttle.fail(who)
                return self._settings_page(sess, {}, login_error="The current password is wrong.", status=400)
            throttle.ok(who)
            user = form.get("web_user", "").strip()
            new, again = form.get("new", ""), form.get("confirm", "")
            with lock:
                if form.get("remove"):
                    settings.web_user, settings.web_password = "", ""
                else:
                    if not user:
                        return self._settings_page(sess, {}, login_error="Enter a username.", status=400)
                    if new or again:
                        if new != again:
                            return self._settings_page(sess, {}, login_error="The new passwords don't match.", status=400)
                        try:
                            settings.web_password = hash_password(new)
                        except ValueError as err:
                            return self._settings_page(sess, {}, login_error=f"New password: {err}.", status=400)
                    settings.web_user = user
                save_settings()
                state["login"] = (settings.web_user, settings.web_password)
                sessions.drop_all()
            if not settings.web_password:
                return self._redirect("/", [self._set_cookie("", 0)])
            token, _ = sessions.create(settings.web_user)
            return self._redirect("/settings?saved=login", [self._set_cookie(token, SESSION_MAX)])

        def _tag_action(self, form, sess):
            name, op = form.get("name", ""), form.get("op")
            tag = station.tag_store.get(name)
            if tag is None:
                return self._error(404, f"There's no tag called {name}.")
            if op == "notes":
                with station.lock:
                    tag.notes = form.get("notes", "").strip()[:500]
                    station.tag_store.save()
            elif op == "recalibrate":
                if service is not None:
                    service.recalibrate(tag.name)
                else:
                    with station.lock:
                        tag.clock_offset = None
                        station.tag_store.save()
            elif op == "remove":
                with station.lock:
                    station.tag_store.remove(tag.name)
                    station.tag_store.save()
            else:
                return self._error(400, "Unknown action.")
            return self._redirect("/settings?saved=tag")

        # ------------------------------------------------------------- API
        def _limit(self, q, default=200):
            try:
                return max(1, min(int(q.get("limit") or default), 5000))
            except ValueError:
                raise ValueError("limit must be a whole number") from None

        def _event_filters(self, q):
            ev = q.get("event") or None
            if ev and ev.lower() not in ("arrived", "left", "moved"):
                raise ValueError("event must be arrived, left or moved")
            after = q.get("after_id")
            try:
                after = int(after) if after not in (None, "") else None
            except ValueError:
                raise ValueError("after_id must be a whole number") from None
            return dict(since=parse_time(q.get("since")) or 0, until=parse_time(q.get("until")),
                        tag=q.get("tag") or None, event=ev, after_id=after, limit=self._limit(q),
                        site=q.get("site") or None)

        def _api(self, path, q):
            if path == "/api/status":
                return self._json(station.snapshot())
            if path == "/api/sites":
                return self._json(station.sites())
            if path == "/api/info":
                info = {"version": __version__, "uptime_s": int(time.time() - started),
                        "adverts_heard": station.adverts, "tags": len(station.tag_store.tags)}
                if store:
                    info.update(log_bytes=store.size_bytes(), log_rows=store.counts())
                info["keep_days"] = {"sightings": settings.keep_sightings_days,
                                     "events": settings.keep_events_days}
                wh = station.webhook or webhook
                if wh is not None:
                    info["webhook"] = {"sent": wh.sent, "failed": wh.failed}
                return self._json(info)
            if path == "/api/tags":
                return self._json([tag_info(station, t.name, store) for t in station.tag_store.tags])
            if path.startswith("/api/tags/"):
                info = tag_info(station, unquote(path[len("/api/tags/"):]), store)
                if info is None:
                    return self._error(404, "no tag by that name")
                if store:
                    info["stats"] = store.tag_stats(info["name"], time.time())
                    info["recent_events"] = store.events(tag=info["name"], limit=20)
                return self._json(info)
            if path == "/api/events":
                return self._json(store.events(**self._event_filters(q)) if store else [])
            if path == "/api/events.csv":
                buf = io.StringIO()
                if store:
                    f = self._event_filters(q)
                    since = f.pop("since")
                    store.export_events_csv(buf, since, **f)
                return self._send(buf.getvalue().encode(), "text/csv; charset=utf-8", extra={
                    "Content-Disposition": 'attachment; filename="arrivals-and-departures.csv"'})
            if path == "/api/sightings":
                rows = store.sightings(tag=q.get("tag") or None, since=parse_time(q.get("since")) or 0,
                                       until=parse_time(q.get("until")), limit=self._limit(q, 500)) if store else []
                return self._json(rows)
            return self._error(404, "no such API endpoint")

        # ----------------------------------------------------------- pages
        def _dashboard(self, q, sess=None):
            e = html.escape
            snap = station.snapshot()
            tag = q.get("tag") or ""
            kind = q.get("event") or ""
            multi = snap["multi_site"]
            if kind not in ("", "arrived", "left") + (("moved",) if multi else ()):
                kind = ""
            limit = self._limit(q, 50)
            ev = store.events(tag=tag or None, event=kind or None, limit=limit) if store else []
            names = [t["name"] for t in snap["tags"]]
            if store:
                names += [n for n in store.tags_in_log() if n not in names]  # removed tags still in the log
            opts = "".join(f'<option value="{e(n)}"{" selected" if n.lower() == tag.lower() else ""}>{e(n)}</option>'
                           for n in names)
            kinds = "".join(f'<option value="{v}"{" selected" if v == kind else ""}>{label}</option>'
                            for v, label in (("", "Arrivals and departures"), ("arrived", "Arrivals only"),
                                             ("left", "Departures only"))
                            + ((("moved", "Moves between sites only"),) if multi else ()))
            sizes = "".join(f'<option{" selected" if n == limit else ""}>{n}</option>' for n in (50, 200, 1000))
            csv_q = urlencode({k: v for k, v in (("tag", tag), ("event", kind)) if v})
            csv_link = "" if not self._api_allowed() else f' <a href="/api/events.csv?{e(csv_q)}">Download CSV</a>'
            now = time.time()
            others = len(snap["other_trackers"])
            banner = ("" if settings.web_password else
                      "<p class='note'>No login is set, so anyone who can reach this page can see it. "
                      "Set one with <code>set-password</code> on the station to turn on the login and the "
                      "settings page.</p>")
            body = banner + (
                "<h2>Your tags</h2>"
                + (f"<p class='sum'>{_summary(snap['tags'])}</p>"
                   f"<ul class='cards'>{''.join(_card(t, now, multi) for t in snap['tags'])}</ul>" if snap["tags"] else
                   "<p class='note'>No tags yet. Add them on the station with <code>import-keys</code> or "
                   "<code>add-tag</code>.</p>")
                + (_sites_table(snap["sites"]) if multi else "")
                + "<h2>Arrivals and departures</h2>"
                f'<form method="get" class="filters"><select name="tag" aria-label="Tag" onchange="this.form.submit()"><option value="">All tags</option>{opts}</select> '
                f'<select name="event" aria-label="Kind of event" onchange="this.form.submit()">{kinds}</select> '
                f'<select name="limit" aria-label="How many to show" onchange="this.form.submit()">{sizes}</select> '
                f'<noscript><button>Show</button></noscript>{csv_link}</form>'
                + _event_table(ev, show_site=multi) +
                f"<p class='muted'>Updated {e(dt(now))}. <a href='/others'>Other Find Hub trackers</a> in range: "
                f"{others}.</p>")
            self._html("BeaconSentinel", body, sess=sess)

        def _tag_page(self, name, sess=None):
            e = html.escape
            info = tag_info(station, name, store)
            if info is None:
                return self._error(404, f"There's no tag called {name}.")
            rows = []
            now = time.time()
            if info["present"] and info.get("since_ts"):
                rows.append(("Here since", e(dt(info["since_ts"]))))
                rows.append(("Here for", e(_fmt_duration(now - info["since_ts"]))))
            if not info["present"] and info["calibrated"]:
                rows.append(("Last seen", e(dt(info.get("last_seen_ts")) or "never")))
                if info.get("last_seen_ts"):
                    rows.append(("Away for", e(_fmt_duration(now - info["last_seen_ts"]))))
            multi = station.multi_site
            if multi and info.get("site"):
                rows.append(("Site", e(info["site"])))
            elif multi and info.get("last_site") and info["calibrated"]:
                rows.append(("Last at", e(info["last_site"])))
            if multi and info.get("heard_at"):
                rows.append(("Heard by", "<br>".join(
                    e(f"{h['site']}: {h['rssi']} dBm, {h['seconds_ago']} s ago") for h in info["heard_at"])))
            if info["present"] and info["rssi"] is not None:
                rows.append(("Signal", e(f"{info['rssi']} dBm, about {info['distance_m']} m ({info['proximity']})")))
            if info["battery"]:
                rows.append(("Battery", e(info["battery"])))
            rows.append(("Clock", "known" if info["clock_known"] else "not found yet"))
            if info["paired"]:
                rows.append(("Paired", e(dt(station.tag_store.get(info["name"]).paired))))
            if info["notes"]:
                rows.append(("Notes", e(info["notes"])))
            ev_html = sig_html = ""
            if store:
                st = store.tag_stats(info["name"], time.time())
                rows += [("Visits", e(f"{st['visits_24h']} in the last day, {st['visits_7d']} in the last week")),
                         ("Time here", e(f"{st['hours_here_24h']} h in the last day, {st['hours_here_7d']} h in the last week")),
                         ("Time away", e(f"{st['hours_away_24h']} h in the last day, {st['hours_away_7d']} h in the last week"))]
                if st["first_logged_ts"]:
                    rows.append(("First logged", e(dt(st["first_logged_ts"]))))
                ev = store.events(tag=info["name"], limit=100)
                ev_html = "<h3>Arrivals and departures</h3>" + _event_table(ev, show_tag=False, show_site=multi)
                sig = store.sightings(tag=info["name"], limit=20)
                if sig:
                    sig_html = ("<h3>Recent signal readings</h3><div class='panel'><table class='stack'><tr class='h'><th>Time</th>"
                                + ("<th>Site</th>" if multi else "") + "<th>Signal</th><th>Battery</th></tr>"
                                + "".join(f"<tr><td class='a t'>{e(dt(s['ts']))}</td>"
                                          + (f"<td class='c'>{e(s['site'] or '')}</td>" if multi else "") +
                                          f"<td class='b'>{'' if s['rssi'] is None else str(round(s['rssi'])) + ' dBm'}</td>"
                                          f"<td class='c' data-l='Battery'>{e(s['battery'] or '')}</td></tr>" for s in sig)
                                + "</table></div>")
            body = (f"<p><a href='/'>&larr; All tags</a></p><div class='head {_state(info)}'>"
                    f"<span class='glyph'>{look.tag_icon(info['name'])}</span><h2>{e(info['name'])}</h2>"
                    f"{_status_pill(info)}{look.battery_pill(info['battery'])}</div>"
                    + "<div class='panel'><dl>" + "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows) + "</dl></div>"
                    + ev_html + sig_html)
            self._html(info["name"], body, sess=sess)

        def _others_page(self, q, sess=None):
            """Trackers that aren't yours: in range now, and the log of them a
            day at a time (it can be large, and a day is quick to read)."""
            e = html.escape
            now = time.time()
            snap = station.snapshot(now)
            multi = snap["multi_site"]
            body = ("<h2>Other trackers</h2>"
                    "<p>Find Hub trackers the station hears that aren't yours. Each one changes its identifier about "
                    "every 17 minutes, so <b>one tracker shows up as many rows</b>, and the station can't tell which "
                    "rows are the same one or whose it is. A tag of yours is also listed here until its clock is found.</p>"
                    "<p class='muted'><b>Separated from owner</b> means the tracker says it has been away from its "
                    "owner's phone for a while.</p>")
            near = sorted(snap["other_trackers"], key=lambda u: -u["rssi"])
            body += "<h3>In range now</h3>"
            if near:
                body += ("<div class='panel'><table class='stack'><tr class='h'><th>Identifier</th><th>Status</th>"
                         + ("<th>Site</th>" if multi else "") + "<th>Signal</th><th>Last heard</th><th>Heard for</th></tr>"
                         + "".join(
                             f"<tr><td class='a'>{_identifier(u['eid'])}</td><td class='b'>{look.owner_pill(u['utp'])}</td>"
                             + (f"<td class='c' data-l='Site'>{e(u['site'] or '')}</td>" if multi else "")
                             + f"<td class='c' data-l='Signal'>{self._signal(u['rssi'])}</td>"
                             f"<td class='c' data-l='Last heard'>{look.span(now - u['last_seen_ts'])} ago</td>"
                             f"<td class='c' data-l='Heard for'>{look.span(u['seen_for_s'])}</td></tr>" for u in near)
                         + "</table></div>")
            else:
                body += "<div class='panel'><p class='muted'>None heard in the last 5 minutes.</p></div>"
            log, live = self._others_log(q, now, snap)
            self._html("Other trackers", body + log, sess=sess, refresh=live)

        def _signal(self, rssi) -> str:
            if rssi is None:
                return ""
            near = proximity_label(rssi, station.rssi_at_1m)
            return f"{look.bars(look.BARS.get(near, 1))} {html.escape(near.capitalize())} ({round(rssi)} dBm)"

        def _others_log(self, q, now, snap) -> tuple[str, bool]:
            """The log part of the page, and whether it's still growing."""
            e = html.escape
            multi = snap["multi_site"]
            today = day_of(now)
            try:
                day = date.fromisoformat(q["day"]) if q.get("day") else today
            except ValueError:
                raise ValueError("day must look like 2026-12-29") from None
            try:
                page = min(max(1, int(q.get("page") or 1)), 100_000)
            except ValueError:
                raise ValueError("page must be a whole number") from None
            separated = q.get("show") == "separated"
            site = (q.get("site") or "") if multi else ""
            start, end = day_bounds(day)
            before, after = store.others_around(start, end) if store else (None, None)
            total, rows = store.others(start, end, OTHERS_PER_PAGE, (page - 1) * OTHERS_PER_PAGE,
                                       separated, site or None) if store else (0, [])
            out = "<h3>Log</h3>"
            if not station.log_others:
                out += ("<p class='note'>Logging these is off, so nothing new is added here. To keep a log, tick "
                        "<b>Also log trackers that aren't yours</b> in <a href='/settings'>Settings</a>, under Log.</p>")
            if not rows and before is None and after is None and page == 1 and not (separated or site):
                if station.log_others:
                    out += ("<div class='panel'><p class='muted'>Nothing logged yet. Trackers appear here once the "
                            "station hears one.</p></div>")
                return out, True

            def link(label, **kw):
                keep = {"day": day.isoformat(), "show": "separated" if separated else "", "site": site, **kw}
                return f"<a href='/others?{e(urlencode({k: v for k, v in keep.items() if v}))}'>{label}</a>"

            def name(d):
                return "Today" if d == today else f"{d:%a}, {d:%b} {d.day}" + (f", {d.year}" if d.year != today.year else "")

            out += ("<div class='days'>"
                    + (link(f"&larr; {name(day_of(before))}", day=day_of(before).isoformat()) if before is not None else "")
                    + f"<b>{name(day)}</b>"
                    + (link(f"{name(day_of(after))} &rarr;", day=day_of(after).isoformat()) if after is not None else
                       link("Today &rarr;", day="") if day < today else "") + "</div>")
            sites = [x["site"] for x in snap["sites"]] if multi else []
            if site and site not in sites:
                sites.append(site)
            out += (f"<form method='get' class='filters'><input type='hidden' name='day' value='{day.isoformat()}'>"
                    "<select name='show' aria-label='Which trackers' onchange='this.form.submit()'><option value=''>All</option>"
                    f"<option value='separated'{' selected' if separated else ''}>Separated from owner only</option></select>"
                    + ("<select name='site' aria-label='Site' onchange='this.form.submit()'><option value=''>All sites</option>"
                       + "".join(f"<option{' selected' if s == site else ''}>{e(s)}</option>" for s in sites) + "</select>"
                       if multi else "")
                    + "<noscript><button>Show</button></noscript></form>")
            if not rows:
                out += "<div class='panel'><p class='muted'>Nothing to show here for this day.</p></div>"
                return out, day == today and page == 1

            def when(r):
                a, b = dt(r["first_ts"], with_date=False), dt(r["last_ts"], with_date=False)
                return e(a if a == b else f"{a.rsplit(' ', 1)[0]} to {b}")

            first = (page - 1) * OTHERS_PER_PAGE + 1
            out += (f"<p class='muted'>{total:,} identifier{'' if total == 1 else 's'}, last heard first"
                    + (f". Showing {first:,} to {first + len(rows) - 1:,}" if total > len(rows) else "") + ".</p>"
                    "<div class='panel'><table class='stack'><tr class='h'><th>Heard</th><th>Identifier</th><th>Status</th>"
                    + ("<th>Site</th>" if multi else "") + "<th>Strongest signal</th><th>Readings</th></tr>"
                    + "".join(
                        f"<tr><td class='c t'>{when(r)}</td><td class='a'>{_identifier(r['eid'])}</td>"
                        f"<td class='b'>{look.owner_pill(r['separated_from_owner'])}</td>"
                        + (f"<td class='c' data-l='Site'>{e((r['site'] or '').replace(',', ', '))}</td>" if multi else "")
                        + f"<td class='c' data-l='Strongest signal'>{self._signal(r['rssi'])}</td>"
                        f"<td class='c' data-l='Readings'>{r['readings']:,}</td></tr>" for r in rows)
                    + "</table></div>")
            if total > OTHERS_PER_PAGE:
                out += ("<div class='days'>" + (link("&larr; Newer", page=page - 1) if page > 1 else "")
                        + (link("Older &rarr;", page=page + 1) if first + len(rows) - 1 < total else "") + "</div>")
            return out, day == today and page == 1

    httpd = ThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd
