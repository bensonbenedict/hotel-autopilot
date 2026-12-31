"""Careful client for the hotel API.

The hotel system is old, so this client is polite: it never goes above the
request limit, waits when told to slow down, and retries when the system
hiccups instead of giving up or hammering it.
"""
import json
import threading
import time
import urllib.error
import urllib.request


class Api:
    def __init__(self, base, key, log, clock, min_gap=0.27):
        self.base = base.rstrip("/")
        self.key = key
        self.log = log
        self.clock = clock
        self.min_gap = min_gap          # 0.27 s between calls = under 4 a second
        self._last = 0.0
        self._lock = threading.Lock()
        self.calls = 0
        self.errors = 0

    def _wait_turn(self):
        with self._lock:
            wait = self._last + self.min_gap - time.time()
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()

    def _once(self, method, path, body, timeout):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers={
            "Authorization": "Bearer " + self.key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, _parse(r.read()), r.headers
        except urllib.error.HTTPError as e:
            return e.code, _parse(e.read()), e.headers
        except Exception as e:  # timeouts, dropped connections
            return 0, {"error": repr(e)}, {}

    def call(self, method, path, body=None, tries=4, timeout=8):
        """Returns (status, data). status 0 means we never got an answer."""
        status, data = 0, None
        maybe_done = False
        for attempt in range(tries):
            self._wait_turn()
            self.calls += 1
            status, data, headers = self._once(method, path, body, timeout)
            if isinstance(data, dict) and "hotel_time" in data:
                self.clock.update(data["hotel_time"])
            if method != "GET":
                self.log.raw("api", method=method, path=path, body=body, status=status, data=data)
            if 200 <= status < 300:
                return status, data
            self.errors += 1
            if method == "POST" and status == 409 and maybe_done:
                # The old system said "took too long" but had in fact done it; asking again
                # now says "already done". That is a success, not a failure.
                self.log.raw("applied_earlier", path=path, body=body, data=data)
                return 200, {"ok": True, "applied_earlier": True, "detail": data}
            if method == "POST" and status in (0, 504):
                maybe_done = True
            if status == 429:
                pause = 1.0
                try:
                    pause = min(float(headers.get("Retry-After", 1)), 5.0)
                except (TypeError, ValueError):
                    pass
                self.log.raw("slow_down", path=path, pause=pause)
                time.sleep(pause)
                continue
            if status == 0 or status >= 500:
                self.log.raw("retry", path=path, status=status, data=data, attempt=attempt)
                time.sleep(0.4 * (2 ** attempt))
                continue
            return status, data     # 4xx: our request was refused, retrying won't help
        return status, data

    # ---- reading
    def status(self):
        return self.call("GET", "/status")

    def rooms(self):
        s, d = self.call("GET", "/rooms")
        return s, _list(d, "rooms")

    def bookings(self, page=None):
        s, d = self.call("GET", "/bookings" if page is None else "/bookings?page=%s" % page)
        return s, _list(d, "bookings"), d

    def events(self, after):
        s, d = self.call("GET", "/events?after=%s" % after)
        nxt = d.get("next") if isinstance(d, dict) else None
        return s, _list(d, "events"), nxt

    # ---- acting
    def assign(self, booking_id, room, tries=4):
        return self.call("POST", "/assign", {"booking_id": booking_id, "room": room}, tries=tries)

    def clean(self, room):
        return self.call("POST", "/clean", {"room": room}, tries=2)

    def repair(self, room):
        return self.call("POST", "/repair", {"room": room}, tries=2)

    def reply(self, message_id, text, topics, escalate):
        return self.call("POST", "/reply", {"message_id": message_id, "text": text,
                                            "topics": list(topics), "escalate": bool(escalate)})


def _parse(raw):
    try:
        return json.loads(raw.decode() or "null")
    except (ValueError, AttributeError):
        return {"error": "not json", "raw": str(raw)[:300]}


def _list(data, key):
    """Find the list in an answer, whether it is bare or wrapped in an object."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        if isinstance(data.get(key), list):
            return data[key]
        for k in ("data", "items", "results"):
            if isinstance(data.get(k), list):
                return data[k]
        for v in data.values():
            if isinstance(v, list):
                return v
    return []


def err_text(data):
    if isinstance(data, dict):
        return str(data.get("error") or data.get("message") or data)[:200]
    return str(data)[:200]
