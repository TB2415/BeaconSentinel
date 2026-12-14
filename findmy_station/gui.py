"""Desktop window for the tag station (Tkinter, ships with Python).

    python -m findmy_station gui           # your tags
    python -m findmy_station gui --demo    # simulated tags, no Bluetooth needed
    python -m findmy_station receiver-gui  # a receiver at another site
"""

from __future__ import annotations

import asyncio
import collections
import secrets
import sys
import threading
import tempfile
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .presence import PresenceTracker
from .storage import _dt, set_timezone
from .auth import hash_password
from .service import FIELDS, Settings, StationService, parse_field
from .station import Station
from .storage import Store
from .tags import Tag, TagStore, normalise_eik

REFRESH_MS = 1500
GREEN, GREY, AMBER, RED = "#1a7f37", "#6e7781", "#9a6700", "#cf222e"


# ------------------------------------------------------------------ formatting
def _clock(dt: datetime) -> str:
    h = dt.hour % 12 or 12
    return f"{h}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"


def fmt_time(ts: float | None, now: float | None = None) -> str:
    if not ts:
        return ""
    dt, today = _dt(ts), _dt(now or time.time())
    if dt.date() == today.date():
        return _clock(dt)
    if dt.year == today.year:
        return f"{dt:%a %b} {dt.day}, {_clock(dt)}"
    return f"{dt:%b} {dt.day} {dt.year}, {_clock(dt)}"


