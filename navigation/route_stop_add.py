"""
Putting a fuel / charging / food stop on a day of a saved trip (Nov 2026).

The place (from tools/route_stops.py, Google Places) becomes a waypoint of the day at its
position along the route, with an emoji and the planned time; only that day is recalculated.
No Google Places search is made for it (unlike add_attraction).
"""

import json
import math

from googlemaps.convert import decode_polyline

from tools.route_stops import KIND_EMOJI, KIND_LABELS

KIND_COLORS = {"fuel": "#B7472A", "ev_charging": "#00875A", "restaurant": "#8E44AD"}


def _km(a, b):
    """Haversine distance in kilometres between two {'lat', 'lng'} points."""
    lat1, lon1 = math.radians(float(a["lat"])), math.radians(float(a["lng"]))
    lat2, lon2 = math.radians(float(b["lat"])), math.radians(float(b["lng"]))
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    h = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    )
    return 2 * 6371.0 * math.asin(min(1.0, math.sqrt(h)))


def _valid_coords(point):
    """Return {'lat': float, 'lng': float} if coordinates are present, else None."""
    if not isinstance(point, dict):
        return None
    try:
        lat, lng = float(point["lat"]), float(point["lng"])
    except (KeyError, TypeError, ValueError):
        return None
    return {"lat": lat, "lng": lng}


def _project_along_line(point, line_points, seg_starts, seg_lens, min_km=0.0):
    """
    Continuous distance (km) along ``line_points`` of the nearest projection of ``point``.

    When ``min_km > 0``, only projections at or ahead of ``min_km`` along the polyline
    are considered so ordered pass-through (``via``) points keep their drawing order
    even on loops or self-crossing routes.
    """
    pt = _valid_coords(point)
    if pt is None or len(line_points) < 2:
        return min_km

    best_key = None
    best_along = min_km
    total_km = seg_starts[-1] + seg_lens[-1] if seg_lens else 0.0
    clamped_min = min(min_km, total_km)

    for i in range(len(seg_lens)):
        seg_start = seg_starts[i]
        seg_len = seg_lens[i]
        if seg_start + seg_len < clamped_min - 1e-9:
            continue

        a, b = line_points[i], line_points[i + 1]
        lat0 = (a["lat"] + b["lat"] + pt["lat"]) / 3.0
        kx = 111.32 * math.cos(math.radians(lat0))
        ky = 110.57
        ax, ay = a["lng"] * kx, a["lat"] * ky
        bx, by = b["lng"] * kx, b["lat"] * ky
        px, py = pt["lng"] * kx, pt["lat"] * ky

        dx, dy = bx - ax, by - ay
        seg2 = dx * dx + dy * dy
        t = 0.0 if seg2 == 0.0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg2))
        if seg_start < clamped_min and seg_len > 0.0:
            t = max(t, min(1.0, (clamped_min - seg_start) / seg_len))

        proj_x, proj_y = ax + t * dx, ay + t * dy
        perp_km = math.hypot(px - proj_x, py - proj_y)
        along_km = seg_start + t * seg_len
        cand_key = (round(perp_km, 6), along_km)
        if best_key is None or cand_key < best_key:
            best_key = cand_key
            best_along = along_km

    return best_along


def order_inner_along_line(inner_waypoints, line_points):
    """
    Order intermediate waypoints (stops and hidden ``via`` points) along ``line_points``.

    ``via`` points are projected monotonically so their relative drawing order never
    flips on curved or looping routes, while stops (``attraction``, ``waypoint``) are
    interleaved at their nearest position along the route geometry.
    """
    items = list(inner_waypoints or [])
    if len(items) <= 1:
        return items

    clean_line = [c for c in (_valid_coords(p) for p in (line_points or [])) if c is not None]
    if len(clean_line) < 2:
        return items

    seg_starts, seg_lens = [], []
    cum_km = 0.0
    for a, b in zip(clean_line, clean_line[1:]):
        seg_starts.append(cum_km)
        length = _km(a, b)
        seg_lens.append(length)
        cum_km += length

    if cum_km == 0.0:
        return items

    keyed = []
    prev_via_km = 0.0
    for idx, wp in enumerate(items):
        if isinstance(wp, dict) and wp.get("type") == "via":
            pos_km = _project_along_line(wp, clean_line, seg_starts, seg_lens, min_km=prev_via_km)
            prev_via_km = max(prev_via_km, pos_km)
        else:
            pos_km = _project_along_line(wp, clean_line, seg_starts, seg_lens, min_km=0.0)
        keyed.append((pos_km, idx, wp))

    # Compare only pos_km so Python's Timsort preserves relative order on exact ties
    # (for instance when a via point and a stop project to the very same coordinate).
    keyed.sort(key=lambda item: item[0])
    return [wp for _, _, wp in keyed]


