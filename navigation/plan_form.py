"""
The start form ("Plan a trip"): turns the form into plan_route arguments.

Modes:
- direct:      A -> B (the planner picks the nights)
- p2p:         A -> stop 1 -> stop 2 -> ... -> B, in the given order
- turnaround:  A -> stops there -> B -> stops back -> A
- drawn:       A -> B along a line drawn on the map (touch screens); `via_points` are passed
               through without stopping

Driving per day (optional): `drive_limit` + `drive_unit` "h" (-> max_daily_drive_hours) or "km"
(-> max_daily_km); empty = the planner's default (6 h).
Each stop has `nights`: 0 = pass through, 1 = one night there, n = n nights (a stay).
At the destination: `dest_days` full days there (all modes) and, on a turnaround,
`dest_overnight` = one night there and straight back (older clients: `dest_nights`).
Free text was not reliably understood for a first route (Nov 2026 tests), so the first
plan comes from structured fields and the chat takes over from there.
"""

import math
from datetime import date, timedelta

MODES = ("direct", "p2p", "turnaround", "drawn")
MAX_VIA_POINTS = 20
MAX_STOPS = 10
MAX_NIGHTS = 30
KM_PER_DRIVING_DAY = 450  # with ~1.25 road factor on straight lines: about 5-6 h at the wheel
ROAD_FACTOR = 1.25
DEFAULT_DRIVE_HOURS = 6.0  # plan_route's max_daily_drive_hours default
KM_PER_DRIVING_HOUR = KM_PER_DRIVING_DAY / DEFAULT_DRIVE_HOURS  # 75: cautious, motorways are faster
# A drawn line often keeps off motorways: logs/chat.jsonl 1 Dec (Środa Wlkp. -> Cornellà, 20 via
# points) took 41.2 h for 2434 km by this estimate (1947 km of straight lines x 1.25) = 59 km/h,
# so "Auto" gave 6 days where 7 were needed.
KM_PER_DRIVING_HOUR_DRAWN = 60
DRIVE_HOURS_RANGE = (1, 12)
DRIVE_KM_RANGE = (50, 1000)


class FormError(ValueError):
    """A form the planner can't use; the message is shown to the user."""


def _place(raw, what):
    if isinstance(raw, str):
        raw = {"label": raw}
    if not isinstance(raw, dict):
        raise FormError(f"Please enter the {what}.")
    label = (raw.get("label") or raw.get("name") or "").strip()[:120]
    if not label:
        raise FormError(f"Please enter the {what}.")
    place = {"label": label}
    try:
        if raw.get("lat") is not None and raw.get("lng") is not None:
            lat, lng = float(raw["lat"]), float(raw["lng"])
            if -90 <= lat <= 90 and -180 <= lng <= 180 and (abs(lat) > 0.01 or abs(lng) > 0.01):
                place["lat"], place["lng"] = lat, lng
    except (TypeError, ValueError):
        pass
    return place


def _nights(value):
    try:
        return max(0, min(MAX_NIGHTS, int(value or 0)))
    except (TypeError, ValueError):
        return 0


def _stops(raw_list, leg):
    stops = []
    for raw in (raw_list or [])[:MAX_STOPS]:
        label = (raw.get("label") if isinstance(raw, dict) else raw) or ""
        if not str(label).strip():
            continue  # an empty "+ Add stop" row
        stop = _place(raw, "stop")
        stop["nights"] = _nights(raw.get("nights") if isinstance(raw, dict) else 0)
        stop["leg"] = leg
        stops.append(stop)
    return stops


def _via_points(raw):
    points = []
    for p in (raw or [])[:MAX_VIA_POINTS]:
        try:
            lat, lng = float(p["lat"]), float(p["lng"])
        except (TypeError, ValueError, KeyError):
            continue
        if -90 <= lat <= 90 and -180 <= lng <= 180:
            points.append({"lat": lat, "lng": lng})
    return points


def _km(a, b):
    r = math.pi / 180
    h = (math.sin((b["lat"] - a["lat"]) * r / 2) ** 2
         + math.cos(a["lat"] * r) * math.cos(b["lat"] * r) * math.sin((b["lng"] - a["lng"]) * r / 2) ** 2)
    return 2 * 6371 * math.asin(math.sqrt(h))


def _drive_limit(form):
    """
    (hours, km) from the form's "Driving per day"; (None, None) when left empty.
    Raises FormError outside DRIVE_HOURS_RANGE / DRIVE_KM_RANGE.
    """
    raw = form.get("drive_limit")
    if raw in (None, "") or (isinstance(raw, str) and not raw.strip()):
        return None, None
    unit = (form.get("drive_unit") or "h").strip().lower()
    if unit not in ("h", "km"):
        raise FormError("Driving per day is in hours (h) or kilometres (km).")
    try:
        value = float(str(raw).replace(",", "."))
    except (TypeError, ValueError):
        value = float("nan")
    lo, hi = DRIVE_HOURS_RANGE if unit == "h" else DRIVE_KM_RANGE
    if not lo <= value <= hi:  # also NaN
        raise FormError(f"Driving per day: {lo} to {hi} hours." if unit == "h"
                        else f"Driving per day: {lo} to {hi} km.")
    if unit == "h":
        return round(value * 2) / 2, None    # half hours
    return None, int(round(value))


