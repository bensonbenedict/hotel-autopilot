"""Small shared helpers: settings, hotel clock, room facts, logging."""
import json
import os
import re
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_DIR = os.path.join(ROOT, "logs")

TYPE_LEVEL = {"single": 0, "double": 1, "family": 2}
LEVEL_TYPE = {0: "single", 1: "double", 2: "family"}
TOPICS = ["room_problem", "noise", "late_arrival", "early_checkin",
          "refund", "lost_property", "safety", "question"]

DAY_START = 6 * 60
DAY_END = 22 * 60


def load_env():
    """Read KEY=value lines from .env into the environment (no extra packages)."""
    path = os.path.join(ROOT, ".env")
    if not os.path.exists(path):
        return
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def env_num(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


# ---------------------------------------------------------------- hotel time
_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})")
_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_day0 = [None]


def _ordinal(y, m, d):
    import datetime
    try:
        return datetime.date(y, m, d).toordinal()
    except ValueError:
        return None


def to_min(value):
    """Turn any time the API gives ("14:30", ISO text, minutes) into hotel minutes.

    Minutes are counted from midnight of the hotel day. A time dated tomorrow
    comes back as more than 1440, so "checks out tomorrow" sorts after today.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if 0 <= value <= 24:
            return float(value) * 60
        if value < 6000:
            return float(value)
        return None
    text = str(value).strip()
    m = _TIME_RE.search(text)
    low = text.lower().replace(".", "") if not m else text.lower()
    half = re.search(r"(?<![a-z])(a|p)\.?\s?m(?![a-z])", text.lower())
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
    else:
        m2 = (re.search(r"(?<!\d)(\d{1,2})\s?[.h]\s?(\d{2})(?!\d)", text.lower())
              or re.search(r"(?<!\d)(\d{1,2})()\s*(?:a|p)\.?\s?m(?![a-z])", text.lower())
              or re.fullmatch(r"(\d{2})(\d{2})", text))
        if not m2:
            return None
        hour, minute = int(m2.group(1)), int(m2.group(2) or 0)
    if half:                                  # "4:40pm", "3 PM", "12:15 am"
        if half.group(1) == "p" and hour < 12:
            hour += 12
        elif half.group(1) == "a" and hour == 12:
            hour = 0
    if hour > 23 or minute > 59:
        return None
    minutes = hour * 60 + minute
    d = _DATE_RE.search(text)
    if d:
        o = _ordinal(int(d.group(1)), int(d.group(2)), int(d.group(3)))
        if o is not None:
            if _day0[0] is None:
                _day0[0] = o
            minutes += 1440 * (o - _day0[0])
    return float(minutes)


def fmt(minutes):
    if minutes is None:
        return "--:--"
    minutes = int(round(minutes))
    extra = "+%dd" % (minutes // 1440) if minutes >= 1440 else ""
    minutes %= 1440
    return "%02d:%02d%s" % (minutes // 60, minutes % 60, extra)


class Clock:
    """Tracks hotel time and how fast it runs compared with real time."""

    def __init__(self):
        self.hotel = None        # last hotel minute the API told us
        self.real = None         # real time when we heard it
        self.first = None
        self.rate = 1.0 / 0.75   # hotel minutes per real second (practice day guess)

    def update(self, value):
        m = to_min(value)
        if m is None:
            return
        now = time.time()
        if self.hotel is not None and self.hotel - m > 60:
            self.first = self.hotel = self.real = None      # the clock jumped back: a new day began
        if self.first is None:
            self.first = (m, now)
        elif now - self.first[1] > 15 and m > self.first[0]:
            self.rate = (m - self.first[0]) / (now - self.first[1])
        if self.hotel is None or m >= self.hotel:
            self.hotel, self.real = m, now

    def now(self):
        """Best guess of the hotel minute right now."""
        if self.hotel is None:
            return float(DAY_START)
        return self.hotel + min(time.time() - self.real, 5.0) * self.rate

    def seconds(self, hotel_minutes):
        """How many real seconds a number of hotel minutes lasts."""
        return hotel_minutes / max(self.rate, 0.05)


# -------------------------------------------------------------------- rooms
def room_key(value):
    """Room numbers as text ("304"), whatever shape the API used."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, dict):
        value = value.get("room") or value.get("number") or value.get("id")
    text = str(value).strip()
    m = re.search(r"\d{3}", text)
    return m.group(0) if m else (text or None)


ROOM_INFO = {}   # room -> (floor, type) as the hotel system reports it


def room_floor(room):
    info = ROOM_INFO.get(str(room))
    if info and info[0]:
        return info[0]
    try:
        return int(str(room)[0])
    except (ValueError, IndexError):
        return 0


def room_type(room):
    info = ROOM_INFO.get(str(room))
    if info and info[1] in TYPE_LEVEL:
        return info[1]
    last = str(room)[-1:]
    if last in ("1", "2"):
        return "single"
    if last in ("3", "4"):
        return "double"
    return "family"


def type_level(name):
    return TYPE_LEVEL.get(str(name or "").strip().lower(), 0)


def truthy(v):
    if isinstance(v, str):
        return v.strip().lower() in ("true", "yes", "1", "y")
    return bool(v)


# ------------------------------------------------------------------ logging
class Log:
    """Prints short lines for a person and keeps a full machine-readable record."""

    def __init__(self, name="run"):
        os.makedirs(LOG_DIR, exist_ok=True)
        self.path = os.path.join(LOG_DIR, "%s-%s.jsonl" % (name, time.strftime("%Y%m%d-%H%M%S")))
        self._f = open(self.path, "a")
        self._lock = threading.Lock()
        self.clock = None

    def raw(self, kind, **data):
        rec = {"t": round(time.time(), 2), "kind": kind}
        if self.clock is not None:
            rec["hotel"] = fmt(self.clock.now())
        rec.update(data)
        with self._lock:
            self._f.write(json.dumps(rec, default=str) + "\n")
            self._f.flush()

    def say(self, text, **data):
        stamp = fmt(self.clock.now()) if self.clock is not None else "--:--"
        with self._lock:
            sys.stdout.write("[%s] %s\n" % (stamp, text))
            sys.stdout.flush()
        self.raw("say", text=text, **data)


def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2, sort_keys=True)
    os.replace(tmp, path)
