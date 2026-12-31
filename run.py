#!/usr/bin/env python3
"""Start the hotel autopilot.

    python3 run.py

It waits until a hotel day is running, then runs the hotel until the day ends.
Safe to stop (Ctrl+C) and start again in the middle of a day.
"""
import atexit
import os
import signal
import sys

from hotel.ai import Brain
from hotel.api import Api
from hotel.common import Clock, Log, load_env
from hotel.engine import Engine
from hotel.local_ai import LocalBrain


def only_one_copy():
    """Two autopilots on one hotel would double every action and break the request limit."""
    from hotel.common import LOG_DIR
    os.makedirs(LOG_DIR, exist_ok=True)
    path = os.path.join(LOG_DIR, "autopilot%s.pid" % os.environ.get("RUN_TAG", ""))
    try:
        old = int(open(path).read().strip())
        os.kill(old, 0)                      # raises if that program is gone
        sys.exit("The autopilot is already running (process %d). Stop it first: kill %d" % (old, old))
    except (OSError, ValueError):
        pass
    with open(path, "w") as f:
        f.write(str(os.getpid()))
    atexit.register(lambda: os.path.exists(path) and os.remove(path))


def main():
    load_env()
    key = os.environ.get("HOTEL_API_KEY")
    base = os.environ.get("HOTEL_API_BASE", "https://ai-interview.azzurrohotels.com/api/hotel/v1")
    if not key:
        sys.exit("Put your key in a file called .env:  HOTEL_API_KEY=...")
    only_one_copy()
    signal.signal(signal.SIGTERM, lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    clock = Clock()
    log = Log("run")
    log.clock = clock
    api = Api(base, key, log, clock)
    brain = Brain(log)                       # Claude, if credentials are set up
    if not brain.available:
        local = LocalBrain(log)              # otherwise a model running on this computer
        if local.available:
            brain = local
        else:
            brain.why_off += "; " + local.why_off
    log.say("AI reader: %s" % ("ON (%s)" % brain.model if brain.available
                               else "off (%s) - using built-in rules" % brain.why_off))
    log.say("full record of this run: %s" % log.path)
    engine = Engine(api, log, clock, brain)
    try:
        engine.run()
    except KeyboardInterrupt:
        engine.save_state()
        log.say("stopped by hand; start again with: python3 run.py")


if __name__ == "__main__":
    main()
