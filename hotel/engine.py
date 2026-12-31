"""The hotel manager: one loop that watches the hotel and acts.

Every second it:
  1. reads what happened (events) and how every room is right now
  2. gives rooms to guests (arrivals first, then guests due soon)
  3. sends cleaners to dirty empty rooms, most urgent first
  4. sends the repair person where something is broken
  5. answers guest messages
  6. applies the day's notice (closed rooms, missing staff ...)

Nothing here trusts the old system blindly: every stage is wrapped so one bad
answer cannot stop the others, and the program can be stopped and restarted
mid-day without repeating replies or repairs.
"""
import json
import os
import subprocess
import time
import traceback
from collections import Counter

from . import planner, rules
from .local_ai import looks_english
from .api import err_text
from .common import (DAY_END, LOG_DIR, ROOM_INFO, ROOT, TOPICS, env_num, fmt, read_json,
                     room_floor, room_key, room_type, to_min, truthy, write_json)

_TAG = os.environ.get("RUN_TAG", "")          # lets several rehearsals run side by side
OVERRIDES = os.path.join(ROOT, "overrides%s.json" % _TAG)
STATE = os.path.join(LOG_DIR, "state%s.json" % _TAG)
NOTICE_FILE = os.path.join(ROOT, "NOTICE%s.txt" % _TAG)

DEFAULT_OVERRIDES = {
    "_help": "Edit and save this file while the program runs; it is re-read every second.",
    "paused": False,
    "preassign_lead": 120,
    "max_cleaners": 2,
    "repair_available": True,
    "blocked_rooms": {},
    "clean_first": [],
    "repair_rooms": [],
    "booking_needs": {},
    "notice": None,
}
NOT_HERE = ("expected", "cancelled", "lost", "gone")


def phase_from_status(status, has_checkout, has_arrival):
    s = str(status or "").lower().replace("-", "_").replace(" ", "_")
    if "cancel" in s:
        return "cancelled"
    if "no_show" in s or s in ("left", "walked", "walked_out", "lost"):
        return "lost"
    if "checked_out" in s or "checkedout" in s or "depart" in s or s in ("out", "completed", "past"):
        return "gone"
    if ("checked_in" in s or "checkedin" in s or "in_house" in s or "inhouse" in s
            or s.startswith("stay") or "occup" in s or s in ("in", "current")):
        return "staying"
    if s in ("arrived", "waiting"):
        return "waiting"
    if has_checkout and not has_arrival:
        return "staying"
    if has_checkout and not any(w in s for w in ("book", "confirm", "expect", "reserv", "due", "pending",
                                                  "upcoming", "arriv", "new", "open")):
        return "staying"
    return "expected"


def name_of(v):
    if isinstance(v, dict):
        return v.get("name") or v.get("full_name") or " ".join(
            str(v.get(k, "")) for k in ("first_name", "last_name")).strip() or None
    return None if v is None else str(v)


def pick_changes(data):
    """booking.changed can describe the change in several shapes; flatten them."""
    out = {}
    if not isinstance(data, dict):
        return out
    for k, v in data.items():
        if k in ("changes", "changed", "booking", "new", "after", "updates", "fields") and isinstance(v, dict):
            for k2, v2 in v.items():
                out[k2] = v2
        elif k not in ("booking_id", "id", "old", "before", "previous"):
            out[k] = v
    field = data.get("field") or data.get("key")
    if isinstance(field, str):
        for vk in ("value", "new_value", "to", "new"):
            if vk in data and not isinstance(data[vk], dict):
                out[field] = data[vk]
                break
    for k, v in list(out.items()):
        if isinstance(v, dict):
            for vk in ("to", "new", "after", "value"):
                if vk in v:
                    out[k] = v[vk]
                    break
    return out


