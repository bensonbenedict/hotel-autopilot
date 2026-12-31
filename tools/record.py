#!/usr/bin/env python3
"""Read-only recorder: waits for a hotel day, then saves everything the API says.

It never changes anything in the hotel (GET requests only). Used to learn the
exact shape of the data and to keep a raw copy of a day for later study.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_env():
    path = os.path.join(ROOT, ".env")
    if os.path.exists(path):
        for line in open(path):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def get(path):
    req = urllib.request.Request(
        os.environ["HOTEL_API_BASE"] + path,
        headers={"Authorization": "Bearer " + os.environ["HOTEL_API_KEY"]},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode() or "null"), dict(r.headers)
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        try:
            body = json.loads(body)
        except ValueError:
            pass
        return e.code, body, dict(e.headers)
    except Exception as e:  # network trouble
        return 0, {"error": repr(e)}, {}


def main():
    load_env()
    max_wait = float(sys.argv[1]) if len(sys.argv) > 1 else 2400
    os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
    out_path = os.path.join(ROOT, "logs", "record-%d.jsonl" % int(time.time()))
    out = open(out_path, "a")

    def save(kind, status, body, headers=None):
        rec = {"t": round(time.time(), 2), "kind": kind, "status": status, "body": body}
        if headers:
            rec["headers"] = {k: v for k, v in headers.items()
                              if k.lower().startswith(("x-", "retry"))}
        out.write(json.dumps(rec) + "\n")
        out.flush()

    start = time.time()
    while True:
        s, b, h = get("/status")
        if s == 200:
            save("status", s, b, h)
            break
        if time.time() - start > max_wait:
            print("no day started; giving up")
            return
        time.sleep(3)
    print("day is running; recording to", out_path)

    after = 0
    tick = 0
    while True:
        tick += 1
        s, b, h = get("/events?after=%s" % after)
        save("events", s, b, h)
        if s == 200 and isinstance(b, dict):
            nxt = b.get("next")
            if nxt is not None:
                after = nxt
        if tick % 2 == 0:
            s, b, h = get("/rooms")
            save("rooms", s, b)
        if tick % 12 == 1:
            s, b, h = get("/bookings")
            save("bookings", s, b)
        if tick % 6 == 0:
            s, b, h = get("/status")
            save("status", s, b)
            if s != 200 or (isinstance(b, dict) and any(
                    b.get(k) in (True, "finished", "ended", "done")
                    for k in ("finished", "done", "ended", "status", "state"))):
                print("day looks finished:", b)
                break
        time.sleep(1.5)


if __name__ == "__main__":
    main()
