"""Push each arrival/departure to another system (an app, an ERP) as JSON.

POSTs to one URL you choose, from a background thread, so a slow or offline
receiver never holds up the scanner.  Failed deliveries are retried a few
times, then dropped (the event is still in the log and in /api/events, so a
receiver can catch up with ?after_id=).

If a secret is set, each request carries
    X-Findmy-Signature: sha256=<hex HMAC-SHA256 of the body with the secret>
so the receiver can check it came from this station.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import queue
import threading
import time
import urllib.error
import urllib.request

from . import __version__


class Webhook:
    def __init__(self, url: str, secret: str = "", log=print, attempts: int = 4, timeout: float = 10.0,
                 backoff: float = 5.0):
        if not url.lower().startswith(("http://", "https://")):
            raise ValueError("the webhook address must start with http:// or https://")
        self.url = url
        self.secret = secret.encode() if secret else b""
        self.log = log
        self.attempts = attempts
        self.timeout = timeout
        self.backoff = backoff
        self.sent = 0
        self.failed = 0
        self.q: queue.Queue = queue.Queue(maxsize=1000)
        threading.Thread(target=self._worker, name="webhook", daemon=True).start()

    def send(self, payload: dict) -> None:
        try:
            self.q.put_nowait(payload)
        except queue.Full:
            self.failed += 1
            self.log("Webhook queue full; dropped an event (it is still in the log).")

    def _post(self, body: bytes) -> None:
        req = urllib.request.Request(self.url, data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("User-Agent", f"findmy-station/{__version__}")
        if self.secret:
            sig = hmac.new(self.secret, body, hashlib.sha256).hexdigest()
            req.add_header("X-Findmy-Signature", f"sha256={sig}")
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            r.read(1024)

    def _worker(self) -> None:
        while True:
            payload = self.q.get()
            body = json.dumps(payload).encode()
            for attempt in range(1, self.attempts + 1):
                try:
                    self._post(body)
                    self.sent += 1
                    break
                except (urllib.error.URLError, OSError, ValueError) as e:
                    if attempt == self.attempts:
                        self.failed += 1
                        self.log(f"Webhook failed after {attempt} tries ({e}); the event is still in the log.")
                    else:
                        time.sleep(self.backoff * attempt)