def stop_waypoint(place, kind, eta=None):
    label = KIND_LABELS[kind] + (f" · ~{eta}" if eta else "")
    return {
        "type": "waypoint",
        "service": kind,
        "label": place.get("name") or KIND_LABELS[kind],
        "lat": float(place["lat"]),
        "lng": float(place["lng"]),
        "emoji": KIND_EMOJI[kind],
        "color": KIND_COLORS[kind],
        "category_label": label,
        "notes": f"Planned {KIND_LABELS[kind].lower()}" + (f" around {eta}" if eta else ""),
        "planned_time": eta,
        "place_id": place.get("place_id") or place.get("osm_id"),
    }


def insert_in_order(waypoints, new_wp, polyline):
    """
    Return the day's waypoints with ``new_wp`` placed among intermediate waypoints
    (including hidden ``via`` points) by its position along the day's route.

    Falls back to the piecewise chain ``[start, *existing_inner, end]`` when
    ``polyline`` is missing so stops still interleave properly without a Google polyline.
    """
    if not waypoints:
        return [new_wp]
    if len(waypoints) < 2:
        return [*waypoints, new_wp]

    start, end = waypoints[0], waypoints[-1]
    existing_inner = list(waypoints[1:-1])
    line = decode_polyline(polyline) if polyline else [start, *existing_inner, end]
    ordered_inner = order_inner_along_line([*existing_inner, new_wp], line)
    return [start, *ordered_inner, end]


def add_route_stop(trip_id, day_number, place, kind, eta=None):
    """
    Returns:
        dict: {"status": "success", "message", "trip_data"} or {"status": "error", "message"}.
    """
    from sqlalchemy import text
    from tools.db import get_engine
    from tools.trip_store import get_trip_data
    from navigation.dispatcher import _recalculate_day_route

    if kind not in KIND_LABELS:
        return {"status": "error", "message": f"Unknown stop type '{kind}'."}
    try:
        float(place["lat"]), float(place["lng"])
    except (TypeError, ValueError, KeyError):
        return {"status": "error", "message": "The stop needs lat and lng."}
    if not trip_id or get_trip_data(trip_id) is None:
        return {"status": "error", "code": "not_saved",
                "message": "This trip isn't saved (log in), so stops can't be added to it."}

    engine = get_engine()
    with engine.begin() as conn:
        row = conn.execute(text(
            "SELECT id, waypoints, route_polyline FROM daily_schedules "
            "WHERE trip_id = :tid AND day_number = :day"), {"tid": trip_id, "day": int(day_number)}).fetchone()
        if not row:
            return {"status": "error", "message": f"Day {day_number} not found."}
        wps = row[1] if isinstance(row[1], list) else json.loads(row[1] or "[]")
        if len(wps) < 2 or all(w.get("type") == "stay" for w in wps):
            return {"status": "error", "message": f"Day {day_number} has no driving."}
        new_wp = stop_waypoint(place, kind, eta)
        if any((w.get("place_id") or w.get("osm_id")) == new_wp["place_id"] for w in wps if new_wp["place_id"]):
            return {"status": "error", "message": f"{new_wp['label']} is already on day {day_number}."}
        wps = insert_in_order(wps, new_wp, row[2])
        if not _recalculate_day_route(conn, str(row[0]), wps):
            return {"status": "error", "message": "The day's route could not be recalculated."}

    return {"status": "success",
            "message": f"{KIND_EMOJI[kind]} {new_wp['label']} added to day {day_number}"
                       + (f" (around {eta})." if eta else "."),
            "trip_data": get_trip_data(trip_id)}