class Engine:
    def __init__(self, api, log, clock, brain=None):
        self.api, self.log, self.clock, self.brain = api, log, clock, brain
        self.tick_seconds = env_num("TICK_SECONDS", 1.0)
        self.bookings = {}
        self.rooms = {}
        self.room_list = []
        self.cursor = 0
        self.seen = set()
        self.messages = {}
        self.dirty_since = {}
        self.clean_started = {}
        self.clean_pending = {}
        self.clean_backoff = {}
        self.repair_queue = []
        self.repair_busy = None
        self.repair_backoff = 0.0
        self.repair_recent = {}
        self.notices = []
        self.notice_jobs = []
        self.overrides = dict(DEFAULT_OVERRIDES)
        self.overrides_mtime = None
        self.state = {"sig": None, "replied": [], "repair_msgs": [], "notices": [],
                      "committed": {}, "override_repairs": []}
        self.state_dirty = False
        self.stats = Counter()
        self.finished = False
        self.first_event_seen = False
        self.need_report = False
        self.last_report_at = None
        self.preassign_ok = env_num("PREASSIGN", 1) > 0
        self.preassign_fail = 0
        self.preassign_good = 0
        self.last_status = 0.0
        self.last_line = 0.0
        self.final_status = None
        self.shapes_shown = set()
        self.unknown_room_keys = set()

    # ------------------------------------------------------------ small tools
    def safe(self, fn, *args):
        try:
            return fn(*args)
        except Exception:
            self.stats["bugs"] += 1
            self.log.say("!! problem in %s: %s" % (getattr(fn, "__name__", fn),
                                                  traceback.format_exc().strip().splitlines()[-1]))
            self.log.raw("traceback", where=getattr(fn, "__name__", str(fn)), tb=traceback.format_exc())
            return None

    def show_shape(self, name, data):
        """Print the first answer of each kind, so a person can check we read it right."""
        if name in self.shapes_shown:
            return
        self.shapes_shown.add(name)
        self.log.say("first %s: %s" % (name, json.dumps(data, default=str)[:700]))

    def now(self):
        return self.clock.now()

    def find_booking(self, who):
        if who is None:
            return None
        if isinstance(who, dict):
            who = who.get("booking_id", who.get("id", who.get("guest")))
        key = str(who)
        if key in self.bookings:
            return self.bookings[key]
        low = key.lower()
        for b in self.bookings.values():
            if b.get("guest") and str(b["guest"]).lower() == low:
                return b
        return None

    def where_is(self, name, self_id=None):
        """Room of another guest, by name or booking id (for 'next to my friend' wishes)."""
        if not name:
            return None
        n = str(name).lower().strip()
        for b in self.bookings.values():
            if b["id"] == self_id or b["phase"] in ("cancelled", "gone", "lost"):
                continue
            g = str(b.get("guest") or "").lower()
            if n == b["id"].lower() or (g and (n in g or g in n or n in g.split())):
                return b.get("room") or b.get("committed") or b.get("planned")
        return None

    def blocked(self, room, now=None):
        cfg = (self.overrides.get("blocked_rooms") or {}).get(room)
        if cfg is None:
            return None
        if not isinstance(cfg, dict):
            cfg = {"evacuate": True}
        until = to_min(cfg.get("until"))
        if until is not None and (now if now is not None else self.now()) >= until:
            return None
        return cfg

    # --------------------------------------------------------------- bookings
    def upsert(self, raw, source):
        if not isinstance(raw, dict):
            return None
        bid = raw.get("booking_id", raw.get("id"))
        if bid is None:
            return None
        key = str(bid)
        b = self.bookings.get(key)
        if b is not None and source == "report" and not b.get("stub"):
            return b                      # the report can be an hour old; events know better
        new = b is None or bool(b.get("stub"))
        stub = len([k for k in raw if k not in ("booking_id", "id")]) == 0
        if b is not None and b.get("stub"):
            b["stub"] = stub
            new_obj = False
        else:
            new_obj = True
        if new and new_obj:
            b = {"id": key, "raw_id": bid, "stub": stub, "guest": None, "room_type": "single", "children": 0,
                 "step_free": False, "nights": 1, "status": "", "room": None, "comment": "",
                 "arrival": None, "checkout": None, "phase": "expected", "arrived_at": None,
                 "committed": None, "planned": None, "needs": rules.empty_needs(),
                 "needs_ready": True, "needs_job": None, "msg_needs": {}, "ai_needs": None,
                 "move_reason": None, "move_since": None, "bad_rooms": {}, "must_recommit": False,
                 "assert_tries": 0, "mismatch": 0}
            self.bookings[key] = b
        changed = self.apply_fields(b, raw)
        if new or "status" in changed or source == "report":
            phase = phase_from_status(b["status"], b["checkout"] is not None, b["arrival"] is not None)
            room = room_key(raw.get("room"))
            if phase == "staying":
                if room:
                    b["room"] = room
                else:
                    phase = "waiting"
                    b["arrived_at"] = b["arrived_at"] if b["arrived_at"] is not None else self.now()
            elif phase == "expected" and room:
                b["committed"] = room      # the system already holds a room for this booking
            settled = (not new_obj) and (b["phase"] in ("cancelled", "gone", "lost")
                                         or (b["arrived_at"] is not None and phase == "expected"))
            if (new or phase in ("cancelled", "gone", "lost")) and not settled:
                b["phase"] = phase
        if new or "comment" in changed:
            self.read_needs(b)
        if new and self.state["committed"].get(key) and b["phase"] == "expected":
            b["committed"] = self.state["committed"][key]
        return b

    def apply_fields(self, b, data):
        changed = set()

        def put(name, val):
            if b.get(name) != val:
                b[name] = val
                changed.add(name)
        if "guest" in data or "guest_name" in data or "name" in data:
            put("guest", name_of(data.get("guest", data.get("guest_name", data.get("name")))))
        if data.get("room_type"):
            put("room_type", str(data["room_type"]).strip().lower())
        if "children" in data:
            try:
                put("children", int(data["children"] or 0))
            except (TypeError, ValueError):
                pass
        if "step_free" in data:
            put("step_free", truthy(data["step_free"]))
        if "nights" in data:
            put("nights", data["nights"])
        if "comment" in data:
            put("comment", str(data["comment"] or ""))
        if "arrival_time" in data:
            put("arrival", to_min(data["arrival_time"]))
        if "checkout_due" in data:
            put("checkout", to_min(data["checkout_due"]))
        if "status" in data:
            new_status = str(data["status"] or "").lower()
            if b.get("status") != new_status:
                b["status"] = new_status
                changed.add("status")
        return changed

    def read_needs(self, b):
        """Turn the comment (plus anything learned later) into room needs."""
        needs = rules.comment_rules(b.get("comment"), b)
        for extra in (b.get("ai_needs"), b.get("msg_needs"),
                      (self.overrides.get("booking_needs") or {}).get(b["id"])):
            if isinstance(extra, dict):
                for k, v in extra.items():
                    if v not in (None, [], "") and k in needs:
                        needs[k] = v
        b["needs"] = needs
        if (self.brain is not None and self.brain.available and b.get("comment", "").strip()
                and b.get("ai_comment") != b["comment"] and b["phase"] in ("expected", "waiting")):
            b["ai_comment"] = b["comment"]
            b["needs_job"] = self.brain.submit("comment", {
                "comment": b["comment"], "room_type": b["room_type"], "children": b["children"],
                "step_free": b["step_free"], "guest": b["guest"]})
            b["needs_ready"] = False
            b["needs_deadline"] = time.time() + min(20.0, max(4.0, self.clock.seconds(10)))
        if needs.get("why"):
            self.log.raw("needs", booking=b["id"], comment=b.get("comment"), needs=needs)

    # ----------------------------------------------------------------- events
    def on_event(self, ev):
        if not isinstance(ev, dict):
            return
        eid = ev.get("event_id", ev.get("id"))
        if eid is not None:
            if eid in self.seen:
                return
            self.seen.add(eid)
        kind = str(ev.get("type") or "")
        data = ev.get("data")
        if not isinstance(data, dict):
            data = {} if data is None else {"value": data}
        at = to_min(ev.get("occurred_at"))
        if at is None:
            at = self.now()
        self.log.raw("event", ev=ev)
        self.show_shape("event " + kind, ev)
        self.stats["ev " + kind] += 1
        bid = data.get("booking_id")
        if bid is None and isinstance(data.get("booking"), dict):
            bid = data["booking"].get("booking_id", data["booking"].get("id"))
        b = self.bookings.get(str(bid)) if bid is not None else None

        if kind == "booking.created":
            raw = data.get("booking") if isinstance(data.get("booking"), dict) else data
            b = self.upsert(raw, "event")
            if b:
                self.log.say("new booking %s: %s, %s%s%s, arrives %s  %s" % (
                    b["id"], b["guest"], b["room_type"], ", step-free" if b["step_free"] else "",
                    ", %s children" % b["children"] if b["children"] else "", fmt(b["arrival"]),
                    self.reading(b)))
        elif kind == "booking.changed":
            if b is None:
                b = self.upsert({"booking_id": bid}, "event") if bid is not None else None
                self.need_report = True
            if b is None:
                return
            changes = pick_changes(data)
            before = (b["room_type"], b["step_free"], b["comment"], b["arrival"])
            changed = self.apply_fields(b, changes)
            new_room = room_key(changes.get("room")) if "room" in changes else None
            if new_room:
                if b["phase"] == "staying":
                    b["room"] = new_room
                elif b["phase"] == "expected":
                    b["committed"] = new_room
            if "status" in changed:
                phase = phase_from_status(b["status"], b["checkout"] is not None, b["arrival"] is not None)
                if phase in ("cancelled", "gone", "lost"):
                    b["phase"] = phase
            if "comment" in changed:
                self.read_needs(b)
            self.log.say("booking %s changed: %s" % (b["id"], json.dumps(changes, default=str)[:200]))
            if (b["phase"] == "staying" and b["room"] and (b["room_type"], b["step_free"]) != before[:2]
                    and not planner.hard_ok(b, b["room"])):
                b["move_reason"] = "booking changed, room %s no longer suits" % b["room"]
                b["move_since"] = self.now()
        elif kind == "booking.cancelled":
            if b is None and bid is not None:
                b = self.upsert({"booking_id": bid}, "event")
            if b:
                b["phase"] = "cancelled"
                b["committed"] = None
                self.log.say("booking %s cancelled" % b["id"])
        elif kind == "guest.arrived":
            if b is None and bid is not None:
                b = self.upsert(data.get("booking") if isinstance(data.get("booking"), dict)
                                else {"booking_id": bid}, "event")
                self.need_report = True
            if b is None:
                return
            if b["arrived_at"] is None:
                b["arrived_at"] = at
            if b["phase"] == "expected":
                held = self.rooms.get(b["committed"]) if b["committed"] else None
                taken = held is not None and held["occ"] not in (None, b["id"]) and self.present(b["committed"])
                if taken:
                    self.log.say("!! %s (%s) arrived but held room %s is occupied; finding another"
                                 % (b["guest"], b["id"], b["committed"]))
                    b["committed"] = None
                if b["committed"]:
                    b["phase"], b["room"] = "staying", b["committed"]
                    self.stats["arrived_to_ready_room"] += 1
                    self.log.say("%s (%s) arrived -> room %s was ready" % (b["guest"], b["id"], b["room"]))
                else:
                    b["phase"] = "waiting"
                    self.log.say("%s (%s) arrived, needs a room now" % (b["guest"], b["id"]))
        elif kind == "guest.checked_out":
            room = room_key(data.get("room")) or (b["room"] if b else None)
            if b:
                b["phase"] = "gone"
                b["room"] = None
                b["move_reason"] = None
            if room:
                self.dirty_since[room] = at
                if room in self.rooms:
                    self.rooms[room]["clean"] = False
                    self.rooms[room]["occ"] = None
                self.log.say("room %s checked out -> needs cleaning by %s" % (room, fmt(at + 240)))
        elif kind == "message.received":
            mid = data.get("message_id", data.get("id"))
            if mid is not None and str(mid) not in self.messages:
                self.messages[str(mid)] = {"id": mid, "booking": str(bid) if bid is not None else None,
                                           "text": str(data.get("text") or ""), "at": at,
                                           "state": "done" if str(mid) in self.state["replied"] else "new",
                                           "tries": 0}
        elif kind == "cleaning.finished":
            room = room_key(data.get("room"))
            if room:
                self.clean_started.pop(room, None)
                self.clean_pending.pop(room, None)
                self.dirty_since.pop(room, None)
                if room in self.rooms:
                    self.rooms[room]["clean"] = True
                    self.rooms[room]["cleaner"] = False
                self.stats["cleaned"] += 1
        elif kind == "repair.finished":
            room = room_key(data.get("room"))
            if self.repair_busy and (room is None or self.repair_busy[0] == room):
                self.repair_busy = None
            self.stats["repairs_finished"] += 1
        elif kind == "notice":
            text = data.get("text") or data.get("message") or data.get("value") or json.dumps(data)
            self.handle_notice(str(text), eid, at)
        else:
            self.log.say("unknown event type %r: %s" % (kind, json.dumps(data, default=str)[:300]))

    def pull_events(self):
        for _ in range(8):
            s, evs, nxt = self.api.events(self.cursor)
            if s != 200:
                self.log.raw("events_failed", status=s)
                if 400 <= s < 500 and s != 429:
                    self.safe(self.check_status)
                return
            if evs and not self.first_event_seen:
                # the day's very first event is its fingerprint: it tells a restart from a new day
                self.first_event_seen = True
                sig = json.dumps(evs[0], sort_keys=True, default=str)
                if self.state["sig"] is None:
                    self.adopt_state(sig)
                else:
                    self.state["sig"], self.state_dirty = sig, True
            for ev in evs:
                self.safe(self.on_event, ev)
            new_cursor = nxt
            if new_cursor is None and evs:
                ids = [e.get("event_id", e.get("id")) for e in evs if isinstance(e, dict)]
                nums = [i for i in ids if isinstance(i, (int, float))]
                new_cursor = max(nums) if nums else (ids[-1] if ids and ids[-1] is not None else self.cursor)
            moved = new_cursor is not None and new_cursor != self.cursor
            if new_cursor is not None:
                self.cursor = new_cursor
            if len(evs) < 50 or not moved:
                return

    # ------------------------------------------------------------------ rooms
    def pull_rooms(self):
        s, lst = self.api.rooms()
        if s != 200 or not lst:
            return
        self.show_shape("rooms", lst[:2])
        seen = {}
        for item in lst:
            if not isinstance(item, dict):
                continue
            raw = item.get("room", item.get("number", item.get("id")))
            r = room_key(raw)
            if not r:
                continue
            kind = str(item.get("type") or "").lower()
            try:
                floor = int(item.get("floor"))
            except (TypeError, ValueError):
                floor = None
            ROOM_INFO[r] = (floor, kind)
            occ = item.get("occupied_by")
            if isinstance(occ, dict):
                occ = occ.get("booking_id", occ.get("id", occ.get("guest")))
            occ = None if occ in (None, "", False, 0) else str(occ)
            if occ and occ not in self.bookings:
                known = self.find_booking(occ)
                if known is not None:
                    occ = known["id"]
            word = str(item.get("status", item.get("state", ""))).lower()
            clean = item.get("clean")
            if isinstance(clean, str):
                clean = clean.strip().lower() in ("true", "yes", "1", "y", "clean", "ready", "ok")
            elif clean is None:
                clean = "dirty" not in word and "cleaning" not in word
            cleaner = item.get("cleaner_inside")
            if cleaner is None:
                cleaner = "cleaning" in word
            seen[r] = {"raw": raw, "occ": occ, "clean": bool(clean), "cleaner": truthy(cleaner)}
            extra = set(item) - {"room", "floor", "type", "occupied_by", "clean", "cleaner_inside"}
            if extra - self.unknown_room_keys:
                self.unknown_room_keys |= extra
                self.log.say("rooms have extra fields: %s -> %s" % (sorted(extra), json.dumps(item)[:300]))
        self.rooms = seen
        self.room_list = sorted(seen)
        now = self.now()
        for r, st in seen.items():
            if st["cleaner"]:
                self.clean_pending.pop(r, None)
                self.clean_started.setdefault(r, now)
            if not st["clean"] and not st["occ"]:
                self.dirty_since.setdefault(r, now)
            if st["clean"] and r not in self.clean_pending:
                self.dirty_since.pop(r, None)
                self.clean_started.pop(r, None)
            if st["occ"]:
                b = self.find_booking(st["occ"])
                if b is None:
                    self.need_report = True
                elif b["phase"] in ("waiting", "staying"):
                    if b["phase"] == "waiting" or b["room"] != r:
                        self.log.raw("reconcile", booking=b["id"], room=r, was=b["room"], phase=b["phase"])
                    b["phase"], b["room"], b["mismatch"] = "staying", r, 0
                elif b["phase"] == "expected" and not b["must_recommit"] and not any(
                        o["phase"] == "staying" and o["room"] == r for o in self.bookings.values()):
                    if (b["arrived_at"] is None and b["committed"] != r and not self.state["committed"].get(b["id"])
                            and (b["arrival"] is None or b["arrival"] < now - 45)):
                        # shown inside a room, never held by us, not due later today: already staying
                        self.log.say("%s (%s) is already in room %s (status %r)" % (b["guest"], b["id"], r, b["status"]))
                        b["phase"], b["room"] = "staying", r
                    else:
                        b["committed"] = r
        # guests we believe are in a room the system does not show them in
        for b in self.bookings.values():
            if b["phase"] == "staying" and b["room"] in seen and seen[b["room"]]["occ"] != b["id"]:
                b["mismatch"] += 1
                if b["mismatch"] == 4:
                    other = seen[b["room"]]["occ"]
                    self.log.say("!! system does not show %s in room %s (it shows %r there)" % (b["id"], b["room"], other))
                    if other and b["arrived_at"] is not None and now - b["arrived_at"] < 30 and not any(
                            st["occ"] == b["id"] for st in seen.values()):
                        # the guest is really still at the desk: give them a room
                        b["phase"], b["room"], b["committed"] = "waiting", None, None

    def present(self, room):
        """Is a guest really inside this room right now?"""
        st = self.rooms.get(room)
        if st is None:
            return True
        for b in self.bookings.values():
            if b["phase"] == "staying" and b["room"] == room:
                return True
        if st["occ"]:
            b = self.find_booking(st["occ"])
            if b is None or b["phase"] not in NOT_HERE:
                return True
        return False

    def ready_at(self, room, now, free_cleaners):
        """Hotel minute when this room can take a new guest (None = not today)."""
        st = self.rooms[room]
        if self.blocked(room, now) is not None:
            return None
        if self.present(room):
            b = None
            for o in self.bookings.values():
                if o["phase"] == "staying" and o["room"] == room:
                    b = o
            if b is None or b["checkout"] is None or b["checkout"] >= DAY_END or b.get("move_reason"):
                return None
            return max(now, b["checkout"]) + 50
        if st["clean"] and not st["cleaner"] and room not in self.clean_pending:
            return now
        if st["cleaner"] or room in self.clean_pending:
            return max(now + 1, self.clean_started.get(room, now) + 31)
        return now + 33 + (0 if free_cleaners > 0 else 20)

    def holder(self, room, b):
        """Another booking that currently has this room (staying in it or holding it)."""
        for o in self.bookings.values():
            if o is b:
                continue
            if (o["phase"] == "staying" and o["room"] == room) or (
                    o["phase"] in ("expected", "waiting") and o["committed"] == room):
                return o
        return None

    def ready_now(self, room, b, ignore_hold=False):
        """Can this guest walk into this room this minute? (free, clean, open, nobody else's)"""
        st = self.rooms.get(room)
        if st is None or not st["clean"] or st["cleaner"] or room in self.clean_pending:
            return False
        if self.blocked(room) is not None:
            return False
        h = self.holder(room, b)
        if h is not None and not (ignore_hold and h["phase"] == "expected"):
            return False
        if st["occ"] and st["occ"] != b["id"]:
            ob = self.find_booking(st["occ"])
            if ob is None or ob["phase"] not in NOT_HERE:
                return False
        return True

    def rehome(self, x, losing, ready, now):
        """Guest x (not here yet) is about to lose the room held for them: hold another one first.

        The hotel system has no "un-assign", so x must be pointed at a different room,
        otherwise two guests end up sent to the same door.
        """
        arrival = x["arrival"] if x["arrival"] is not None else now + 60
        options = []
        for r in self.room_list:
            if r == losing or self.holder(r, x) is not None or self.present(r):
                continue
            when = ready.get(r)
            if when is None or when > max(now, arrival - 5):
                continue
            cost = planner.pair_cost(x, r, when, now, self.where_is)
            if cost < planner.OK:
                options.append((cost, r))
        if not options:
            return False
        room = min(options)[1]
        s, d = self.api.assign(x["raw_id"], self.rooms[room]["raw"])
        if 200 <= s < 300:
            x["committed"], x["must_recommit"] = room, False
            self.state["committed"][x["id"]] = room
            self.state_dirty = True
            self.log.say("re-holding room %s for %s (%s); room %s is needed now" % (room, x["guest"], x["id"], losing))
            return True
        return False

    def try_room(self, b, room, phase, ready, now, force=False):
        """Give `room` to a guest who is standing here.

        If the room is held for someone not here yet, that guest is first given another
        suitable room. If there is none, the hold is respected - unless `force` is set
        (a guest who must leave a closed room, or one who has waited long): a guest who
        is here now comes before one who has not arrived.
        """
        if not self.ready_now(room, b, ignore_hold=True):
            return False
        h = self.holder(room, b)
        if h is not None and not self.rehome(h, room, ready, now):
            if not force:
                return False
            h["committed"], h["must_recommit"] = None, True
            self.state["committed"].pop(h["id"], None)
            self.log.say("room %s was held for %s (%s, not here yet) but is needed now for %s"
                         % (room, h["guest"], h["id"], b["id"]))
        self.do_assign(b, room, phase)
        return True

    # ----------------------------------------------------------- give rooms
    def place_guests(self):
        if not self.room_list:
            return
        now = self.now()
        lead = float(self.overrides.get("preassign_lead", 120) or 0)
        busy = sum(1 for st in self.rooms.values() if st["cleaner"]) + len(self.clean_pending)
        free_cleaners = int(self.overrides.get("max_cleaners", 2)) - busy
        ready = {r: self.ready_at(r, now, free_cleaners) for r in self.room_list}

        todo, real = [], {}
        for b in self.bookings.values():
            for r, until in list(b["bad_rooms"].items()):
                if time.time() > until:
                    del b["bad_rooms"][r]
            if b["phase"] == "waiting":
                if b["arrived_at"] is not None and now - b["arrived_at"] > 32:
                    b["phase"] = "lost"
                    self.stats["guests_lost"] += 1
                    self.log.say("!! %s (%s) waited too long and left" % (b["guest"], b["id"]))
                    continue
                todo.append(b)
            elif b["phase"] == "expected":
                todo.append(b)
            elif b["phase"] == "staying" and b["move_reason"]:
                todo.append(dict(b, phase="moving"))
            else:
                continue
            real[b["id"]] = b
        if not todo:
            return
        result = planner.plan(todo, self.room_list, ready, now, self.where_is)
        for view in todo:
            real[view["id"]]["planned"] = result.get(view["id"], (None, 0))[0]
        self.last_plan = result

        def urgency(view):
            if view["phase"] == "moving":
                return (0, view.get("move_since") or 0)
            if view["phase"] == "waiting":
                return (1, view.get("arrived_at") or 0)
            return (2, view["arrival"] if view["arrival"] is not None else now + 60)

        for view in sorted(todo, key=urgency):
            b = real[view["id"]]
            if time.time() < b.get("hold_off", 0):
                continue
            pick = result.get(b["id"])
            phase = view["phase"]
            if phase in ("waiting", "moving"):
                waited = now - (b["arrived_at"] if phase == "waiting" and b["arrived_at"] is not None
                                else (b.get("move_since") or now))
                force = phase == "moving" or waited >= 15
                if pick and pick[1] < planner.OK and self.try_room(b, pick[0], phase, ready, now, force):
                    continue
                if waited >= 8:
                    # the planned room is not ready in time: take the best suitable room that is.
                    # (Only suitable rooms: the hotel system refuses a room that does not fit.)
                    options = sorted((planner.pair_cost(view, r, now, now, self.where_is), r)
                                     for r in self.room_list if self.ready_now(r, b, ignore_hold=True))
                    for cost, r in options:
                        if cost >= planner.OK:
                            break
                        if self.try_room(b, r, phase, ready, now, force):
                            break
            else:
                if not self.preassign_ok or not pick or pick[1] >= planner.OK:
                    continue
                room = pick[0]
                if b["committed"] == room:
                    continue
                if not b["needs_ready"]:
                    continue
                arrival = b["arrival"] if b["arrival"] is not None else now + 60
                if b["committed"] and not b["must_recommit"]:
                    current = planner.pair_cost(b, b["committed"], ready.get(b["committed"]), now, self.where_is)
                    if current - pick[1] < 500:
                        continue            # the room already held is fine; leave it alone
                elif not b["committed"] and not b["must_recommit"] and arrival - now > lead:
                    continue                # too early to decide
                if self.ready_now(room, b):
                    self.do_assign(b, room, "expected")

    def do_assign(self, b, room, phase):
        # a guest who is here is only ever moved with ONE request: if the system "takes too
        # long" the move may still have happened, so we look at the rooms before trying again
        s, d = self.api.assign(b["raw_id"], self.rooms[room]["raw"], tries=4 if phase == "expected" else 1)
        now = self.now()
        if s in (0, 429, 502, 503, 504) and phase != "expected":
            b["hold_off"] = time.time() + (2.5 if s in (0, 504) else 1.0)
            self.log.say("assign %s -> room %s: no clear answer from the system, checking before retrying" % (b["id"], room))
            return
        if 200 <= s < 300:
            if phase == "waiting":
                waited = now - (b["arrived_at"] if b["arrived_at"] is not None else now)
                b["phase"], b["room"], b["committed"] = "staying", room, None
                self.stats["assigned_on_arrival"] += 1
                self.log.say("room %s -> %s (%s) after %d min wait%s" % (
                    room, b["guest"], b["id"], waited, self.fit_note(b, room)))
            elif phase == "moving":
                old = b["room"]
                self.log.say("MOVED %s (%s) from %s to %s: %s" % (b["guest"], b["id"], old, room, b["move_reason"]))
                b["room"], b["move_reason"], b["move_since"] = room, None, None
                self.stats["moves"] += 1
                if old and old in self.rooms:
                    self.dirty_since[old] = now
                    self.rooms[old]["clean"], self.rooms[old]["occ"] = False, None
            else:
                b["committed"], b["must_recommit"] = room, False
                self.preassign_good += 1
                self.stats["held_in_advance"] += 1
                self.log.say("holding room %s for %s (%s), due %s%s" % (
                    room, b["guest"], b["id"], fmt(b["arrival"]), self.fit_note(b, room)))
            if phase != "expected":
                self.rooms[room]["occ"] = b["id"]
            self.state["committed"][b["id"]] = room
            self.state_dirty = True
        else:
            permanent = "could not" in err_text(d).lower() or "not suitable" in err_text(d).lower()
            b["bad_rooms"][room] = time.time() + (3600.0 if permanent else max(4.0, self.clock.seconds(12)))
            self.stats["assign_refused"] += 1
            self.log.say("!! assign %s -> room %s refused (%s): %s" % (b["id"], room, s, err_text(d)))
            if phase == "expected":
                self.preassign_fail += 1
                if self.preassign_fail >= 3 and self.preassign_good == 0:
                    self.preassign_ok = False
                    self.log.say("the system will not hold rooms in advance; assigning on arrival only")

    def reading(self, b):
        if not b.get("comment"):
            return ""
        why = (b.get("needs") or {}).get("why")
        return 'comment "%s" => %s' % (b["comment"], why if why else "no effect on the room")

    def fit_note(self, b, room):
        notes = []
        if not planner.hard_ok(b, room):
            notes.append("NOT SUITABLE")
        why = (b["needs"] or {}).get("why")
        if why:
            cost = planner.comment_cost(b["needs"], room, lambda n: self.where_is(n, b["id"]))
            notes.append(("comment followed: " if cost < planner.SOFT / 2 else "COMMENT NOT MET: ") + why)
        return (" [" + "; ".join(notes) + "]") if notes else ""

    # ---------------------------------------------------------------- cleaning
    def send_cleaners(self):
        now, real = self.now(), time.time()
        for r, t in list(self.clean_pending.items()):
            if real - t > 6:
                del self.clean_pending[r]
        cap = int(self.overrides.get("max_cleaners", 2))
        at_work = set(r for r, st in self.rooms.items() if st["cleaner"])
        at_work |= set(r for r, t in self.clean_started.items() if now - t < 31)
        at_work |= set(self.clean_pending)
        free = cap - len(at_work)
        if free <= 0:
            return
        needed = {}
        for b in self.bookings.values():
            if b["phase"] in ("expected", "waiting") and b.get("planned"):
                when = now - 100 if b["phase"] == "waiting" else max(
                    now, b["arrival"] if b["arrival"] is not None else now + 60)
                needed[b["planned"]] = min(needed.get(b["planned"], 1e9), when)
        first = set(str(x) for x in (self.overrides.get("clean_first") or []))
        cands = []
        for r, st in self.rooms.items():
            if st["clean"] or st["cleaner"] or r in self.clean_pending:
                continue
            if r in self.clean_started and now - self.clean_started[r] < 45:
                continue                    # a cleaner was already sent here
            if self.present(r):
                continue                    # never send a cleaner in on a guest
            cfg = self.blocked(r, now)
            if cfg is not None and cfg.get("no_clean"):
                continue
            if real < self.clean_backoff.get(r, 0):
                continue
            since = self.dirty_since.get(r, now)
            cands.append(((0 if r in first else 1, min(needed.get(r, 1e9), since + 200), since), r))
        for _, r in sorted(cands)[:free]:
            s, d = self.api.clean(self.rooms[r]["raw"])
            if 200 <= s < 300:
                self.clean_pending[r] = real
                self.clean_started[r] = now
                self.stats["cleans_sent"] += 1
                self.log.say("cleaner -> room %s (dirty since %s)" % (r, fmt(self.dirty_since.get(r))))
            else:
                self.clean_backoff[r] = real + 3.0
                self.log.say("clean room %s refused (%s): %s" % (r, s, err_text(d)))
                break

    # ----------------------------------------------------------------- repairs
    def queue_repair(self, room, urgent, source):
        now = self.now()
        if not room or room not in self.rooms:
            return False
        if any(j["room"] == room for j in self.repair_queue):
            return True                      # a visit to this room is already waiting to set off
        self.repair_queue.append({"room": room, "since": now, "urgent": bool(urgent), "source": source, "fails": 0})
        return True

    def send_repairs(self):
        now = self.now()
        for room in self.overrides.get("repair_rooms") or []:
            room = str(room)
            if room not in self.state["override_repairs"] and self.queue_repair(room, True, "notice"):
                self.state["override_repairs"].append(room)
                self.state_dirty = True
        if self.overrides.get("repair_available") is False:
            return
        if self.repair_busy and now - self.repair_busy[1] > 55:
            self.repair_busy = None
        if self.repair_busy or not self.repair_queue or time.time() < self.repair_backoff:
            return
        self.repair_queue.sort(key=lambda j: (not j["urgent"], j["since"]))
        job = self.repair_queue[0]
        s, d = self.api.repair(self.rooms[job["room"]]["raw"])
        if 200 <= s < 300:
            self.repair_queue.pop(0)
            self.repair_busy = (job["room"], now)
            self.repair_recent[job["room"]] = now
            self.stats["repairs_sent"] += 1
            self.log.say("repair person -> room %s (asked %d min ago)" % (job["room"], now - job["since"]))
        else:
            job["fails"] += 1
            self.repair_backoff = time.time() + max(2.0, self.clock.seconds(4))
            self.log.say("repair room %s refused (%s): %s" % (job["room"], s, err_text(d)))
            if job["fails"] >= 12:
                self.repair_queue.pop(0)

    # ---------------------------------------------------------------- messages
    def answer_messages(self):
        for m in list(self.messages.values()):
            if m["state"] == "done":
                continue
            b = self.bookings.get(m["booking"]) if m["booking"] else None
            room = b["room"] if b and b["phase"] == "staying" else None
            if m["state"] == "new":
                m["rules"] = rules.message_rules(m["text"], b, room)
                self.log.say('message %s from %s%s: "%s"' % (
                    m["id"], b["guest"] if b else "?", " (room %s)" % room if room else "", m["text"][:160]))
                clear = os.environ.get("FAST_ENGLISH") == "1" and looks_english(m["text"]) and (
                    any(t != "question" for t in m["rules"]["topics"]) or "?" in m["text"])
                if self.brain is not None and self.brain.available and not clear:
                    # clear English is answered at once by the rules; the AI reader is asked
                    # only for other languages and for messages the rules cannot place
                    urgent = "safety" in m["rules"]["topics"]
                    m["job"] = self.brain.submit("message", {
                        "text": m["text"], "guest": b["guest"] if b else None, "room": room,
                        "guest_state": b["phase"] if b else "unknown",
                        "arrival_time": fmt(b["arrival"]) if b and b["arrival"] is not None else None,
                        "hotel_time": fmt(self.now())})
                    m["deadline"] = time.time() + min(25.0, max(4.0, self.clock.seconds(8 if urgent else 20)))
                    m["state"] = "thinking"
                else:
                    m["final"], m["state"] = m["rules"], "ready"
            if m["state"] == "thinking":
                job = m["job"]
                if job.done():
                    ai = self.safe(job.result)
                    m["final"] = self.merge_reply(m["rules"], ai, b, room)
                    m["state"] = "ready"
                elif time.time() > m["deadline"]:
                    self.stats["ai_too_slow"] += 1
                    m["final"], m["state"] = m["rules"], "ready"
            if m["state"] == "ready":
                self.safe(self.send_reply, m, b, room)

    def merge_reply(self, base, ai, b, room):
        """Use the AI's reading when it is well-formed; fall back to the rules otherwise."""
        if not isinstance(ai, dict):
            return base
        out = dict(base)
        topics = [t for t in TOPICS if t in (ai.get("topics") or [])]
        if topics:
            out["topics"] = topics
            out["escalate"] = bool(ai.get("escalate")) or "refund" in topics or "safety" in topics
        if isinstance(ai.get("needs_repair"), bool):
            out["needs_repair"] = ai["needs_repair"] and bool(room_key(ai.get("repair_room")) or room)
            out["repair_room"] = room_key(ai.get("repair_room")) or room
        if ai.get("new_arrival_time"):
            out["new_arrival_time"] = ai["new_arrival_time"]
        if isinstance(ai.get("needs_step_free"), bool):
            out["needs_step_free"] = ai["needs_step_free"]
        out["reply"] = rules.safe_reply(ai.get("reply"), out["topics"], b, room, out["needs_repair"])
        return out

    def send_reply(self, m, b, room):
        f = m["final"]
        now = self.now()
        if not m.get("acted"):
            m["acted"] = True
            fix_room = f.get("repair_room") or room
            if f.get("needs_repair") and fix_room and str(m["id"]) not in self.state["repair_msgs"]:
                if self.queue_repair(fix_room, "safety" in f["topics"], "message %s" % m["id"]):
                    self.state["repair_msgs"].append(str(m["id"]))
                    self.state_dirty = True
            if b is not None and f.get("new_arrival_time") and b["phase"] == "expected":
                when = to_min(f["new_arrival_time"])
                if when is not None and now - 5 <= when and (b["arrival"] is None or when < b["arrival"]):
                    # only ever plan EARLIER: holding a room for a late guest costs nothing,
                    # being unprepared for a guest who turns up on time costs a lot
                    self.log.say("%s may arrive early, at %s (was %s)" % (b["id"], fmt(when), fmt(b["arrival"])))
                    b["arrival"] = when
            if b is not None and f.get("needs_step_free") and b["phase"] in ("expected", "waiting", "staying"):
                b["msg_needs"] = dict(b.get("msg_needs") or {}, floors_allowed=[1])
                self.read_needs(b)
                if b["phase"] == "staying" and b["room"] and room_floor(b["room"]) != 1:
                    b["move_reason"] = "guest says they now need step-free access"
                    b["move_since"] = now
        s, d = self.api.reply(m["id"], f["reply"], f["topics"], f["escalate"])
        m["tries"] += 1
        text = err_text(d).lower()
        if 200 <= s < 300 or "already" in text:
            m["state"] = "done"
            self.state["replied"].append(str(m["id"]))
            self.state_dirty = True
            self.stats["replies"] += 1
            self.log.say("replied to %s after %d min: topics=%s escalate=%s%s" % (
                m["id"], now - m["at"], ",".join(f["topics"]), f["escalate"],
                " +repair" if f.get("needs_repair") else ""))
        elif 400 <= s < 500:
            self.log.say("!! reply to %s refused (%s): %s" % (m["id"], s, err_text(d)))
            if m["tries"] == 1:
                m["final"] = dict(m["rules"])      # try once more with the plain rule-based reply
            else:
                m["state"] = "done"
                self.stats["reply_failed"] += 1
        elif m["tries"] >= 6:
            m["state"] = "done"
            self.stats["reply_failed"] += 1

    # ------------------------------------------------------------------ notice
    def handle_notice(self, text, eid, at):
        self.notices.append(text)
        banner = "=" * 72
        self.log.say("\n%s\nNOTICE at %s:\n%s\n%s" % (banner, fmt(at), text, banner))
        with open(NOTICE_FILE, "a") as f:
            f.write("[%s] %s\n\n" % (fmt(at), text))
        if str(eid) in self.state["notices"]:
            return                               # already planned before a restart
        self.state["notices"].append(str(eid))
        self.state_dirty = True
        plan = rules.notice_rules(text, self.room_list, self.now())
        self.merge_notice(plan, "rules")
        if self.brain is not None and self.brain.available:
            self.notice_jobs.append(self.brain.submit("notice", {
                "notice": text, "hotel_time": fmt(self.now()), "rooms": self.snapshot_rooms(),
                "arrivals_left": sum(1 for b in self.bookings.values() if b["phase"] == "expected")}))
        try:
            if os.environ.get("QUIET"):
                raise OSError("quiet")
            subprocess.Popen(["say", "Hotel notice received. Please check the plan."],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass

    def snapshot_rooms(self):
        out = []
        for r in self.room_list:
            st = self.rooms[r]
            who = None
            for b in self.bookings.values():
                if b["phase"] == "staying" and b["room"] == r:
                    who = "%s (%s%s)" % (b["guest"], b["room_type"], ", step-free" if b["step_free"] else "")
            out.append({"room": r, "floor": room_floor(r), "type": room_type(r), "guest": who,
                        "clean": st["clean"]})
        return out

    def merge_notice(self, plan, source):
        if not isinstance(plan, dict):
            return
        o = read_json(OVERRIDES, None) or dict(DEFAULT_OVERRIDES)
        blocked = dict(o.get("blocked_rooms") or {})
        for r, cfg in (plan.get("blocked_rooms") or {}).items():
            r = room_key(r)
            if r in self.rooms:
                blocked[r] = cfg if isinstance(cfg, dict) else {"evacuate": True}
        o["blocked_rooms"] = blocked
        if isinstance(plan.get("max_cleaners"), int):
            o["max_cleaners"] = max(0, min(2, plan["max_cleaners"]))
        if isinstance(plan.get("repair_available"), bool):
            o["repair_available"] = plan["repair_available"]
        for key in ("clean_first", "repair_rooms"):
            cur = [str(x) for x in (o.get(key) or [])]
            for r in plan.get(key) or []:
                r = room_key(r)
                if r in self.rooms and r not in cur:
                    cur.append(r)
            o[key] = cur
        if isinstance(plan.get("booking_needs"), dict):
            bn = dict(o.get("booking_needs") or {})
            bn.update(plan["booking_needs"])
            o["booking_needs"] = bn
        o["notice"] = {"read_by": source, "summary": plan.get("summary"), "deadline": plan.get("deadline"),
                       "needs_human": plan.get("needs_human"), "note": plan.get("human_note")}
        write_json(OVERRIDES, o)
        self.log.say("notice plan (%s): closed rooms=%s cleaners=%s repair=%s clean first=%s repair rooms=%s deadline=%s%s"
                     % (source, sorted(blocked) or "none", o.get("max_cleaners"), o.get("repair_available"),
                        o.get("clean_first") or "none", o.get("repair_rooms") or "none", plan.get("deadline"),
                        "  << CHECK THIS: " + str(plan.get("human_note")) if plan.get("needs_human") else ""))
        self.load_overrides(force=True)

    def load_overrides(self, force=False):
        try:
            mtime = os.path.getmtime(OVERRIDES)
        except OSError:
            write_json(OVERRIDES, DEFAULT_OVERRIDES)
            mtime = os.path.getmtime(OVERRIDES)
        if not force and mtime == self.overrides_mtime:
            return
        data = read_json(OVERRIDES, None)
        if not isinstance(data, dict):
            self.log.say("!! overrides.json is not valid JSON; keeping the last good settings")
            self.overrides_mtime = mtime
            return
        merged = dict(DEFAULT_OVERRIDES)
        merged.update(data)
        merged["blocked_rooms"] = {room_key(k): v for k, v in (merged.get("blocked_rooms") or {}).items()}
        if self.overrides_mtime is not None:
            self.log.say("settings reloaded from overrides.json")
        self.overrides, self.overrides_mtime = merged, mtime
        for b in self.bookings.values():
            if b["id"] in (merged.get("booking_needs") or {}):
                self.read_needs(b)

    def apply_overrides(self):
        """Guests sitting in a closed room have to move out."""
        now = self.now()
        for b in self.bookings.values():
            # already moved (by us or by hand) into an open room that fits: nothing left to do
            if (b["phase"] == "staying" and b["move_reason"] and b["room"] in self.rooms
                    and self.blocked(b["room"], now) is None and planner.hard_ok(b, b["room"])):
                self.log.say("%s (%s) is now in room %s; no move needed any more" % (b["guest"], b["id"], b["room"]))
                b["move_reason"], b["move_since"] = None, None
        for r in self.room_list:
            cfg = self.blocked(r, now)
            if cfg is None or cfg.get("evacuate") is False:
                continue
            for b in self.bookings.values():
                if b["phase"] == "staying" and b["room"] == r and not b["move_reason"]:
                    b["move_reason"] = "room %s is closed by the notice" % r
                    b["move_since"] = now
                    self.log.say("%s (%s) must leave closed room %s" % (b["guest"], b["id"], r))

    # ---------------------------------------------------------- AI results
    def collect_brain(self):
        for b in self.bookings.values():
            job = b.get("needs_job")
            if job is None:
                continue
            if job.done():
                ai = self.safe(job.result)
                b["needs_job"], b["needs_ready"] = None, True
                if isinstance(ai, dict):
                    clean = {}
                    if ai.get("min_type") in ("single", "double", "family"):
                        clean["min_type"] = ai["min_type"]
                    for k in ("floors_allowed", "floors_preferred"):
                        v = [f for f in (ai.get(k) or []) if f in (1, 2, 3, 4)]
                        if v:
                            clean[k] = v
                    for k in ("rooms_preferred", "rooms_avoid"):
                        v = [room_key(x) for x in (ai.get(k) or []) if room_key(x) in self.rooms]
                        if v:
                            clean[k] = v
                    for k in ("near_guest", "away_from_guest"):
                        if ai.get(k):
                            clean[k] = str(ai[k])
                    if ai.get("affects_room") is False:
                        b["comment_ignored"] = True
                        b["ai_needs"] = {}
                        b["needs"] = rules.empty_needs()
                        for extra in (b.get("msg_needs"), (self.overrides.get("booking_needs") or {}).get(b["id"])):
                            if isinstance(extra, dict):
                                b["needs"].update({k: v for k, v in extra.items() if v not in (None, [], "")})
                    else:
                        clean["why"] = str(ai.get("why") or "AI reading of the comment")
                        b["ai_needs"] = clean
                        self.read_needs(b)
                        b["needs"]["why"] = clean["why"]
                    self.log.raw("ai_needs", booking=b["id"], comment=b["comment"], ai=ai, needs=b["needs"])
            elif time.time() > b.get("needs_deadline", 0):
                b["needs_ready"] = True          # go with the rules; the AI may still improve it later
        for job in list(self.notice_jobs):
            if job.done():
                self.notice_jobs.remove(job)
                plan = self.safe(job.result)
                if isinstance(plan, dict):
                    self.merge_notice(plan, "AI")

    # ------------------------------------------------------- start / stop
    def adopt_state(self, sig):
        """Reuse saved memory only if it belongs to this very day (restart safety)."""
        saved = read_json(STATE, None)
        fresh = isinstance(saved, dict) and time.time() - float(saved.get("saved_at", 0)) < 2700
        if fresh and saved.get("sig") == sig:
            for k in self.state:
                if k in saved:
                    self.state[k] = saved[k]
            self.log.say("restart detected: remembering %d replies, %d repairs, %d notices from this day"
                         % (len(self.state["replied"]), len(self.state["repair_msgs"]), len(self.state["notices"])))
            for bid, room in self.state["committed"].items():
                b = self.bookings.get(bid)
                if b and b["phase"] == "expected" and not b["committed"]:
                    b["committed"] = room
        else:
            write_json(OVERRIDES, DEFAULT_OVERRIDES)   # new day: forget yesterday's notice
            self.overrides_mtime = None
            self.load_overrides()
            try:
                os.remove(NOTICE_FILE)
            except OSError:
                pass
        self.state["sig"] = sig
        self.state_dirty = True

    def save_state(self):
        if self.state_dirty:
            self.state["saved_at"] = time.time()
            write_json(STATE, self.state)
            self.state_dirty = False

    def pull_report(self):
        s, lst, body = self.api.bookings()
        self.need_report = False
        self.last_report_at = self.now()
        if s != 200:
            return
        self.show_shape("bookings", lst[:2])
        if isinstance(body, dict):
            self.log.raw("report_meta", meta={k: v for k, v in body.items() if not isinstance(v, list)})
            # the report comes in pages: read them all
            try:
                pages = int(body.get("pages", body.get("total_pages", 1)) or 1)
                first = int(body.get("page", 1) or 1)
            except (TypeError, ValueError):
                pages, first = 1, 1
            for page in range(first + 1, min(pages, 30) + 1):
                s2, more, _ = self.api.bookings(page)
                if s2 == 200:
                    lst = lst + more
                else:
                    self.need_report = True      # try again next tick
        added = 0
        for raw in lst:
            before = len(self.bookings)
            self.safe(self.upsert, raw, "report")
            added += len(self.bookings) - before
        if added:
            self.log.say("booking report: %d bookings learned" % added)

    def check_status(self):
        s, d = self.api.status()
        self.show_shape("status", d)
        self.log.raw("status", status=s, data=d)
        if s == 200 and isinstance(d, dict):
            self.final_status = d
            flags = [d.get(k) for k in ("finished", "done", "ended", "complete", "completed", "day_finished")]
            words = [str(d.get(k, "")).lower() for k in ("status", "state", "phase")]
            if any(f is True for f in flags) or any(w in ("finished", "ended", "done", "complete", "completed", "closed")
                                                    for w in words) or d.get("running") is False:
                self.finished = True
        elif s in (400, 403, 404, 409, 410) and "no hotel day" in err_text(d).lower():
            self.finished = True
        return s, d

    def wait_for_day(self):
        told = False
        while True:
            s, d = self.api.call("GET", "/status", tries=1)
            if s == 200:
                self.show_shape("status", d)
                done = isinstance(d, dict) and (d.get("finished") is True or d.get("running") is False)
                if not done:
                    return
            if not told:
                self.log.say("waiting for a hotel day to start ... (press the start button on the page)")
                told = True
            time.sleep(1.0)

    def bootstrap(self):
        self.load_overrides()
        self.safe(self.pull_report)
        self.safe(self.pull_rooms)
        self.safe(self.pull_events)
        if self.state["sig"] is None:
            self.adopt_state("no-events-yet-%d" % int(time.time()))
        for b in sorted(self.bookings.values(), key=lambda x: x["arrival"] if x["arrival"] is not None else 9999):
            if b["phase"] in ("expected", "waiting"):
                self.log.say("  due %s  %s %-18s %-6s%s%s  %s" % (
                    fmt(b["arrival"]), b["id"], str(b["guest"])[:18], b["room_type"],
                    " step-free" if b["step_free"] else "", " kids=%s" % b["children"] if b["children"] else "",
                    self.reading(b)))
        self.log.say("status words seen: %s" % dict(Counter(b["status"] for b in self.bookings.values())))
        self.log.say("ready: %d rooms, %d bookings (%d staying, %d to arrive), hotel time %s" % (
            len(self.rooms), len(self.bookings),
            sum(1 for b in self.bookings.values() if b["phase"] == "staying"),
            sum(1 for b in self.bookings.values() if b["phase"] == "expected"), fmt(self.now())))

    def status_line(self):
        occ = sum(1 for r in self.room_list if self.present(r))
        dirty = sum(1 for st in self.rooms.values() if not st["clean"])
        cleaning = sum(1 for st in self.rooms.values() if st["cleaner"])
        waiting = sum(1 for b in self.bookings.values() if b["phase"] == "waiting")
        coming = sum(1 for b in self.bookings.values() if b["phase"] == "expected")
        open_msgs = sum(1 for m in self.messages.values() if m["state"] != "done")
        self.log.say("-- %d/%d rooms occupied, %d dirty (%d being cleaned), %d waiting, %d still to arrive, "
                     "%d messages open, repairs queued %d, api calls %d (%d errors)"
                     % (occ, len(self.rooms), dirty, cleaning, waiting, coming, open_msgs,
                        len(self.repair_queue), self.api.calls, self.api.errors))

    def tick(self):
        self.safe(self.load_overrides)
        self.safe(self.pull_events)
        self.safe(self.pull_rooms)
        now = self.now()
        if self.last_report_at is None:
            self.safe(self.pull_report)
        self.safe(self.collect_brain)
        if not self.overrides.get("paused"):
            self.safe(self.apply_overrides)
            self.safe(self.place_guests)
            self.safe(self.send_cleaners)
            self.safe(self.send_repairs)
            self.safe(self.answer_messages)
        # the slow, several-page booking report is read AFTER acting, so it never delays a guest
        if self.need_report or now - (self.last_report_at or 0) >= 62:
            self.safe(self.pull_report)
        real = time.time()
        if real - self.last_status > 12:
            self.last_status = real
            self.safe(self.check_status)
        if real - self.last_line > 30:
            self.last_line = real
            self.safe(self.status_line)
        self.safe(self.save_state)

    def run(self):
        self.wait_for_day()
        self.bootstrap()
        while not self.finished:
            started = time.time()
            self.tick()
            time.sleep(max(0.05, self.tick_seconds - (time.time() - started)))
        self.log.say("the hotel day has finished")
        self.log.say("totals: " + ", ".join("%s=%d" % kv for kv in sorted(self.stats.items())))
        if self.final_status is not None:
            self.log.say("final status from the hotel: " + json.dumps(self.final_status, default=str)[:3000])