def _km_per_driving_day(max_hours=None, max_km=None, drawn=False):
    if max_km:
        return max_km
    pace = KM_PER_DRIVING_HOUR_DRAWN if drawn else KM_PER_DRIVING_HOUR
    return (max_hours or DEFAULT_DRIVE_HOURS) * pace


def estimate_days(origin, destination, stops, round_trip, dest_days=0, dest_overnight=False,
                  via_points=None, max_hours=None, max_km=None):
    """
    A sensible trip length when the form leaves it empty: driving days from the straight-line
    distance (x road factor), at least one per night on the way, plus the stay days.
    Needs coordinates; without them the planner geocodes and we guess from the stops alone.
    A daily limit (`max_hours` at a cautious 75 km/h, or `max_km`) sets the km per driving day;
    along a drawn line (`via_points`) 60 km/h.
    """
    out = [s for s in stops if s["leg"] != "back"]
    back = [s for s in stops if s["leg"] == "back"]
    path = [origin] + out + list(via_points or []) + [destination] + (back + [origin] if round_trip else [])
    if all("lat" in p for p in path):
        km = sum(_km(a, b) for a, b in zip(path, path[1:])) * ROAD_FACTOR
        driving = max(1, math.ceil(km / _km_per_driving_day(max_hours, max_km, drawn=bool(via_points))))
    else:
        driving = 2 if round_trip else 1
    nights_on_way = sum(1 for s in stops if s["nights"] >= 1) + (1 if round_trip and dest_overnight else 0)
    driving = max(driving, nights_on_way + 1)
    stay_days = sum(s["nights"] - 1 for s in stops if s["nights"] >= 2)
    stay_days += dest_days
    return driving + stay_days


def _stop_text(s):
    if s["nights"] == 0:
        return s["label"]
    return f"{s['label']} ({s['nights']} night{'s' if s['nights'] > 1 else ''})"


def _dest_text(days, overnight=False):
    if days:
        return f" ({days} day{'s' if days > 1 else ''} there)"
    return " (1 night)" if overnight else ""


