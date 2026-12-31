#!/usr/bin/env python3
"""Steer the hotel by hand while the autopilot is running.

Look:
    python3 ctl.py status | rooms | bookings | events [after]
    python3 ctl.py show                      # the autopilot's current settings

Change the autopilot's settings (it re-reads them every second):
    python3 ctl.py close 203 204             # rooms out of use; guests inside get moved out
    python3 ctl.py close 203 --keep-guests   # no new guests, but do not move who is inside
    python3 ctl.py open 203                  # room usable again
    python3 ctl.py cleaners 1                # only one cleaner available
    python3 ctl.py repair-off | repair-on    # repair person away / back
    python3 ctl.py clean-first 401 402       # clean these before anything else
    python3 ctl.py fix 301                   # send the repair person to a room
    python3 ctl.py need B017 floors=1        # this booking must be on floor 1
    python3 ctl.py need B017 type=family floors=3,4 rooms=305 avoid=301
    python3 ctl.py pause | resume            # autopilot stops acting / carries on

Call the hotel API directly:
    python3 ctl.py assign B017 204
    python3 ctl.py clean 204
    python3 ctl.py repair 204
    python3 ctl.py reply M012 "text of the reply" question,noise [escalate]
"""
import json
import os
import sys

from hotel.api import Api
from hotel.common import ROOT, Clock, Log, load_env, read_json, write_json
from hotel.engine import DEFAULT_OVERRIDES, OVERRIDES


class Quiet(Log):
    def __init__(self):
        self.clock = None

    def raw(self, *a, **k):
        pass

    def say(self, text, **k):
        print(text)


def settings():
    data = read_json(OVERRIDES, None)
    merged = dict(DEFAULT_OVERRIDES)
    if isinstance(data, dict):
        merged.update(data)
    return merged


def save(data):
    write_json(OVERRIDES, data)
    print("saved. The autopilot picks this up within a second.")
    print(json.dumps({k: v for k, v in data.items() if k != "_help"}, indent=2))


def num(text):
    return int(text) if str(text).isdigit() else text


def main():
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help", "help"):
        print(__doc__)
        return
    cmd, rest = args[0], args[1:]
    load_env()

    if cmd == "show":
        print(json.dumps(settings(), indent=2))
        return
    if cmd in ("close", "open", "cleaners", "repair-off", "repair-on", "clean-first", "fix", "need",
               "pause", "resume"):
        s = settings()
        if cmd == "close":
            keep = "--keep-guests" in rest
            for r in [x for x in rest if not x.startswith("--")]:
                s["blocked_rooms"][str(r)] = {"evacuate": not keep, "no_clean": False, "until": None}
        elif cmd == "open":
            for r in rest:
                s["blocked_rooms"].pop(str(r), None)
        elif cmd == "cleaners":
            s["max_cleaners"] = int(rest[0])
        elif cmd in ("repair-off", "repair-on"):
            s["repair_available"] = cmd == "repair-on"
        elif cmd == "clean-first":
            s["clean_first"] = sorted(set(s.get("clean_first") or []) | set(str(r) for r in rest))
        elif cmd == "fix":
            s["repair_rooms"] = sorted(set(s.get("repair_rooms") or []) | set(str(r) for r in rest))
        elif cmd == "need":
            need = dict((s.get("booking_needs") or {}).get(rest[0], {}))
            for pair in rest[1:]:
                k, v = pair.split("=", 1)
                if k == "floors":
                    need["floors_allowed"] = [int(x) for x in v.split(",")]
                elif k == "type":
                    need["min_type"] = v
                elif k == "rooms":
                    need["rooms_preferred"] = v.split(",")
                elif k == "avoid":
                    need["rooms_avoid"] = v.split(",")
            need["why"] = "set by hand"
            s.setdefault("booking_needs", {})[rest[0]] = need
        elif cmd in ("pause", "resume"):
            s["paused"] = cmd == "pause"
        return save(s)

    api = Api(os.environ.get("HOTEL_API_BASE", ""), os.environ.get("HOTEL_API_KEY", ""), Quiet(), Clock())
    if cmd == "status":
        out = api.status()
    elif cmd == "rooms":
        s, rooms = api.rooms()
        for r in rooms:
            print("%s  floor %s  %-6s  %-5s %s%s" % (
                r.get("room"), r.get("floor"), r.get("type"), "clean" if r.get("clean") else "DIRTY",
                "guest " + str(r.get("occupied_by")) if r.get("occupied_by") else "empty",
                "  (cleaner inside)" if r.get("cleaner_inside") else ""))
        return
    elif cmd == "bookings":
        out = api.call("GET", "/bookings")
    elif cmd == "events":
        out = api.call("GET", "/events?after=%s" % (rest[0] if rest else 0))
    elif cmd == "assign":
        out = api.assign(num(rest[0]), num(rest[1]))
    elif cmd == "clean":
        out = api.clean(num(rest[0]))
    elif cmd == "repair":
        out = api.repair(num(rest[0]))
    elif cmd == "reply":
        out = api.reply(num(rest[0]), rest[1], rest[2].split(","), len(rest) > 3 and rest[3].startswith("esc"))
    else:
        print(__doc__)
        return
    print(out[0])
    print(json.dumps(out[1], indent=2)[:6000])


if __name__ == "__main__":
    main()
