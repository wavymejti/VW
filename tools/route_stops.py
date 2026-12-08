"""
Where and when to stop for fuel, charging or food along a trip (Nov 2026; food at any time, Dec 2026).

For each driving day the route (polyline) gets a clock: departure (default 09:00), driving
time in proportion to distance, and short breaks. Target points:
- fuel:        when ~75% of the tank range is used (the tank carries over between days);
- ev_charging: when the battery reaches ~20% (full every morning, fast charge to 80%);
- restaurant:  food whenever the user wants it, not tied to a lunchtime: every driving day is
               searched along its whole length (_along_day_targets); `at` ("15:30") picks the
               point where the clock shows that time (or the day's end if it is over by then).
When the user names a place (`query`: McDonald's, Shell, pizza), a day without a fuel/charging
point is still searched along the whole day. `near` ("Leipzig") searches around that place
instead, and says how far it is from the day's route. A stay day is searched around the campsite.
Places near the targets come from Google Places API (New) with basic "Pro" fields only
(tools/google_stops.py), ranked by how far they are off the route. See architecture/routing_sop.md.
"""

import math
from datetime import datetime, timedelta

from googlemaps.convert import decode_polyline

from tools import google_stops

VEHICLES = {
    "diesel": {"label": "California T6.1 (diesel)", "fuel_range_km": 800, "ev_range_km": None},
    "phev": {"label": "California eHybrid (PHEV)", "fuel_range_km": 750, "ev_range_km": None},
    "ev": {"label": "ID. Buzz (electric)", "fuel_range_km": None, "ev_range_km": 380},
}
DEFAULT_VEHICLE = "diesel"
DEFAULT_DEPARTURE = "09:00"
FUEL_RESERVE = 0.25          # refuel with a quarter of the tank left
EV_LOW, EV_CHARGE_TO = 0.20, 0.80
BREAK_EVERY_H, BREAK_MIN = 2.0, 15
SEARCH_RADIUS_M, WIDER_RADIUS_M = 5000, 15000
QUERY_RADIUS_M = 30000        # a named place (McDonald's, Shell) is worth a longer detour
CANDIDATES_PER_TARGET = 3
FALLBACK_KMH = 75.0

# Food (and a named fuel/charging place on a day without a planned stop): the whole day is
# searched, from up to 3 points (1/4, 1/2, 3/4 of the day), so a McDonald's 100 km further on is
# found too. A name: 15 km first, then 30 km (at most 6 Text Search calls for the day, 3 when
# found); no name: Nearby Search 5 km, then 15 km. Several days at once: the middle of each.
ON_THE_WAY_AT = (0.25, 0.5, 0.75)
ON_THE_WAY_RADII_M = (WIDER_RADIUS_M, QUERY_RADIUS_M)
ON_THE_WAY_PLAIN_RADII_M = (SEARCH_RADIUS_M, WIDER_RADIUS_M)
ON_THE_WAY_ONE_POINT_KM = 60      # a shorter day: just its middle
MAX_ON_THE_WAY_DAYS = 6           # at most this many days searched in one call
NEAR_FAR_KM = 30                  # `near` further than this from the day's route: say it is a detour
NEAR_ROUTE_SAME_KM = 3            # `near` closer than this to the route: its centre is on the way

KIND_LABELS = {"fuel": "Fuel stop", "ev_charging": "Charging stop", "restaurant": "Food stop"}
KIND_EMOJI = {"fuel": "⛽", "ev_charging": "🔌", "restaurant": "🍽️"}


def _km(a, b):
    from tools.plan_route import _haversine_distance
    return _haversine_distance(a["lat"], a["lng"], b["lat"], b["lng"])


def _day_line(day):
    """Route points of a day with km from the day's start (about one point per km)."""
    raw = decode_polyline(day["route_polyline"])
    line, total, prev = [], 0.0, None
    for p in raw:
        if prev is not None:
            total += _km(prev, p)
        if not line or total - line[-1]["km"] >= 1.0 or p is raw[-1]:
            line.append({"lat": p["lat"], "lng": p["lng"], "km": total})
        prev = p
    return line


