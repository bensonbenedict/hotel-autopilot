"""Chooses rooms.

Every tick we look at ALL guests still to arrive (plus anyone who must move)
and ALL rooms together, and find the cheapest overall match. That way a guest
arriving now never takes the only ground-floor room a wheelchair user needs
two hours later.

"Cost" is a score of how bad a pairing is:
  - impossible pairings (room too small, step-free guest upstairs) cost a fortune
  - ignoring the guest's comment costs a lot
  - a room that will not be ready in time costs a lot
  - wasting a big room or a ground-floor room costs a little
"""
from .common import room_floor, room_type, type_level

HARD = 100000.0      # room does not suit the guest at all
OK = 50000.0         # any pairing cheaper than this is acceptable
LATE = 400000.0      # room cannot be ready before the guest gives up
UNSERVED = 1000000.0  # no room
SOFT = 3000.0        # goes against what the guest wrote


def solve(cost):
    """Hungarian method: cheapest one-to-one match. cost[i][j], rows <= columns."""
    n = len(cost)
    if n == 0:
        return []
    m = len(cost[0])
    inf = float("inf")
    u = [0.0] * (n + 1)
    v = [0.0] * (m + 1)
    p = [0] * (m + 1)
    way = [0] * (m + 1)
    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [inf] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = inf
            j1 = 0
            for j in range(1, m + 1):
                if not used[j]:
                    cur = cost[i0 - 1][j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break
    out = [-1] * n
    for j in range(1, m + 1):
        if p[j]:
            out[p[j] - 1] = j - 1
    return out


def hard_ok(booking, room):
    """The two fixed hotel rules: never a smaller room, step-free guests on floor 1."""
    if type_level(room_type(room)) < type_level(booking.get("room_type")):
        return False
    if booking.get("step_free") and room_floor(room) != 1:
        return False
    return True


def comment_cost(needs, room, where_is):
    """How much a room goes against what the guest wrote. 0 = follows it fully."""
    if not needs:
        return 0.0
    cost = 0.0
    floor = room_floor(room)
    if needs.get("min_type") and type_level(room_type(room)) < type_level(needs["min_type"]):
        cost += SOFT
    allowed = needs.get("floors_allowed")
    if allowed and floor not in allowed:
        cost += SOFT
    pref = needs.get("floors_preferred")
    if pref:
        cost += 25.0 * (pref.index(floor) if floor in pref else len(pref))
    if room in (needs.get("rooms_avoid") or []):
        cost += SOFT
    wanted = needs.get("rooms_preferred") or []
    if wanted and room not in wanted:
        cost += SOFT / 2
    near = where_is(needs.get("near_guest"))
    if near:
        if room_floor(near) != floor:
            cost += SOFT / 2
        elif abs(int(near) - int(room)) != 1:
            cost += 200.0
    away = where_is(needs.get("away_from_guest"))
    if away:
        if room_floor(away) == floor:
            cost += SOFT / 2
            if abs(int(away) - int(room)) == 1:
                cost += SOFT / 2
    return cost


def pair_cost(booking, room, ready_at, now, where_is, floor1_demand=0):
    """Total badness of putting this booking in this room."""
    if ready_at is None:
        return UNSERVED - 1
    cost = 0.0
    if not hard_ok(booking, room):
        cost += HARD
    if room in (booking.get("bad_rooms") or {}):
        cost += 2 * HARD                    # the hotel system refused this pairing a moment ago
    needs = booking.get("needs") or {}
    cost += comment_cost(needs, room, lambda name: where_is(name, booking["id"]))

    # will the room be ready when the guest is standing at the desk?
    if booking["phase"] in ("waiting", "moving"):
        start = booking.get("arrived_at") if booking["phase"] == "waiting" else now
        start = now if start is None else start
        wait_total = max(ready_at, now) - start
        # guests leave after 30 minutes: a room that is ready this minute is worth trying
        # right up to the end; one that is not ready yet must be ready with a little to spare
        limit = 30.5 if ready_at <= now else 28.5
        if booking["phase"] == "waiting" and wait_total > limit:
            cost += LATE
        cost += 40.0 * max(0.0, ready_at - now)
    else:
        arrive = max(now, booking.get("arrival") if booking.get("arrival") is not None else now + 60)
        late = ready_at - arrive
        if late > 22:
            cost += LATE
        elif late > 0:
            cost += 300.0 + 30.0 * late
        elif ready_at > now:
            cost += 15.0 + max(0.0, 60 - (arrive - ready_at)) * 0.5   # cutting it fine

    need_level = max(type_level(booking.get("room_type")), type_level(needs.get("min_type")))
    cost += 40.0 * max(0, type_level(room_type(room)) - need_level)     # do not waste big rooms
    floors = needs.get("floors_allowed") or []
    if room_floor(room) == 1 and not booking.get("step_free") and floors != [1]:
        cost += 25.0 + 30.0 * floor1_demand                              # keep floor 1 for those who need it
    if booking["phase"] == "moving":
        cost -= 800.0        # a guest who must leave a closed room comes first
    elif booking["phase"] == "waiting":
        cost -= 400.0        # then a guest standing at the desk, before one who has not arrived
    if booking.get("committed") == room:
        cost -= 60.0                                                     # do not change our mind for nothing
    if booking.get("planned") == room:
        cost -= 5.0
    return cost


def plan(bookings, rooms, ready_at, now, where_is):
    """Match bookings to rooms. Returns {booking_id: (room, cost)}; no room => not in dict."""
    if not bookings or not rooms:
        return {}
    floor1_demand = sum(1 for b in bookings if b.get("step_free") or
                        (b.get("needs") or {}).get("floors_allowed") == [1])
    table = []
    for b in bookings:
        row = [pair_cost(b, r, ready_at.get(r), now, where_is, floor1_demand) for r in rooms]
        row += [UNSERVED] * len(bookings)       # "no room" is always possible, just terrible
        table.append(row)
    picks = solve(table)
    out = {}
    for b, row, j in zip(bookings, table, picks):
        if 0 <= j < len(rooms) and row[j] < UNSERVED - 1:
            out[b["id"]] = (rooms[j], row[j])
    return out
