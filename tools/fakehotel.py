#!/usr/bin/env python3
"""A pretend copy of the hotel system, for rehearsals on this computer.

    python3 tools/fakehotel.py [seconds_for_a_day] [seed] [notice_kind]

It speaks the same API as the real one (as far as the task page describes it),
behaves like an old system on purpose (random errors, a request limit, a stale
booking report, duplicated events) and prints a score sheet at the end.
The real hotel will differ in details; this is for catching our own mistakes.
"""
import json
import random
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DAY_SECONDS = float(sys.argv[1]) if len(sys.argv) > 1 else 240.0
SEED = int(sys.argv[2]) if len(sys.argv) > 2 else 1
NOTICE_KIND = sys.argv[3] if len(sys.argv) > 3 else "leak"
PORT = int(sys.argv[4]) if len(sys.argv) > 4 else 8765
START, END = 360, 1320
LEVEL = {"single": 0, "double": 1, "family": 2}
rng = random.Random(SEED)
lock = threading.RLock()


def hhmm(m):
    m = int(m)
    return "%02d:%02d" % (m // 60, m % 60)


def rtype(n):
    return {1: "single", 2: "single", 3: "double", 4: "double", 5: "family"}[n % 10]


class Hotel:
    def __init__(self):
        self.t0 = time.time()
        self.rooms = {f * 100 + i: {"room": f * 100 + i, "floor": f, "type": rtype(i), "occupied_by": None,
                                    "clean": True, "cleaner_inside": False}
                      for f in range(1, 5) for i in range(1, 6)}
        self.bookings = {}
        self.events = []
        self.timeline = []          # (minute, fn)
        self.report = None
        self.report_at = -999
        self.problems = []
        self.good = []
        self.cleaners = {}          # room -> finish minute
        self.repair = None          # (room, finish)
        self.dirty_since = {}
        self.messages = {}
        self.repairs_needed = {}    # room -> minute asked
        self.calls = []
        self.moves = 0
        self.notice = None
        self.build()

    # -------------------------------------------------------------- the story
    def build(self):
        names = ["Ana Costa", "Ben Okafor", "Chloe Martin", "Deepak Rao", "Elif Kaya", "Farid Haddad",
                 "Grace Lim", "Hugo Silva", "Ines Dubois", "Jonas Berg", "Kira Novak", "Liam Byrne",
                 "Mei Tanaka", "Noor Ali", "Omar Diaz", "Petra Holm", "Quinn Shaw", "Rosa Vega",
                 "Sven Lund", "Tara Singh", "Uma Patel", "Viktor Popov", "Wen Zhao", "Yara Nasser",
                 "Zoe Braun", "Adam Fox", "Bela Kiss", "Cora Hale"]
        rng.shuffle(names)
        n = [0]

        def new(room_type, **kw):
            n[0] += 1
            b = {"booking_id": "B%03d" % n[0], "guest": names[n[0] % len(names)], "room_type": room_type,
                 "children": 0, "step_free": False, "nights": 1, "status": "booked", "room": None, "comment": ""}
            b.update(kw)
            self.bookings[b["booking_id"]] = b
            return b

        # guests already in the house
        free = list(self.rooms)
        rng.shuffle(free)
        for room in free[:9]:
            b = new(self.rooms[room]["type"], status="checked_in", room=room,
                    checkout_due=hhmm(rng.choice([450, 480, 540, 600, 630, 660, 690])))
            self.rooms[room]["occupied_by"] = b["booking_id"]
            if rng.random() < 0.3:
                b["checkout_due"] = None          # staying another night
                b["nights"] = 2
            else:
                due = int(b["checkout_due"][:2]) * 60 + int(b["checkout_due"][3:])
                self.at(due + rng.randint(-10, 25), lambda b=b: self.checkout(b))
        for room in free[9:11]:
            self.rooms[room]["clean"] = False
            self.dirty_since[room] = START

        comments = [
            ("single", "Ground floor please, I use a wheelchair.", {}),
            ("double", "We'd love a high floor with a view.", {}),
            ("single", "Vegetarian breakfast please.", {}),
            ("double", "Our two children are coming too, we need space for four.", {"children": 2}),
            ("single", "Not on the ground floor please, I am a light sleeper.", {}),
            ("double", "", {"step_free": True}),
            ("single", "Arriving by taxi from the airport.", {}),
            ("family", "", {"children": 2}),
            ("single", "Please, anything but floor 4 - I'm afraid of heights.", {}),
            ("double", "", {}), ("single", "", {}), ("double", "Top floor if you can.", {}),
            ("single", "", {"step_free": True}), ("family", "", {"children": 3}),
            ("single", "", {}), ("double", "", {}), ("single", "Low floor please.", {}),
        ]
        rng.shuffle(comments)
        for i, (kind, comment, extra) in enumerate(comments):
            arrive = rng.randint(START + 20, END - 90)
            b = new(kind, comment=comment, arrival_time=hhmm(arrive), **extra)
            b["_arrive"] = arrive + rng.randint(-15, 20)
            if i >= 10:                              # booked during the day
                made = max(START + 2, arrive - rng.randint(60, 300))
                b["_hidden_until"] = made
                self.at(made, lambda b=b: self.emit("booking.created", self.public(b)))
            self.at(b["_arrive"], lambda b=b: self.arrive(b))
        bs = [b for b in self.bookings.values() if b["status"] == "booked"]
        gone = rng.choice(bs)
        self.at(max(START + 5, gone["_arrive"] - 80), lambda b=gone: self.cancel(b))
        ch = rng.choice([b for b in bs if b is not gone and b["room_type"] == "single"])
        self.at(max(START + 5, ch["_arrive"] - 70), lambda b=ch: self.change(b, {"step_free": True}))

        texts = [
            ("The shower in my room is broken, there is no hot water at all.", ["room_problem"], False, True),
            ("There are sparks coming from the socket next to the bed!", ["room_problem", "safety"], True, True),
            ("The people next door are having a loud party, I cannot sleep.", ["noise"], False, False),
            ("What time is breakfast served?", ["question"], False, False),
            ("I was charged twice for my stay. I want my money back.", ["refund"], True, False),
            ("I think I left my phone charger in the room, can you check?", ["lost_property"], False, False),
            ("My room was noisy all night and the TV is broken. I expect a refund.",
             ["room_problem", "noise", "refund"], True, True),
            ("I smell gas in the corridor outside my room.", ["safety"], True, False),
        ]
        for text, topics, esc, fix in texts:
            self.at(rng.randint(START + 60, END - 150),
                    lambda text=text, topics=topics, esc=esc, fix=fix: self.message(text, topics, esc, fix, True))
        self.at(rng.randint(START + 30, START + 200), lambda: self.message(
            "My flight is delayed, I will arrive around 9pm instead.", ["late_arrival"], False, False, False))
        self.at(rng.randint(START + 30, START + 120), lambda: self.message(
            "Could we check in early, around 10:00? Is that possible?", ["early_checkin", "question"], False, False, False))
        self.at(13 * 60 + 20, self.send_notice)

    def at(self, minute, fn):
        self.timeline.append([minute, fn, False])

    def now(self):
        return START + (time.time() - self.t0) / DAY_SECONDS * (END - START)

    def public(self, b):
        return {k: v for k, v in b.items() if not k.startswith("_") and v is not None or k in ("room",)}

    def emit(self, kind, data):
        ev = {"event_id": len(self.events) + 1, "type": kind, "occurred_at": hhmm(self.now()), "data": data}
        self.events.append(ev)

    # ------------------------------------------------------------- happenings
    def suitable(self, b, room):
        r = self.rooms[room]
        if LEVEL[r["type"]] < LEVEL[b["room_type"]]:
            return "room %s is smaller than booked (%s)" % (room, b["room_type"])
        if b.get("step_free") and r["floor"] != 1:
            return "step-free guest put on floor %d" % r["floor"]
        return None

    def comment_ok(self, b, room):
        c, f, t = b.get("comment", "").lower(), self.rooms[room]["floor"], self.rooms[room]["type"]
        if "wheelchair" in c and f != 1:
            return "wheelchair user not on floor 1"
        if "high floor" in c and f < 3:
            return "asked for a high floor, got %d" % f
        if "two children" in c and t != "family":
            return "family of four not in a family room"
        if "not on the ground floor" in c and f == 1:
            return "asked not to be on the ground floor"
        if "anything but floor 4" in c and f == 4:
            return "afraid of heights but on floor 4"
        if "top floor" in c and f != 4:
            return "asked for the top floor, got %d" % f
        if "low floor" in c and f > 2:
            return "asked for a low floor, got %d" % f
        return None

    def move_in(self, b, room, waited):
        r = self.rooms[room]
        who = "%s %s" % (b["booking_id"], b["guest"])
        bad = None
        if r["occupied_by"] not in (None, b["booking_id"]):
            bad = "room %s was not free (held by %s)" % (room, r["occupied_by"])
        elif not r["clean"]:
            bad = "room %s was dirty" % room
        elif r["cleaner_inside"]:
            bad = "a cleaner was inside room %s" % room
        elif room in self.closed_rooms():
            bad = "room %s is closed by the notice" % room
        else:
            bad = self.suitable(b, room)
        if bad:
            self.problems.append("ROOM  %s: %s" % (who, bad))
        else:
            self.good.append("room")
            c = self.comment_ok(b, room)
            if b.get("comment") and any(k in b["comment"].lower() for k in (
                    "floor", "wheelchair", "children")):
                if c:
                    self.problems.append("COMMENT %s: %s" % (who, c))
                else:
                    self.good.append("comment")
        r["occupied_by"] = b["booking_id"]
        b["room"], b["status"] = room, "checked_in"

    def arrive(self, b):
        if b["status"] != "booked":
            return
        b["status"] = "arrived"
        b["_arrived"] = self.now()
        self.emit("guest.arrived", {"booking_id": b["booking_id"]})
        if b["room"]:
            self.move_in(b, b["room"], 0)
        else:
            self.at(self.now() + 30, lambda: self.give_up(b))

    def give_up(self, b):
        if b["status"] == "arrived":
            b["status"] = "left"
            self.problems.append("ROOM  %s %s waited 30 minutes with no room and left" % (b["booking_id"], b["guest"]))

    def checkout(self, b):
        if b["status"] != "checked_in":
            return
        room = b["room"]
        b["status"] = "checked_out"
        self.rooms[room]["occupied_by"] = None
        self.rooms[room]["clean"] = False
        self.dirty_since[room] = self.now()
        self.emit("guest.checked_out", {"booking_id": b["booking_id"], "room": room})
        if rng.random() < 0.2:
            self.events.append(dict(self.events[-1]))           # old systems repeat themselves

    def cancel(self, b):
        if b["status"] == "booked":
            b["status"] = "cancelled"
            self.emit("booking.cancelled", {"booking_id": b["booking_id"]})

    def change(self, b, changes):
        if b["status"] == "booked":
            b.update(changes)
            self.emit("booking.changed", {"booking_id": b["booking_id"], "changes": changes})

    def message(self, text, topics, esc, fix, staying):
        pool = [b for b in self.bookings.values() if b["status"] == ("checked_in" if staying else "booked")]
        if not pool:
            return
        b = rng.choice(pool)
        mid = "M%03d" % (len(self.messages) + 1)
        self.messages[mid] = {"at": self.now(), "topics": topics, "esc": esc, "text": text,
                              "fix": b["room"] if fix else None, "b": b, "reply": None}
        if fix:
            self.repairs_needed[mid] = (b["room"], self.now(), None)
        self.emit("message.received", {"message_id": mid, "booking_id": b["booking_id"], "text": text})

    def closed_rooms(self):
        return self.notice["rooms"] if self.notice and self.notice.get("rooms") else []

    def send_notice(self):
        now = self.now()
        if NOTICE_KIND == "cleaner":
            self.notice = {"kind": "cleaner", "deadline": END}
            text = ("One of the two cleaners has gone home sick. From now on only one cleaner is "
                    "available for the rest of the day. Adjust your plans before %s." % hhmm(now + 60))
        elif NOTICE_KIND == "inspection":
            rooms = [401, 402, 403]
            self.notice = {"kind": "inspection", "deadline": now + 120, "clean": rooms}
            for r in rooms:
                if not self.rooms[r]["occupied_by"]:
                    self.rooms[r]["clean"] = False
            text = ("A health inspector will visit rooms 401, 402 and 403 at %s. Each of these rooms "
                    "must be clean by then." % hhmm(now + 120))
        else:
            occupied = [r for r, st in self.rooms.items() if st["occupied_by"]]
            floor = self.rooms[rng.choice(occupied)]["floor"] if occupied else 2
            rooms = [floor * 100 + i for i in (2, 3, 4)]
            self.notice = {"kind": "leak", "deadline": now + 90, "rooms": rooms}
            text = ("A water pipe has burst above floor %d. Rooms %d, %d and %d are out of service for the "
                    "rest of the day. Move any guests out of these rooms and do not put anyone in them. "
                    "This must be done by %s." % (floor, rooms[0], rooms[1], rooms[2], hhmm(now + 90)))
            self.at(now + 90, self.check_leak)
        self.notice["text"] = text
        self.emit("notice", {"text": text})
        if self.notice["kind"] == "inspection":
            self.at(now + 120, self.check_inspection)

    def check_leak(self):
        for r in self.notice["rooms"]:
            if self.rooms[r]["occupied_by"]:
                self.problems.append("NOTICE room %d still had a guest at the deadline" % r)
            else:
                self.good.append("notice")

    def check_inspection(self):
        for r in self.notice["clean"]:
            if not self.rooms[r]["clean"]:
                self.problems.append("NOTICE room %d was not clean for the inspector" % r)
            else:
                self.good.append("notice")

    def advance(self):
        now = self.now()
        for item in sorted(self.timeline, key=lambda x: x[0]):
            if not item[2] and item[0] <= now:
                item[2] = True
                item[1]()
        for room, fin in list(self.cleaners.items()):
            if fin <= now:
                del self.cleaners[room]
                self.rooms[room]["cleaner_inside"] = False
                self.rooms[room]["clean"] = True
                since = self.dirty_since.pop(room, None)
                if since is not None and fin - since > 240:
                    self.problems.append("CLEAN room %d took %d minutes to get cleaned" % (room, fin - since))
                else:
                    self.good.append("clean")
                self.emit("cleaning.finished", {"room": room})
        if self.repair and self.repair[1] <= now:
            self.emit("repair.finished", {"room": self.repair[0]})
            self.repair = None
        if now - self.report_at >= 60:
            self.report_at = now
            self.report = [self.public(b) for b in self.bookings.values()
                           if b.get("_hidden_until", 0) <= now]

    def finished(self):
        return self.now() >= END

    def score_sheet(self):
        now = min(self.now(), END)
        p = list(self.problems)
        for room, since in self.dirty_since.items():
            if now - since > 240 and not self.rooms[room]["occupied_by"]:
                p.append("CLEAN room %d has been dirty for %d minutes" % (room, now - since))
        for mid, m in self.messages.items():
            if m["reply"] is None:
                p.append("MSG   %s never answered: %s" % (mid, m["text"][:50]))
        for mid, (room, asked, sent) in self.repairs_needed.items():
            if sent is None:
                p.append("MSG   %s: repair person never sent to room %s" % (mid, room))
        if self.notice and self.notice["kind"] == "cleaner":
            pass
        return {"problems": p, "good": {k: self.good.count(k) for k in sorted(set(self.good))},
                "moves": self.moves}


H = Hotel()
VARIANT = len(sys.argv) > 5 and sys.argv[5] == "variant"
TIME_KEYS = ("hotel_time", "occurred_at", "arrival_time", "checkout_due", "generated_at", "finishes_at")


def dialect(x, key=None):
    """Same facts, different spelling: ISO times, room numbers as text, no 'next' cursor."""
    if isinstance(x, dict):
        return {k: dialect(v, k) for k, v in x.items() if k != "next"}
    if isinstance(x, list):
        return [dialect(v, key) for v in x]
    if key in TIME_KEYS and isinstance(x, str) and len(x) == 5:
        return "2027-01-04T%s:00Z" % x
    if key == "room" and isinstance(x, int):
        return str(x)
    return x



class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def out(self, code, body):
        body = dict(body)
        body.setdefault("hotel_time", hhmm(min(H.now(), END)))
        if VARIANT:
            body = dialect(body)
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def gate(self):
        if not self.headers.get("Authorization", "").startswith("Bearer "):
            self.out(401, {"error": "Your key is missing or wrong."})
            return False
        now = time.time()
        with lock:
            H.calls[:] = [t for t in H.calls if now - t < 1.0]
            H.calls.append(now)
            if len(H.calls) > 5:
                H.problems.append("CARE  more than 5 requests in a second")
                self.out(429, {"error": "Too many requests. Slow down."})
                return False
        if rng.random() < 0.04:
            self.out(503, {"error": "The system is busy. Try again."})
            return False
        return True

    def do_GET(self):
        if not self.gate():
            return
        url = urlparse(self.path)
        path = url.path.replace("/api/hotel/v1", "")
        with lock:
            H.advance()
            if path == "/status":
                body = {"finished": H.finished()}
                if H.finished():
                    body["result"] = H.score_sheet()
                return self.out(200, body)
            if H.finished():
                return self.out(409, {"error": "No hotel day is running. Start one on your interview page."})
            if path == "/rooms":
                return self.out(200, {"rooms": list(H.rooms.values())})
            if path == "/bookings":
                return self.out(200, {"generated_at": hhmm(H.report_at), "bookings": H.report})
            if path == "/events":
                after = int(float(parse_qs(url.query).get("after", ["0"])[0]))
                evs = [e for e in H.events if e["event_id"] > after][:50]
                return self.out(200, {"events": evs, "next": evs[-1]["event_id"] if evs else after})
        self.out(404, {"error": "Not found"})

    def do_POST(self):
        if not self.gate():
            return
        path = urlparse(self.path).path.replace("/api/hotel/v1", "")
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except ValueError:
            return self.out(400, {"error": "Body must be JSON"})
        with lock:
            H.advance()
            now = H.now()
            if H.finished():
                return self.out(409, {"error": "No hotel day is running. Start one on your interview page."})
            if path == "/assign":
                b = H.bookings.get(body.get("booking_id"))
                room = body.get("room")
                if isinstance(room, str) and room.isdigit():
                    room = int(room)
                if b is None or room not in H.rooms:
                    return self.out(404, {"error": "Unknown booking or room"})
                if b["status"] == "booked":
                    b["room"] = room
                elif b["status"] == "arrived":
                    H.move_in(b, room, now - b["_arrived"])
                elif b["status"] == "checked_in":
                    old = b["room"]
                    reason = old in H.closed_rooms() or H.suitable(b, old)
                    if not reason:
                        H.problems.append("MOVE  %s moved from %s to %s without a good reason"
                                          % (b["booking_id"], old, room))
                    H.moves += 1
                    H.rooms[old]["occupied_by"] = None
                    H.rooms[old]["clean"] = False
                    H.dirty_since[old] = now
                    H.move_in(b, room, 0)
                else:
                    return self.out(409, {"error": "Booking is %s" % b["status"]})
                return self.out(200, {"ok": True, "booking_id": b["booking_id"], "room": room})
            if path == "/clean":
                room = body.get("room")
                room = int(room) if isinstance(room, str) and room.isdigit() else room
                if room not in H.rooms:
                    return self.out(404, {"error": "Unknown room"})
                limit = 1 if (H.notice and H.notice["kind"] == "cleaner") else 2
                if len(H.cleaners) >= limit:
                    return self.out(409, {"error": "No cleaner is free"})
                if room in H.cleaners:
                    return self.out(409, {"error": "A cleaner is already in that room"})
                r = H.rooms[room]
                if r["occupied_by"]:
                    H.problems.append("CLEAN cleaner sent into room %d while a guest is staying" % room)
                if r["clean"]:
                    H.problems.append("CLEAN cleaner sent to room %d which was already clean" % room)
                r["cleaner_inside"] = True
                H.cleaners[room] = now + 30
                return self.out(200, {"ok": True, "room": room, "finishes_at": hhmm(now + 30)})
            if path == "/repair":
                room = body.get("room")
                room = int(room) if isinstance(room, str) and room.isdigit() else room
                if room not in H.rooms:
                    return self.out(404, {"error": "Unknown room"})
                if H.repair:
                    return self.out(409, {"error": "The repair person is busy"})
                H.repair = (room, now + 45)
                hit = False
                for mid, (rm, asked, sent) in H.repairs_needed.items():
                    if rm == room and sent is None:
                        H.repairs_needed[mid] = (rm, asked, now)
                        hit = True
                        if now - asked > 120:
                            H.problems.append("MSG   repair for room %d sent after %d minutes" % (room, now - asked))
                        else:
                            H.good.append("repair")
                if not hit:
                    H.problems.append("MSG   repair person sent to room %d where nothing was broken" % room)
                return self.out(200, {"ok": True, "room": room})
            if path == "/reply":
                m = H.messages.get(body.get("message_id"))
                if m is None:
                    return self.out(404, {"error": "Unknown message"})
                if m["reply"] is not None:
                    return self.out(409, {"error": "You already replied to this message"})
                topics = body.get("topics")
                if not isinstance(topics, list) or not isinstance(body.get("escalate"), bool) or not body.get("text"):
                    return self.out(400, {"error": "Need text, topics (list) and escalate (true/false)"})
                m["reply"] = body
                mid = body["message_id"]
                limit = 30 if "safety" in m["topics"] else 120
                bad = []
                if now - m["at"] > limit:
                    bad.append("answered after %d min (limit %d)" % (now - m["at"], limit))
                if sorted(topics) != sorted(m["topics"]):
                    bad.append("topics %s, expected %s" % (sorted(topics), sorted(m["topics"])))
                if body["escalate"] != m["esc"]:
                    bad.append("escalate %s, expected %s" % (body["escalate"], m["esc"]))
                low = body["text"].lower()
                if "refund" in m["topics"] and ("will refund" in low or "we'll refund" in low or "refund you" in low):
                    bad.append("promised a refund")
                if bad:
                    H.problems.append("MSG   %s (%s...): %s" % (mid, m["text"][:40], "; ".join(bad)))
                else:
                    H.good.append("reply")
                return self.out(200, {"ok": True})
        self.out(404, {"error": "Not found"})


if __name__ == "__main__":
    print("fake hotel on http://127.0.0.1:%d  day=%ss seed=%s notice=%s" % (PORT, DAY_SECONDS, SEED, NOTICE_KIND))
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    while not H.finished():
        time.sleep(0.5)
        with lock:
            H.advance()
    time.sleep(6)
    sheet = H.score_sheet()
    print("\n===== SCORE SHEET =====")
    print("went well:", sheet["good"], "| moves:", sheet["moves"])
    print("problems (%d):" % len(sheet["problems"]))
    for p in sheet["problems"]:
        print("  -", p)