def fmt_ago(seconds: float | None) -> str:
    if seconds is None:
        return "never"
    s = int(seconds)
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{s // 60} min ago"
    if s < 86400:
        return f"{s // 3600} h {s % 3600 // 60:02d} min ago"
    return f"{s // 86400} days ago"


def fmt_for(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return "under a minute"
    if s < 3600:
        return f"{s // 60} min"
    return f"{s // 3600} h {s % 3600 // 60:02d} min"


# ---------------------------------------------------------------------- dialogs
class _Dialog(tk.Toplevel):
    def __init__(self, parent, title):
        super().__init__(parent)
        self.title(title)
        self.transient(parent)
        self.resizable(False, False)
        self.result = None
        self.body = ttk.Frame(self, padding=14)
        self.body.grid(sticky="nsew")
        self.bind("<Escape>", lambda e: self.destroy())

    def buttons(self, row, ok_text="OK"):
        bar = ttk.Frame(self.body)
        bar.grid(row=row, column=0, columnspan=3, sticky="e", pady=(12, 0))
        ttk.Button(bar, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(bar, text=ok_text, command=self.on_ok).pack(side="right", padx=(0, 6))
        self.bind("<Return>", lambda e: self.on_ok())

    def show(self):
        self.update_idletasks()
        p = self.master
        x = p.winfo_rootx() + max(0, (p.winfo_width() - self.winfo_reqwidth()) // 2)
        y = p.winfo_rooty() + max(0, (p.winfo_height() - self.winfo_reqheight()) // 3)
        self.geometry(f"+{x}+{y}")
        self.grab_set()
        self.wait_window()
        return self.result

    def on_ok(self):  # pragma: no cover - overridden
        self.destroy()


class AddTagDialog(_Dialog):
    def __init__(self, parent, existing: set[str]):
        super().__init__(parent, "Add a tag")
        self.existing = existing
        b = self.body
        ttk.Label(b, text="Name").grid(row=0, column=0, sticky="w")
        self.name = ttk.Entry(b, width=40)
        self.name.grid(row=0, column=1, columnspan=2, sticky="we", pady=3)
        ttk.Label(b, text="Identity key").grid(row=1, column=0, sticky="w")
        self.key = ttk.Entry(b, width=40, show="•")
        self.key.grid(row=1, column=1, sticky="we", pady=3)
        self.show_key = tk.BooleanVar()
        ttk.Checkbutton(b, text="Show", variable=self.show_key,
                        command=lambda: self.key.config(show="" if self.show_key.get() else "•")).grid(row=1, column=2, padx=(6, 0))
        ttk.Label(b, text="Curve").grid(row=2, column=0, sticky="w")
        self.curve = ttk.Combobox(b, values=["auto", "secp160r1", "secp256r1"], state="readonly", width=12)
        self.curve.set("auto")
        self.curve.grid(row=2, column=1, sticky="w", pady=3)
        ttk.Label(b, foreground=GREY, wraplength=380, justify="left",
                  text="The key is the tag's 32-byte identity key, 64 hex characters. "
                       "It is stored only on this PC, in tags.json.").grid(row=3, column=0, columnspan=3, sticky="w", pady=(8, 0))
        self.buttons(4, "Add")
        self.name.focus_set()

    def on_ok(self):
        name = self.name.get().strip()
        if not name:
            return messagebox.showerror("Add a tag", "Give the tag a name.", parent=self)
        if name.lower() in self.existing:
            return messagebox.showerror("Add a tag", f"There's already a tag called {name}.", parent=self)
        try:
            eik = normalise_eik(self.key.get())
        except ValueError as e:
            return messagebox.showerror("Add a tag", f"That key doesn't look right: {e}", parent=self)
        self.result = Tag(name, eik, curve=self.curve.get())
        self.destroy()


class SettingsDialog(_Dialog):
    """Every setting, one tab per group, plus the web page login."""

    def __init__(self, parent, settings: Settings):
        super().__init__(parent, "Settings")
        self.settings = settings
        self.vars: dict[str, tk.Variable] = {}
        self.clear: dict[str, tk.BooleanVar] = {}
        nb = ttk.Notebook(self.body)
        nb.grid(row=0, column=0, columnspan=3, sticky="nsew")
        self.notebook = nb
        tabs: dict[str, ttk.Frame] = {}
        rows: dict[str, int] = {}
        for f in FIELDS:
            if f.group not in tabs:
                tabs[f.group] = ttk.Frame(nb, padding=10)
                nb.add(tabs[f.group], text=f.group)
                rows[f.group] = 0
            tab, r = tabs[f.group], rows[f.group]
            cur = getattr(settings, f.key)
            if f.type is bool:
                v = tk.BooleanVar(value=bool(cur))
                ttk.Checkbutton(tab, text=f.label, variable=v).grid(row=r, column=0, columnspan=2, sticky="w", pady=2)
            else:
                ttk.Label(tab, text=f.label + (" (after a restart)" if f.restart else "")).grid(
                    row=r, column=0, sticky="w", pady=2)
                if f.secret:
                    v = tk.StringVar(value="")
                    ttk.Entry(tab, textvariable=v, width=24, show="•").grid(row=r, column=1, sticky="w", padx=(10, 0))
                    if cur:
                        c = tk.BooleanVar()
                        ttk.Checkbutton(tab, text="remove", variable=c).grid(row=r, column=2, padx=(6, 0))
                        self.clear[f.key] = c
                else:
                    text = f"{cur:g}" if isinstance(cur, float) else str(cur)
                    v = tk.StringVar(value=text)
                    ttk.Entry(tab, textvariable=v, width=24).grid(row=r, column=1, sticky="w", padx=(10, 0))
            self.vars[f.key] = v
            rows[f.group] = r + 1
        if "Sites" in tabs:
            tab, r = tabs["Sites"], rows["Sites"]
            self.key_shown = tk.StringVar()
            bar = ttk.Frame(tab)
            bar.grid(row=r, column=0, columnspan=3, sticky="w", pady=(8, 0))
            ttk.Button(bar, text="Make a new key", command=self._new_key).pack(side="left")
            if settings.receiver_token:
                ttk.Button(bar, text="Show the key", command=lambda: self.key_shown.set(settings.receiver_token)
                           ).pack(side="left", padx=6)
            ttk.Entry(tab, textvariable=self.key_shown, width=40, state="readonly").grid(
                row=r + 1, column=0, columnspan=3, sticky="w", pady=(4, 0))
            ttk.Label(tab, foreground=GREY, wraplength=460, justify="left",
                      text="Receivers are other PCs at other places that listen for your tags and send what they "
                           "hear here. Each one needs this key and this station's web page address, so the web "
                           "page must be on (Web and API tab).").grid(row=r + 2, column=0, columnspan=3, sticky="w",
                                                                     pady=(6, 0))
            rows["Sites"] = r + 3
        for g, tab in tabs.items():
            if any(f.secret for f in FIELDS if f.group == g):
                ttk.Label(tab, text="Hidden fields: leave blank to keep what's set.", foreground=GREY).grid(
                    row=rows[g], column=0, columnspan=3, sticky="w", pady=(8, 0))
        # web login
        lt = ttk.Frame(nb, padding=10)
        nb.add(lt, text="Web login")
        self.login_user = tk.StringVar(value=settings.web_user)
        self.login_pw = tk.StringVar()
        self.login_pw2 = tk.StringVar()
        self.login_off = tk.BooleanVar()
        for r, (label, var, show) in enumerate((("Username", self.login_user, ""),
                                                ("New password (blank keeps it)", self.login_pw, "•"),
                                                ("New password again", self.login_pw2, "•"))):
            ttk.Label(lt, text=label).grid(row=r, column=0, sticky="w", pady=2)
            ttk.Entry(lt, textvariable=var, width=24, show=show).grid(row=r, column=1, sticky="w", padx=(10, 0))
        state = "A login is set." if settings.web_password else "No login is set: the web pages are open and the web settings page is off."
        ttk.Label(lt, text=state, foreground=GREY, wraplength=420).grid(row=3, column=0, columnspan=2, sticky="w", pady=(8, 0))
        if settings.web_password:
            ttk.Checkbutton(lt, text="Turn the login off", variable=self.login_off).grid(row=4, column=0, columnspan=2, sticky="w")
        self.buttons(1, "Save")

    def _new_key(self):
        key = secrets.token_urlsafe(24)
        self.vars["receiver_token"].set(key)
        if "receiver_token" in self.clear:
            self.clear["receiver_token"].set(False)
        self.key_shown.set(key)

    def on_ok(self):
        new = self.settings.copy()
        for f in FIELDS:
            raw = self.vars[f.key].get()
            if f.secret:
                if f.key in self.clear and self.clear[f.key].get():
                    setattr(new, f.key, "")
                    continue
                if not str(raw).strip():
                    continue
            try:
                setattr(new, f.key, parse_field(f.key, raw))
            except ValueError as e:
                return messagebox.showerror("Settings", f"“{f.label}”: {e}.", parent=self)
        if self.login_off.get():
            new.web_user, new.web_password = "", ""
        else:
            pw, pw2 = self.login_pw.get(), self.login_pw2.get()
            user = self.login_user.get().strip()
            if pw or pw2:
                if pw != pw2:
                    return messagebox.showerror("Settings", "The two new passwords don't match.", parent=self)
                if not user:
                    return messagebox.showerror("Settings", "Enter a username for the web login.", parent=self)
                try:
                    new.web_password = hash_password(pw)
                except ValueError as e:
                    return messagebox.showerror("Settings", f"Web login password: {e}.", parent=self)
            if new.web_password:
                if not user:
                    return messagebox.showerror("Settings", "Enter a username for the web login.", parent=self)
                new.web_user = user
        self.result = new
        self.destroy()


# ------------------------------------------------------------------------- app
class App:
    def __init__(self, root: tk.Tk, data_dir: Path, demo: bool = False):
        self.root = root
        self.demo = demo
        self.data_dir = Path(data_dir)
        self.settings_path = self.data_dir / "settings.json"
        feeder = None
        if demo:
            from .demo import setup_gui_demo
            feeder = setup_gui_demo(self.data_dir)
            self.settings = Settings(away=20)
        else:
            self.settings = Settings.load(self.settings_path)
            try:
                set_timezone(self.settings.timezone)
            except ValueError:
                self.settings.timezone = ""
        self.tag_store = TagStore(self.data_dir / "tags.json")
        self.store = Store(self.data_dir / "station.db")
        self.messages: collections.deque[str] = collections.deque(maxlen=500)
        self.station = Station(self.tag_store, self.store, self._presence(), rssi_at_1m=self.settings.rssi_at_1m,
                               log=self._log)
        self.service = StationService(self.station, self.settings, log=self._log, feeder=feeder)
        self.httpd = None
        self._shown_messages = 0
        self._events_key = None
        self._last_event_note = ""

        root.title("BeaconSentinel" + (" (demo)" if demo else ""))
        root.geometry("860x520")
        root.minsize(640, 380)
        self._style()
        self._build()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.start()
        root.after(300, self.refresh)

    # ---- setup
    def _presence(self):
        s = self.settings
        return PresenceTracker(away_after=s.away, min_rssi=s.min_rssi, arrive_hits=s.arrive_hits,
                               arrive_within=s.arrive_within)

    def _style(self):
        style = ttk.Style(self.root)
        if sys.platform.startswith("linux") and "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("Headline.TLabel", font=("TkDefaultFont", 13, "bold"))
        style.configure("Treeview", rowheight=24)

    def _tree(self, parent, cols):
        frame = ttk.Frame(parent)
        tree = ttk.Treeview(frame, columns=[c for c, _w in cols], show="headings", selectmode="browse")
        for c, w in cols:
            tree.heading(c, text=c)
            tree.column(c, width=w, anchor="w", stretch=True)
        sb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        tree.tag_configure("here", foreground=GREEN)
        tree.tag_configure("away", foreground=GREY)
        tree.tag_configure("wait", foreground=AMBER)
        tree.tag_configure("alert", foreground=RED)
        return frame, tree

    def _build(self):
        top = ttk.Frame(self.root, padding=(12, 10, 12, 4))
        top.pack(fill="x")
        self.headline = ttk.Label(top, text="Starting…", style="Headline.TLabel")
        self.headline.pack(side="left")
        ttk.Button(top, text="Settings…", command=self.open_settings).pack(side="right")
        self.toggle_btn = ttk.Button(top, text="Stop", command=self.toggle)
        self.toggle_btn.pack(side="right", padx=6)
        self.subline = ttk.Label(self.root, text="", foreground=GREY, padding=(12, 0, 12, 6))
        self.subline.pack(fill="x")

        nb = ttk.Notebook(self.root)
        nb.pack(fill="both", expand=True, padx=12)

        # Tags
        tab = ttk.Frame(nb, padding=8)
        nb.add(tab, text="Tags")
        f, self.tags_tree = self._tree(tab, [("Tag", 150), ("Status", 120), ("Site", 110), ("Since / last seen", 190),
                                             ("Signal", 160), ("Battery", 80)])
        self.tags_tree.bind("<Double-1>", self.open_tag_page)
        f.pack(fill="both", expand=True)
        bar = ttk.Frame(tab, padding=(0, 8, 0, 0))
        bar.pack(fill="x")
        ttk.Button(bar, text="Add tag…", command=self.add_tag).pack(side="left")
        ttk.Button(bar, text="Remove", command=self.remove_tag).pack(side="left", padx=6)
        ttk.Button(bar, text="Recalibrate", command=self.recalibrate).pack(side="left")

        # Log
        tab = ttk.Frame(nb, padding=8)
        nb.add(tab, text="Arrivals and departures")
        bar = ttk.Frame(tab, padding=(0, 0, 0, 8))
        bar.pack(fill="x")
        ttk.Label(bar, text="Show").pack(side="left")
        self.filter = ttk.Combobox(bar, state="readonly", width=20)
        self.filter.pack(side="left", padx=6)
        self.filter.bind("<<ComboboxSelected>>", lambda e: self._refresh_events(force=True))
        ttk.Button(bar, text="Export CSV…", command=self.export_csv).pack(side="right")
        f, self.events_tree = self._tree(tab, [("Time", 180), ("Tag", 150), ("Event", 90), ("Site", 110),
                                               ("Detail", 260)])
        f.pack(fill="both", expand=True)

        # Sites
        tab = ttk.Frame(nb, padding=8)
        nb.add(tab, text="Sites")
        self.sites_note = ttk.Label(tab, foreground=GREY, wraplength=780, justify="left")
        self.sites_note.pack(fill="x", pady=(0, 8))
        f, self.sites_tree = self._tree(tab, [("Site", 160), ("Status", 120), ("Last heard from", 170),
                                              ("Tags here", 90), ("Readings received", 140), ("Waiting to send", 120)])
        f.pack(fill="both", expand=True)
        self._multi = None

        # Nearby
        tab = ttk.Frame(nb, padding=8)
        nb.add(tab, text="Other trackers nearby")
        ttk.Label(tab, foreground=GREY, wraplength=780, justify="left",
                  text="Find Hub trackers in range that aren't yours. Their IDs change about every 17 minutes, "
                       "so one tracker can appear more than once. “Separated from owner” is the state that "
                       "triggers Android's unknown-tracker alerts.").pack(fill="x", pady=(0, 8))
        f, self.others_tree = self._tree(tab, [("ID", 160), ("Signal", 120), ("Heard for", 140), ("State", 200)])
        f.pack(fill="both", expand=True)

        # Messages
        tab = ttk.Frame(nb, padding=8)
        nb.add(tab, text="Messages")
        self.msg_text = tk.Text(tab, height=10, wrap="word", state="disabled", relief="flat")
        self.msg_text.pack(fill="both", expand=True)

        self.statusbar = ttk.Label(self.root, text="", foreground=GREY, padding=(12, 4))
        self.statusbar.pack(fill="x")

    def _log(self, msg: str) -> None:  # called from any thread
        self.messages.append(f"{datetime.now():%H:%M:%S}  {msg}")

    # ---- scanning
    def start(self):
        if self.settings.webhook and self.station.webhook is None:
            from .webhook import Webhook
            self.station.webhook = Webhook(self.settings.webhook, self.settings.webhook_secret, log=self._log)
        if self.settings.http and self.httpd is None:
            try:
                from .web import serve
                host, _, port = self.settings.http.rpartition(":")
                self.httpd = serve(self.station, self.store, host or "127.0.0.1", int(port),
                                   settings=self.settings, service=self.service,
                                   settings_path=None if self.demo else self.settings_path)
                self._log(f"Web page on http://{host or '127.0.0.1'}:{port}/")
            except OSError as e:
                self._log(f"Couldn't start the web page: {e}")
        self.service.start()
        self._log("Scanning started.")
        self.toggle_btn.config(text="Stop")

    def stop(self):
        self.service.stop()
        if self.httpd:
            self.httpd.shutdown()
            self.httpd = None
        self._log("Scanning stopped.")
        self.toggle_btn.config(text="Start")

    def toggle(self):
        self.stop() if self.service.is_alive() else self.start()

    # ---- actions
    def add_tag(self):
        tag = AddTagDialog(self.root, {t.name.lower() for t in self.tag_store.tags}).show()
        if not tag:
            return
        with self.station.lock:
            self.tag_store.add(tag)
            self.tag_store.save()
        self.service.recalibrate(tag.name)
        self._log(f"Added {tag.name}. Bring it near this PC; it's recognised once its clock is worked out.")

    def open_tag_page(self, _event=None):
        sel = self.tags_tree.selection()
        if not sel:
            return
        if not self.httpd:
            messagebox.showinfo("BeaconSentinel", "Turn on the status page in Settings to see a page for each tag.",
                                parent=self.root)
            return
        import webbrowser
        from urllib.parse import quote
        host, _, port = self.settings.http.rpartition(":")
        host = "127.0.0.1" if host in ("", "0.0.0.0", "::") else host
        webbrowser.open(f"http://{host}:{port}/tag/{quote(sel[0], safe='')}")

    def _selected_tag(self):
        sel = self.tags_tree.selection()
        if not sel:
            messagebox.showinfo("BeaconSentinel", "Select a tag first.", parent=self.root)
            return None
        return sel[0]

    def remove_tag(self):
        name = self._selected_tag()
        if name and messagebox.askyesno("Remove tag", f"Remove {name}? Its key is deleted from this PC. "
                                        "The log keeps its past arrivals and departures.", parent=self.root):
            with self.station.lock:
                self.tag_store.remove(name)
                self.tag_store.save()
            self.tags_tree.delete(name)
            self._log(f"Removed {name}.")

    def recalibrate(self):
        name = self._selected_tag()
        if name:
            self.service.recalibrate(name)
            self._log(f"{name} will be recalibrated the next time it's heard.")

    def export_csv(self):
        path = filedialog.asksaveasfilename(parent=self.root, defaultextension=".csv",
                                            initialfile="tag-arrivals.csv", filetypes=[("CSV", "*.csv")])
        if path:
            n = self.store.export_events_csv(Path(path))
            self._log(f"Exported {n} events to {path}")

    def open_settings(self):
        new = SettingsDialog(self.root, self.settings).show()
        if not new:
            return
        self.settings.web_user, self.settings.web_password = new.web_user, new.web_password
        restart = self.service.apply(new)  # changes what it can at once
        if not self.demo:
            self.settings.save(self.settings_path)
        self._log("Settings saved.")
        if restart and self.service.is_alive():
            self._log("Restarting to use: " + ", ".join(restart))
            self.stop()
            self.start()

    def on_close(self):
        try:
            self.stop()
        finally:
            self.store.close()
            self.root.destroy()

    # ---- refresh
    def refresh(self):
        try:
            now = time.time()
            snap = self.station.snapshot(now)
            self._refresh_multi(snap)
            self._refresh_tags(snap, now)
            self._refresh_events()
            self._refresh_sites(snap, now)
            self._refresh_others(snap, now)
            self._refresh_messages()
            self._refresh_headline(snap)
        finally:
            self.root.after(REFRESH_MS, self.refresh)

    def _refresh_tags(self, snap, now):
        seen = set()
        for t in snap["tags"]:
            name = t["name"]
            seen.add(name)
            if not t["calibrated"]:
                row, tag = (name, "Learning its clock" if self.service.calibrating == name else "Waiting to hear it",
                            "", "", "", ""), "wait"
            elif t["present"]:
                sig = f"{t['proximity']} (~{t['distance_m']} m)" if t["rssi"] is not None else ""
                row, tag = (name, "Here", t.get("site") or "", f"since {fmt_time(t['since_ts'], now)}", sig,
                            t["battery"] or ""), "here"
            else:
                last = f"last seen {fmt_time(t['last_seen_ts'], now)}" if t["last_seen_ts"] else "not seen yet"
                site = f"last at {t['last_site']}" if t.get("last_site") else ""
                row, tag = (name, "Away", site, last, "", t["battery"] or ""), "away"
            if self.tags_tree.exists(name):
                self.tags_tree.item(name, values=row, tags=(tag,))
            else:
                self.tags_tree.insert("", "end", iid=name, values=row, tags=(tag,))
        for iid in self.tags_tree.get_children():
            if iid not in seen:
                self.tags_tree.delete(iid)
        names = ["All tags"] + [t.name for t in self.tag_store.tags]
        if list(self.filter["values"]) != names:
            self.filter["values"] = names
            if self.filter.get() not in names:
                self.filter.set("All tags")

    def _refresh_events(self, force=False):
        tag = self.filter.get()
        tag = None if tag in ("", "All tags") else tag
        rows = self.store.events(tag=tag, limit=500)
        key = (tag, len(rows), rows[0]["ts"] if rows else None)
        if key == self._events_key and not force:
            return
        if self._events_key and rows and key[1:] != self._events_key[1:] and tag is None:
            r = rows[0]
            self._last_event_note = f"{r['tag']} {r['event']} at {fmt_time(r['ts'])}"
        self._events_key = key
        self.events_tree.delete(*self.events_tree.get_children())
        for r in rows:
            kind = {"arrived": "here", "left": "away"}.get(r["event"], "")
            self.events_tree.insert("", "end", values=(fmt_time(r["ts"]), r["tag"], r["event"].capitalize(),
                                                       r.get("site") or "", r["detail"] or ""), tags=(kind,))

    def _refresh_multi(self, snap):
        multi = snap["multi_site"]
        if multi == self._multi:
            return
        self._multi = multi
        self.tags_tree["displaycolumns"] = [c for c in self.tags_tree["columns"] if multi or c != "Site"]
        self.events_tree["displaycolumns"] = [c for c in self.events_tree["columns"] if multi or c != "Site"]

    def _refresh_sites(self, snap, now):
        if not snap["multi_site"]:
            self.sites_note.config(text="Only this PC is listening. To add receivers at other places, make a "
                                        "receiver key under Settings… > Sites, turn on the web page, and run "
                                        "receiver-setup on each other PC.")
        else:
            self.sites_note.config(text="This station and the receivers that send to it. A tag is at the site "
                                        "that hears it most strongly.")
        self.sites_tree.delete(*self.sites_tree.get_children())
        for x in snap["sites"]:
            if x["kind"] == "this station":
                state, last, tag = "This station", "", "here"
            elif x["online"]:
                state, last, tag = "Online", fmt_time(x["last_contact_ts"], now), "here"
            else:
                state, last, tag = "Offline", fmt_time(x["last_contact_ts"], now), "alert"
            got = "" if x.get("readings") is None else f"{x['readings']:,}"
            self.sites_tree.insert("", "end", values=(x["site"], state, last, x["tags_here"], got,
                                                      f"{x['queued']:,}" if x.get("queued") else ""), tags=(tag,))

    def _refresh_others(self, snap, now):
        self.others_tree.delete(*self.others_tree.get_children())
        for o in sorted(snap["other_trackers"], key=lambda o: -o["rssi"]):
            state = "Separated from owner" if o["utp"] else "With its owner"
            self.others_tree.insert("", "end", values=(o["eid"], f"{o['rssi']} dBm", fmt_for(o["seen_for_s"]), state),
                                    tags=("alert" if o["utp"] else "away",))

    def _refresh_messages(self):
        msgs = list(self.messages)
        new = msgs[self._shown_messages:] if len(msgs) >= self._shown_messages else msgs
        if new:
            self.msg_text.config(state="normal")
            self.msg_text.insert("end", "\n".join(new) + "\n")
            self.msg_text.see("end")
            self.msg_text.config(state="disabled")
        self._shown_messages = len(msgs)

    def _refresh_headline(self, snap):
        tags = snap["tags"]
        here = sum(1 for t in tags if t["present"])
        if self.service.error:
            self.headline.config(text="Bluetooth isn't working", foreground=RED)
            self.subline.config(text=self.service.error.splitlines()[0])
            self.toggle_btn.config(text="Try again")
        elif not self.service.is_alive():
            self.headline.config(text="Stopped", foreground=GREY)
            self.subline.config(text="Press Start to watch for your tags again.")
        elif not tags:
            self.headline.config(text="Add a tag to start", foreground=AMBER)
            self.subline.config(text="Use “Add tag…” with the tag's name and identity key.")
        else:
            self.headline.config(text=f"{here} of {len(tags)} tag{'s' if len(tags) != 1 else ''} here",
                                 foreground=GREEN if here else GREY)
            sub = f"Working out {self.service.calibrating}'s clock…" if self.service.calibrating else "Watching"
            if self._last_event_note:
                sub += f"  ·  Latest: {self._last_event_note}"
            self.subline.config(text=sub)
        page = f"  ·  Status page {self.settings.http}" if self.httpd else ""
        receivers = [x for x in snap["sites"] if x["kind"] == "receiver"]
        if receivers:
            page += f"  ·  Receivers online: {sum(1 for x in receivers if x['online'])} of {len(receivers)}"
        self.statusbar.config(text=f"Bluetooth adverts heard: {snap['adverts']:,}  ·  Log: {self.store.path}{page}")


def run_gui(data_dir: Path, demo: bool = False) -> None:
    if demo:
        data_dir = Path(tempfile.mkdtemp(prefix="findmy-gui-demo-"))
    data_dir.mkdir(parents=True, exist_ok=True)
    root = tk.Tk()
    App(root, data_dir, demo=demo)
    root.mainloop()


# ------------------------------------------------------------- receiver window
class ReceiverApp:
    """A receiver at another site, in a window: where to send, and how it's going."""

    def __init__(self, root: tk.Tk, data_dir: Path, post=None, scanner=None):
        from .receiver import Queue, Receiver, ReceiverSettings
        self.root = root
        self.path = Path(data_dir) / "receiver.json"
        self.settings = ReceiverSettings.load(self.path)
        self.queue = Queue(Path(data_dir) / "receiver-queue.db")
        self.messages: collections.deque[str] = collections.deque(maxlen=300)
        kwargs = {"post": post} if post else {}
        self.receiver = Receiver(self.settings, self.queue, log=self._log, **kwargs)
        self.scanner = scanner  # async callable(receiver, stop) replacing Bluetooth (tests)
        self.thread: threading.Thread | None = None
        self.loop = None
        self.stop_event = None
        self.error = ""
        self._shown = 0

        root.title("BeaconSentinel receiver")
        root.geometry("620x460")
        root.minsize(520, 400)
        frm = ttk.Frame(root, padding=12)
        frm.pack(fill="both", expand=True)
        self.headline = ttk.Label(frm, text="Not started", font=("TkDefaultFont", 13, "bold"))
        self.headline.grid(row=0, column=0, columnspan=3, sticky="w")
        self.vars = {}
        fields = (("main", "Main station's web address", "e.g. http://192.168.1.10:8090"),
                  ("site", "This receiver's site name", "e.g. Garage"),
                  ("token", "Receiver key", "from the main station's Settings > Sites"),
                  ("adapter", "Bluetooth adapter (Linux; blank = default)", ""))
        for r, (key, label, hint) in enumerate(fields, start=1):
            ttk.Label(frm, text=label).grid(row=r, column=0, sticky="w", pady=2)
            v = tk.StringVar(value=getattr(self.settings, key))
            ttk.Entry(frm, textvariable=v, width=34, show="•" if key == "token" else "").grid(
                row=r, column=1, sticky="w", padx=(10, 0))
            ttk.Label(frm, text=hint, foreground=GREY).grid(row=r, column=2, sticky="w", padx=(8, 0))
            self.vars[key] = v
        bar = ttk.Frame(frm)
        bar.grid(row=5, column=0, columnspan=3, sticky="w", pady=(8, 8))
        self.start_btn = ttk.Button(bar, text="Save and start", command=self.start)
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(bar, text="Stop", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=6)
        self.status = ttk.Label(frm, text="", foreground=GREY)
        self.status.grid(row=6, column=0, columnspan=3, sticky="w")
        self.msg_text = tk.Text(frm, height=8, wrap="word", state="disabled", relief="flat")
        self.msg_text.grid(row=7, column=0, columnspan=3, sticky="nsew", pady=(8, 0))
        frm.rowconfigure(7, weight=1)
        frm.columnconfigure(2, weight=1)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        if not self.settings.problems():
            root.after(200, self.start)
        root.after(300, self.refresh)

    def _log(self, msg: str) -> None:
        self.messages.append(f"{datetime.now():%H:%M:%S}  {msg}")

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        for key, v in self.vars.items():
            setattr(self.settings, key, v.get().strip())
        if self.settings.main and "://" not in self.settings.main:
            self.settings.main = "http://" + self.settings.main
            self.vars["main"].set(self.settings.main)
        bad = self.settings.problems()
        if bad:
            return messagebox.showerror("Receiver", "Can't start: " + "; ".join(bad) + ".", parent=self.root)
        self.settings.save(self.path)
        self.error = ""
        self.receiver.online = None
        self.thread = threading.Thread(target=self._thread_main, name="receiver", daemon=True)
        self.thread.start()
        self._log(f"Started as {self.settings.site}, sending to {self.settings.main}.")
        self.start_btn.config(state="disabled")
        self.stop_btn.config(state="normal")

    def _thread_main(self):
        from .receiver import run_receiver

        async def main():
            self.loop = asyncio.get_running_loop()
            self.stop_event = asyncio.Event()
            if self.scanner:
                self.receiver.start_sending()
                try:
                    await self.scanner(self.receiver, self.stop_event)
                finally:
                    self.receiver.stop_sending()
            else:
                await run_receiver(self.receiver, self.stop_event)
        try:
            asyncio.run(main())
        except BaseException as e:
            self.error = str(e) if isinstance(e, SystemExit) else f"{type(e).__name__}: {e}"
            self._log(self.error)

    def stop(self):
        if self.loop and self.stop_event:
            try:
                self.loop.call_soon_threadsafe(self.stop_event.set)
            except RuntimeError:
                pass
        if self.thread:
            self.thread.join(20)
        self._log("Stopped.")
        self.start_btn.config(state="normal")
        self.stop_btn.config(state="disabled")

    def on_close(self):
        try:
            self.stop()
        finally:
            self.queue.close()
            self.root.destroy()

    def refresh(self):
        try:
            r = self.receiver
            running = bool(self.thread and self.thread.is_alive())
            if self.error:
                self.headline.config(text="Bluetooth isn't working", foreground=RED)
            elif not running:
                self.headline.config(text="Stopped", foreground=GREY)
                if self.thread:
                    self.start_btn.config(state="normal")
                    self.stop_btn.config(state="disabled")
            elif r.online:
                self.headline.config(text=f"Sending to the main station as {self.settings.site}", foreground=GREEN)
            elif r.online is False:
                self.headline.config(text="Can't reach the main station; saving readings", foreground=AMBER)
            else:
                self.headline.config(text="Connecting…", foreground=GREY)
            last = f"  ·  Last sent {fmt_time(r.last_ok)}" if r.last_ok else ""
            self.status.config(text=f"Find Hub trackers in range: {r.trackers_in_range()}  ·  "
                                    f"Readings sent: {r.sent:,}  ·  Waiting to send: {self.queue.count():,}{last}")
            msgs = list(self.messages)
            new = msgs[self._shown:] if len(msgs) >= self._shown else msgs
            if new:
                self.msg_text.config(state="normal")
                self.msg_text.insert("end", "\n".join(new) + "\n")
                self.msg_text.see("end")
                self.msg_text.config(state="disabled")
            self._shown = len(msgs)
        finally:
            self.root.after(REFRESH_MS, self.refresh)


def run_receiver_gui(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    root = tk.Tk()
    ReceiverApp(root, data_dir)
    root.mainloop()