def form_to_plan_args(form, today=None):
    """
    Returns:
        tuple: (plan_route arguments, a one-line English summary used as the user's message)
    Raises:
        FormError: when the form can't be planned (missing start/destination, bad mode).
    """
    form = form or {}
    mode = (form.get("mode") or "direct").strip().lower()
    if mode not in MODES:
        raise FormError("Choose Direct, Point-to-point or Turnaround.")
    origin = _place(form.get("origin"), "starting point")
    destination = _place(form.get("destination"), "destination")
    round_trip = mode == "turnaround"
    via_points = _via_points(form.get("via_points")) if mode == "drawn" else []
    if mode == "drawn" and ("lat" not in origin or "lat" not in destination):
        raise FormError("The drawn route needs a start and an end on the map.")

    stops = [] if mode == "direct" else _stops(form.get("stops"), "out")
    if round_trip:
        stops += _stops(form.get("back_stops"), "back")
    dest_days = _nights(form.get("dest_days"))
    dest_overnight = bool(form.get("dest_overnight")) and round_trip
    if form.get("dest_nights") not in (None, "") and form.get("dest_days") in (None, ""):
        n = _nights(form.get("dest_nights"))  # older form: nights at the turnaround
        dest_overnight = round_trip and n == 1
        dest_days = max(0, n - 1) if round_trip else n
    if dest_days:
        dest_overnight = False

    today = today or date.today()
    start = today + timedelta(days=1)
    raw_date = (form.get("start_date") or "").strip()
    if raw_date:
        try:
            start = date.fromisoformat(raw_date[:10])
        except ValueError:
            raise FormError("The start date should look like 2027-05-10.")
        if start < today:
            raise FormError("The start date is in the past.")

    try:
        num_days = int(form.get("num_days")) if form.get("num_days") not in (None, "") else None
    except (TypeError, ValueError):
        num_days = None
    if num_days is not None and not 1 <= num_days <= 60:
        raise FormError("A trip can be 1 to 60 days long.")
    max_hours, max_km = _drive_limit(form)
    auto_days = num_days is None
    if auto_days:
        num_days = estimate_days(origin, destination, stops, round_trip, dest_days, dest_overnight,
                                 via_points, max_hours, max_km)

    route_stops = [s for s in stops if s["leg"] == "out"]
    if dest_overnight:
        route_stops.append({**destination, "nights": 1, "leg": "turn"})
    route_stops += [s for s in stops if s["leg"] == "back"]

    args = {
        "origin": origin,
        "destination": destination,
        "num_days": num_days,
        "start_date": start.isoformat(),
        "round_trip": round_trip,
    }
    if route_stops:
        args["route_stops"] = route_stops
    if via_points:
        args["via_points"] = via_points
        # A line drawn on the map: a corridor on the main roads, not every point of it.
        args["fit_drawn_line"] = True
    if dest_days:
        # Full days at the destination (the turnaround on a round trip); part of num_days.
        args["stays"] = [{"label": None, "days": dest_days}]
    if auto_days:
        # Only an estimate (straight lines, or no coordinates at all): the planner may add days.
        args["more_days_if_needed"] = True
    if max_hours:
        args["max_daily_drive_hours"] = max_hours
    if max_km:
        args["max_daily_km"] = max_km
        # The planner also keeps its 6 h a day; a longer km day must not fail on that.
        if max_km / KM_PER_DRIVING_HOUR > DEFAULT_DRIVE_HOURS:
            args["max_daily_drive_hours"] = round(max_km / KM_PER_DRIVING_HOUR, 1)

    out = [s for s in stops if s["leg"] == "out"]
    back = [s for s in stops if s["leg"] == "back"]
    if mode == "direct":
        route = f"{origin['label']} → {destination['label']}{_dest_text(dest_days)} (direct)"
    elif mode == "drawn":
        route = (f"{origin['label']} → {destination['label']}{_dest_text(dest_days)} "
                 "along the route drawn on the map")
    elif mode == "p2p":
        route = " → ".join([origin["label"], *map(_stop_text, out),
                            destination["label"] + _dest_text(dest_days)]) + " (point-to-point)"
    else:
        dest_text = destination["label"] + _dest_text(dest_days, dest_overnight)
        route = " → ".join([origin["label"], *map(_stop_text, out), dest_text,
                            *map(_stop_text, back), origin["label"]]) + " (turnaround)"
    days_text = f"{num_days} days" + (" (estimated)" if auto_days else "")
    if max_hours:
        days_text += f", max {max_hours:g} h driving a day"
    elif max_km:
        days_text += f", max {max_km} km driving a day"
    summary = f"Plan a trip: {route}, starting {start.isoformat()}, {days_text}."
    return args, summary


# ── "New route" drawn from a point on a saved trip: keep the trip's start (Dec 2026) ──────────
# 2 Dec tablet test (logs/chat.jsonl 176-178): Kraków -> Venice lagoon, 10 days; a shortcut drawn
# from Croatia skipped the nights, "New route" then planned Brezovica -> lagoon and the whole
# stretch from Kraków was gone. Now the new trip starts where the old one started, follows the
# old route to where the line begins, then the line (and the old route again if the line ends
# back on it before the destination).

# The line must start this close (km) to the trip's route (= route_reshape.SNAP_KM, app.js
# RESHAPE_SNAP_KM).
KEEP_SNAP_KM = 20.0
# A line ending on the route farther than this from the trip's destination continues along the
# old route to that destination; closer (or off the route), the line's end is the destination.
KEEP_NEAR_DEST_KM = 20.0
# Pass-through points per km of the old route, relative to the drawn line. The old route is
# already a Google route: a point every few hundred km keeps the planner in its corridor. The
# line has no road under it and its shape is what the user wants, so it gets the density.
KEEP_OLD_ROUTE_WEIGHT = 1 / 3


def _spread(n, total):
    """n targets evenly over (0, total], the last one at total."""
    return [total * k / n for k in range(1, n + 1)] if n > 0 else []


def _route_at(pts, km):
    """The route point (lat, lng, km, day) nearest to `km` along the trip."""
    return min(pts, key=lambda p: abs(p[2] - km))


def _split_via_budget(pre_km, line_km, suf_km, line_points, budget=MAX_VIA_POINTS):
    """
    How many of `budget` pass-through points go to (old route before the line, the drawn line,
    old route after it): D'Hondt by length, the old route's km weighted KEEP_OLD_ROUTE_WEIGHT.
    A non-empty old part gets at least one point (its junction with the line); the line no more
    than it has (`line_points`).
    """
    weights = [pre_km * KEEP_OLD_ROUTE_WEIGHT, line_km, suf_km * KEEP_OLD_ROUTE_WEIGHT]
    caps = [budget if pre_km > 1 else 0, line_points, budget if suf_km > 1 else 0]
    n = [1 if caps[0] else 0, 0, 1 if caps[2] else 0]
    while sum(n) < budget:
        open_parts = [i for i in range(3) if n[i] < caps[i] and weights[i] > 0]
        if not open_parts:
            break
        i = max(open_parts, key=lambda j: weights[j] / (n[j] + 1))
        n[i] += 1
    return tuple(n)