def _point_at(line, km):
    for a, b in zip(line, line[1:]):
        if b["km"] >= km:
            f = (km - a["km"]) / ((b["km"] - a["km"]) or 1)
            return {"lat": a["lat"] + (b["lat"] - a["lat"]) * f, "lng": a["lng"] + (b["lng"] - a["lng"]) * f}
    return {"lat": line[-1]["lat"], "lng": line[-1]["lng"]}


def _departure(value):
    try:
        h, m = (int(x) for x in str(value or DEFAULT_DEPARTURE).split(":")[:2])
        return h, m
    except ValueError:
        return 9, 0


class DayClock:
    """Clock along one day: driving at the day's average speed plus a break every 2 h."""

    def __init__(self, day, line, departure):
        self.line = line
        self.length = line[-1]["km"] if line else 0.0
        hours = float(day.get("driving_hours") or 0) or self.length / FALLBACK_KMH
        self.kmh = (self.length / hours) if hours else FALLBACK_KMH
        h, m = _departure(departure)
        self.start = datetime(2000, 1, 1, h, m)

    def driving_h(self, km):
        return km / self.kmh if self.kmh else 0.0

    def clock(self, km):
        d = self.driving_h(km)
        breaks = int(d // BREAK_EVERY_H) * BREAK_MIN
        return self.start + timedelta(hours=d, minutes=breaks)

    def km_at_clock(self, hh, mm):
        """Km into the day when the clock shows hh:mm (None if the day is over by then)."""
        target = datetime(2000, 1, 1, hh, mm)
        if target <= self.start:
            return 0.0
        lo, hi = 0.0, self.length
        if self.clock(hi) < target:
            return None
        for _ in range(40):
            mid = (lo + hi) / 2
            if self.clock(mid) < target:
                lo = mid
            else:
                hi = mid
        return hi


def _fmt_duration(h):
    mins = int(round(h * 60))
    return f"{mins // 60} h {mins % 60:02d} min" if mins >= 60 else f"{mins} min"


def _driving_days(schedules, day_number=None):
    out = []
    for day in sorted(schedules, key=lambda d: int(d["day_number"])):
        wps = day.get("waypoints") or []
        if not day.get("route_polyline") or (wps and all(w.get("type") == "stay" for w in wps)):
            continue
        line = _day_line(day)
        if len(line) < 2:
            continue
        out.append((day, line))
    if day_number is not None:
        out = [(d, l) for d, l in out if int(d["day_number"]) == int(day_number)]
    return out


def find_targets(schedules, kind, vehicle=DEFAULT_VEHICLE, departure=DEFAULT_DEPARTURE, day_number=None,
                 at=None, query=None):
    """Where (and when) to stop: [{"day_number", "km", "point", "eta", "after_driving"}]."""
    spec = VEHICLES.get(vehicle) or VEHICLES[DEFAULT_VEHICLE]
    days = _driving_days(schedules)  # all days: the tank carries over
    targets = []

    def add(day, line, clock, km, reason):
        targets.append({
            "day_number": int(day["day_number"]),
            "date": str(day.get("date") or ""),
            "km": round(km, 1),
            "point": _point_at(line, km),
            "eta": clock.clock(km).strftime("%H:%M"),
            "after_driving": _fmt_duration(clock.driving_h(km)),
            "reason": reason,
        })

    if kind == "fuel":
        rng = spec["fuel_range_km"] or VEHICLES["diesel"]["fuel_range_km"]
        usable = rng * (1 - FUEL_RESERVE)
        used = 0.0
        for day, line in days:
            clock = DayClock(day, line, departure)
            pos = 0.0
            while used + (clock.length - pos) > usable:
                km = pos + (usable - used)
                add(day, line, clock, km, f"about {int(FUEL_RESERVE * 100)}% of the tank left")
                pos, used = km, 0.0
            used += clock.length - pos
    elif kind == "ev_charging":
        rng = spec["ev_range_km"] or VEHICLES["ev"]["ev_range_km"]
        for day, line in days:
            clock = DayClock(day, line, departure)
            first = rng * (1 - EV_LOW)               # full in the morning (charged at the campsite)
            step = rng * (EV_CHARGE_TO - EV_LOW)     # fast charge to 80% on the way
            km = first
            while km < clock.length - 10:
                add(day, line, clock, km, f"battery at about {int(EV_LOW * 100)}%")
                km += step
    elif kind == "restaurant":
        food_days = _driving_days(schedules, day_number)
        if at is None:
            return _along_day_targets(food_days, departure, "food stop on the way", query)
        hh, mm = at
        for day, line in food_days:
            clock = DayClock(day, line, departure)
            km = clock.km_at_clock(hh, mm)
            if km is None:
                add(day, line, clock, clock.length, f"at the day's end (you arrive before {hh:02d}:{mm:02d})")
            else:
                add(day, line, clock, km, f"around {hh:02d}:{mm:02d}")
    else:
        raise ValueError(f"Unknown kind: {kind}")

    if day_number is not None:
        targets = [t for t in targets if t["day_number"] == int(day_number)]
    return targets


def _off_route_km(place, line):
    return min(_km(place, p) for p in line)


def _radii(query):
    return (SEARCH_RADIUS_M, WIDER_RADIUS_M, QUERY_RADIUS_M) if query else (SEARCH_RADIUS_M, WIDER_RADIUS_M)


def _probes(t):
    return t.get("probes") or [t["point"]]


def _target_radii(t, query):
    return t.get("search_radii") or _radii(query)


def _search(kind, targets, query=None):
    """
    Places near the targets: 5 km first, then wider around the targets still left empty.
    A target searched along its day (`probes`) starts at 15 km (`search_radii`).
    """
    found, left = [], list(targets)
    for radius in sorted({r for t in targets for r in _target_radii(t, query)}):
        batch = [t for t in left if radius in _target_radii(t, query)]
        if not batch:
            continue
        found += google_stops.find_places(kind, [p for t in batch for p in _probes(t)], radius, query=query)
        left = [t for t in left if t not in batch or not any(
            _km(pt, p) <= radius / 1000 + 0.5 for pt in _probes(t) for p in found)]
    return found


def _along_day_targets(days, departure, reason, query):
    """
    One target per day, searched from up to 3 points along it (ON_THE_WAY_AT; one point, the
    middle, for a short day or when several days are asked at once). Its km / eta are the
    middle of the day; every place found gets its own eta.
    """
    out = []
    for day, line in days:
        clock = DayClock(day, line, departure)
        at = ON_THE_WAY_AT if len(days) == 1 and clock.length >= ON_THE_WAY_ONE_POINT_KM else (0.5,)
        km = clock.length * 0.5
        out.append({
            "day_number": int(day["day_number"]),
            "date": str(day.get("date") or ""),
            "km": round(km, 1),
            "point": _point_at(line, km),
            "eta": clock.clock(km).strftime("%H:%M"),
            "after_driving": _fmt_duration(clock.driving_h(km)),
            "reason": reason,
            "on_the_way": True,
            "probes": [_point_at(line, clock.length * f) for f in at],
            "search_radii": ON_THE_WAY_RADII_M if query else ON_THE_WAY_PLAIN_RADII_M,
        })
    return out


def _on_the_way_targets(schedules, kind, departure, day_number, targets, query):
    """A named fuel / charging place when no stop at all is planned in the asked days."""
    if targets:
        return []
    reason = {"fuel": "on the way (no fuel stop needed on this day)",
              "ev_charging": "on the way (no charging needed on this day)"}[kind]
    return _along_day_targets(_driving_days(schedules, day_number), departure, reason, query)


def _parse_at(value):
    """ "15:30" / "15" -> (15, 30) / (15, 0); None when not a time."""
    try:
        parts = [int(x) for x in str(value).strip().replace(".", ":").split(":")[:2]]
    except ValueError:
        return None
    h, m = (parts + [0])[:2]
    return (h, m) if 0 <= h < 24 and 0 <= m < 60 else None


_geocoded = {}


def _geocode(name):
    """{"lat", "lng", "address"} of a place name (Google Geocoding, cached), or None."""
    from tools import maps_client
    key = name.strip().lower()
    if key not in _geocoded:
        res = maps_client.get_client().geocode(name)
        if not res:
            return None
        loc = res[0]["geometry"]["location"]
        _geocoded[key] = {"lat": float(loc["lat"]), "lng": float(loc["lng"]),
                          "address": res[0].get("formatted_address") or name}
    return _geocoded[key]


def _geocode_near(near):
    """(place, None) or (None, error message)."""
    try:
        place = _geocode(near)
    except Exception as e:  # no key / GOOGLE_MAPS_MODE=off / Google error
        print(f"[route_stops] geocode {near!r}: {e}")
        return None, f"Could not look up '{near}' on the map right now."
    if not place:
        return None, f"Could not find '{near}' on the map. Ask the user for a town or address."
    return place, None


def _near_target(schedules, near, departure, day_number):
    """
    The target around `near`, on the asked day or (no day_number) the day whose route passes
    closest. Returns (target, None) or (None, error message).
    """
    days = _driving_days(schedules, day_number)
    if not days:
        return None, "No driving days to search along."
    place, error = _geocode_near(near)
    if error:
        return None, error
    off, day, line, km = min(((_km(place, p), d, l, p["km"]) for d, l in days for p in l),
                             key=lambda x: x[0])
    clock = DayClock(day, line, departure)
    t = {
        "day_number": int(day["day_number"]),
        "date": str(day.get("date") or ""),
        "km": round(km, 1),
        "point": {"lat": place["lat"], "lng": place["lng"]},
        "eta": clock.clock(km).strftime("%H:%M"),
        "after_driving": _fmt_duration(clock.driving_h(km)),
        "reason": f"near {near}",
        "near": {"name": near, "address": place["address"], "lat": place["lat"], "lng": place["lng"],
                 "off_route_km": round(off, 1)},
    }
    if off > NEAR_FAR_KM:
        t["far_from_route"] = True
        t["note"] = (f"{near} is about {off:.0f} km from the day {t['day_number']} route (a detour of about "
                     f"{2 * off:.0f} km there and back). The route was NOT changed: tell the user and offer to "
                     f"change the route (modify_route) if they want to go there.")
    elif off > NEAR_ROUTE_SAME_KM:
        # Passing by the town: also where the route comes closest (the motorway exit), not only
        # its centre. One more call per radius; places are ranked by distance from the route.
        t["probes"] = [t["point"], _point_at(line, km)]
    return t, None


def _stay_place(schedules, day_number):
    """Where the van stands on a stay day: the day's waypoint, else the end of the day before."""
    by_day = {int(d["day_number"]): d for d in schedules}
    for n in (day_number, day_number - 1):
        day = by_day.get(n)
        if not day:
            continue
        wps = [w for w in (day.get("waypoints") or []) if w.get("lat") is not None and w.get("lng") is not None]
        if wps:
            w = wps[-1]
            return {"lat": float(w["lat"]), "lng": float(w["lng"]), "label": w.get("label") or w.get("name")}
        if day.get("route_polyline"):
            end = decode_polyline(day["route_polyline"])[-1]
            return {"lat": end["lat"], "lng": end["lng"], "label": None}
    return None


def _stay_day_target(schedules, kind, query, near, day_number):
    """
    A stay day (no driving): search around the campsite (or `near`) when the user named a place
    or wants food; places are ranked by distance from that point. They cannot be added to the
    route (add_route_stop needs a driving day). Returns (target or None, error or None).
    """
    day = next(d for d in schedules if int(d["day_number"]) == day_number)
    if near:
        place, error = _geocode_near(near)
        if error:
            return None, error
        around = near
    elif query or kind == "restaurant":
        place = _stay_place(schedules, day_number)
        if not place:
            return None, None
        around = place.get("label") or "the campsite"
    else:
        return None, None
    return {
        "day_number": day_number,
        "date": str(day.get("date") or ""),
        "point": {"lat": place["lat"], "lng": place["lng"]},
        "eta": None,
        "reason": f"near {around} (stay day)",
        "stay_day": True,
        "anchor": {"lat": place["lat"], "lng": place["lng"]},
        "note": (f"Day {day_number} is a stay day (no driving): these places are around {around}. "
                 f"They can't be added to the route (add_route_stop is for driving days); just tell the user."),
    }, None


def _rank_key(cand, off):
    """Nearest to the route first; a place with a real name before a nameless one."""
    return (round(off, 1), 0 if cand["name"] not in ("Fuel station", "EV charger", "Restaurant") else 1)


def plan_route_stops(schedules, kind, vehicle=DEFAULT_VEHICLE, departure=DEFAULT_DEPARTURE,
                     day_number=None, query=None, near=None, at=None):
    """
    Targets with up to CANDIDATES_PER_TARGET places each (nearest to the route first).
    `query`: a name, brand or cuisine the user wants ("McDonald's", "Shell", "pizza"); it is
    searched also on days without a planned stop (along the whole day).
    `near`: a place name ("Leipzig"): one target around it, on `day_number` or the day passing
    closest; `near.off_route_km` / `far_from_route` say how far it is from the route.
    A stay day (`day_number`): around the campsite (or `near`), see _stay_day_target.
    `at` ("15:30", food only): where the clock shows that time instead of along the whole day.

    Returns:
        dict: {"status": "success", "kind", "vehicle", "departure", "targets": [...]}
              or {"status": "error", "message"}.
    """
    if kind not in KIND_LABELS:
        return {"status": "error", "message": f"Unknown stop type '{kind}' (fuel, ev_charging, restaurant)."}
    query = (query or "").strip()[:60] or None
    near = (near or "").strip()[:80] or None
    at_hm = None
    if at not in (None, "") and kind == "restaurant":
        at_hm = _parse_at(at)
        if at_hm is None:
            return {"status": "error", "message": f"'{at}' is not a time (HH:MM)."}
    if day_number is not None:
        numbers = sorted(int(d["day_number"]) for d in schedules)
        try:
            day_number = int(day_number)
        except (TypeError, ValueError):
            return {"status": "error", "message": f"Day '{day_number}' is not a day number."}
        if day_number not in numbers:
            return {"status": "error", "message": (f"Trip has days {numbers[0]}–{numbers[-1]}."
                                                   if numbers else "The trip has no days.")}
    base = {"status": "success", "kind": kind, "vehicle": vehicle if vehicle in VEHICLES else DEFAULT_VEHICLE,
            "vehicle_label": (VEHICLES.get(vehicle) or VEHICLES[DEFAULT_VEHICLE])["label"],
            "departure": "%02d:%02d" % _departure(departure)}
    if query:
        base["query"] = query
    if near:
        base["near"] = near
    if at_hm:
        base["at"] = "%02d:%02d" % at_hm
    stay_day = day_number is not None and not _driving_days(schedules, day_number)
    if stay_day:
        target, error = _stay_day_target(schedules, kind, query, near, day_number)
        if error:
            return {"status": "error", "message": error}
        targets = [target] if target else []
        if not target:
            base["targets"] = []
            base["message"] = f"Day {day_number} is a stay day (no driving)."
            base["note"] = ("Nothing was searched. Offer near=<the campsite's town or another town> with query, "
                            "or another day. Do not repeat this call unchanged.")
            return base
    elif near:
        target, error = _near_target(schedules, near, departure, day_number)
        if error:
            return {"status": "error", "message": error}
        targets = [target]
    else:
        targets = find_targets(schedules, kind, vehicle, departure, day_number, at=at_hm, query=query)
        if query and kind != "restaurant":
            targets = targets or _on_the_way_targets(schedules, kind, departure, day_number, targets, query)
        if len(targets) > MAX_ON_THE_WAY_DAYS and any(t.get("on_the_way") for t in targets):
            left_out = [t["day_number"] for t in targets[MAX_ON_THE_WAY_DAYS:]]
            targets = targets[:MAX_ON_THE_WAY_DAYS]
            base["note"] = (f"Days {', '.join(map(str, left_out))} were not searched (at most "
                            f"{MAX_ON_THE_WAY_DAYS} days at once): ask for one day.")
    base["targets"] = targets
    if not targets:
        base["message"] = {"fuel": "No fuel stop needed on these days.",
                           "ev_charging": "No charging stop needed on these days.",
                           "restaurant": "No driving days to search along."}[kind]
        if not query and _driving_days(schedules, day_number):
            # For the chat model: "look anyway?" + the same call again gave the same answer.
            base["note"] = ("Nothing was searched. If the user still wants a place, call again WITH query "
                            "(what they want, e.g. \"Shell\", \"IONITY\", \"fuel station\"): then the "
                            "whole day is searched. Do not repeat this call unchanged.")
        elif not _driving_days(schedules, day_number):
            base["message"] = "No driving days to search along."
        return base

    lines = {int(d["day_number"]): (d, l) for d, l in _driving_days(schedules)}
    if not google_stops.available():
        return {"status": "error", "message": "Place search needs Google Places (GOOGLE_MAPS_API_KEY and "
                                              "GOOGLE_MAPS_MODE basic or full)."}
    try:
        found = _search(kind, targets, query)
    except google_stops.GooglePlacesError as e:
        print(f"[route_stops] {e}")
        return {"status": "error", "message": "Place search is not available right now. Try again in a moment."}

    for t in targets:
        anchor = t.pop("anchor", None)
        probes = _probes(t)
        reach = _target_radii(t, query)[-1] / 1000
        near_t = [p for p in found if any(_km(pt, p) <= reach for pt in probes)]
        if anchor:
            day = line = clock = None
            own_eta = False
        else:
            day, line = lines[t["day_number"]]
            own_eta = bool(t.get("probes") or t.get("near"))
            clock = DayClock(day, line, departure) if own_eta else None
        ranked = []
        for p in near_t:
            if anchor:
                # Stay day: no route to measure from; distance from the campsite / the town.
                dist = _km(anchor, p)
                cand = {**p, "from_point_km": round(dist, 1)}
                ranked.append(((round(dist, 1), 0), cand))
                continue
            off = _off_route_km(p, line)
            cand = {**p, "off_route_km": round(off, 1)}
            if own_eta:
                # Searched along the day / around a town: each place has its own time on the day.
                on_line = min(line, key=lambda q: _km(q, p))
                cand["eta"] = clock.clock(on_line["km"]).strftime("%H:%M")
                cand["detour_km"] = round(2 * off, 1)
            ranked.append((_rank_key(cand, off), cand))
        ranked.sort(key=lambda x: x[0])
        if t.get("on_the_way") and len(probes) > 1:
            # Searched along the day: first the best place of each stretch (early, middle, late),
            # so the user can pick when to eat; then the rest by distance from the route.
            best = {}
            for item in ranked:
                best.setdefault(min(range(len(probes)), key=lambda i: _km(probes[i], item[1])), item)
            firsts = [best[i] for i in sorted(best)]
            ranked = firsts + [x for x in ranked if x not in firsts]
        seen, cands = set(), []
        for _, p in ranked:
            if p["place_id"] in seen:
                continue
            seen.add(p["place_id"])
            cands.append(p)
            if len(cands) == CANDIDATES_PER_TARGET:
                break
        t["candidates"] = cands
        if (query or near or anchor) and not cands:
            what = query or {"fuel": "fuel station", "ev_charging": "charger", "restaurant": "restaurant"}[kind]
            where = (f"{near}" if near else "the campsite" if anchor
                     else "the day's route" if t.get("probes") else "this point")
            nothing = (f"No {what} within {int(reach)} km of {where}. The same call gives the same result: "
                       f"offer another day or a town on the route (near), or say so.")
            t["note"] = f"{t['note']} {nothing}" if t.get("note") else nothing
        t.pop("probes", None)
        t.pop("search_radii", None)
    return base


def schedules_from_rows(rows):
    """Chat session rows (day_number, waypoints, polyline) of an unsaved trip -> schedules."""
    return [{"day_number": d, "waypoints": w or [], "route_polyline": p} for d, w, p in rows or []]