def keep_trip_start(form, trip_data, plan_params=None, today=None):
    """
    A drawn "New route" form, rewritten to keep the saved trip's start.

    Args:
        form (dict): the drawn form: origin / destination = the line's ends, via_points = the
            line between them (drawing order), dest_days, drive_limit / drive_unit.
        trip_data (dict): get_trip_data() of the trip on the map.
        plan_params (dict): load_plan_params() of that trip (its driving limit).
    Returns:
        dict: a "drawn" form: origin = the trip's origin, via_points = the old route up to the
              line + the line (+ the old route after it), at most MAX_VIA_POINTS; Days = Auto,
              the trip's start date (if still ahead), its driving limit unless the form has one.
    Raises:
        FormError: the trip has no route, or the line doesn't start on it.
    """
    from navigation.route_reshape import _route_points, _project

    trip = (trip_data or {}).get("trip") or {}
    days = (trip_data or {}).get("daily_schedules") or []
    pts = _route_points([{"waypoints": d.get("waypoints") or [], "route_polyline": d.get("route_polyline")}
                         for d in days])
    origin = _place(trip.get("origin"), "starting point")
    if not pts or "lat" not in origin:
        raise FormError("This trip has no route to keep. Choose 'Only the line' to plan along it.")

    line = [p for p in [_place(form.get("origin"), "starting point"), *(_via_points(form.get("via_points"))),
                        _place(form.get("destination"), "destination")] if "lat" in p]
    if len(line) < 2:
        raise FormError("The drawn route needs a start and an end on the map.")
    a = _project(pts, line[0]["lat"], line[0]["lng"])
    b = _project(pts, line[-1]["lat"], line[-1]["lng"])
    if a[0] > KEEP_SNAP_KM:
        raise FormError("The line doesn't start on your trip's route, so its start can't be kept. "
                        "Choose 'Only the line' to plan along the line alone.")
    if b[0] <= KEEP_SNAP_KM and b[1] < a[1]:   # drawn back towards the start
        line, a, b = line[::-1], b, a

    dest = _place(trip.get("destination"), "destination")
    end_label = (form.get("destination") or {}).get("label") if isinstance(form.get("destination"), dict) else None
    total_km = pts[-1][2]
    back_on_route = (b[0] <= KEEP_SNAP_KM and b[1] > a[1] + 2 and "lat" in dest
                     and _km(line[-1], dest) > KEEP_NEAR_DEST_KM)
    destination = dest if back_on_route else {"label": end_label or line[-1].get("label") or "Destination",
                                              "lat": line[-1]["lat"], "lng": line[-1]["lng"]}

    inner = line[1:-1]
    line_km = sum(_km(p, q) for p, q in zip(line, line[1:]))
    pre_km = a[1]
    suf_km = (total_km - b[1]) if back_on_route else 0.0
    n_pre, n_line, n_suf = _split_via_budget(pre_km, line_km, suf_km, len(inner))

    via = [{"lat": p[0], "lng": p[1]} for p in (_route_at(pts, km) for km in _spread(n_pre, pre_km))]
    if n_line:
        step = len(inner) / n_line
        via += [{"lat": inner[int(i * step)]["lat"], "lng": inner[int(i * step)]["lng"]} for i in range(n_line)]
    if n_suf:
        # from the junction with the line on, not the destination itself
        via += [{"lat": p[0], "lng": p[1]} for p in
                (_route_at(pts, b[1] + suf_km * k / n_suf) for k in range(n_suf))]
    # neighbours that fell on the same route point
    dedup = []
    for p in via:
        if not dedup or (p["lat"], p["lng"]) != (dedup[-1]["lat"], dedup[-1]["lng"]):
            dedup.append(p)

    out = {
        "mode": "drawn",
        "origin": origin,
        "destination": destination,
        "via_points": dedup[:MAX_VIA_POINTS],
        "num_days": None,                     # Auto: the trip is longer than the line
        "dest_days": form.get("dest_days") or 0,
    }
    today = today or date.today()
    try:
        trip_start = date.fromisoformat(str(trip.get("start_date") or "")[:10])
    except ValueError:
        trip_start = None
    if trip_start and trip_start > today:
        out["start_date"] = trip_start.isoformat()
    if form.get("drive_limit") not in (None, ""):
        out["drive_limit"], out["drive_unit"] = form.get("drive_limit"), form.get("drive_unit") or "h"
    elif (plan_params or {}).get("max_daily_km"):
        out["drive_limit"], out["drive_unit"] = plan_params["max_daily_km"], "km"
    elif (plan_params or {}).get("max_daily_drive_hours"):
        out["drive_limit"], out["drive_unit"] = plan_params["max_daily_drive_hours"], "h"
    return out
