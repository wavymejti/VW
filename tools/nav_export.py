"""
"Send a day to navigation": a Google Maps directions link and GPX files for a trip.

Pure functions over the trip / day dicts the app already uses
(`day["waypoints"]` = [{order, type, label, lat, lng}], `day["route_polyline"]`),
plus one light DB loader (`load_trip_for_nav`) that reads only the columns needed —
no campsite search, unlike `trip_store._get_trip_data`.

Waypoint types: start, via (route-shaping points from the planner, can be ~25),
attraction, waypoint (added by the user), camping, stay (rest day), end.
"""

import json
import math
import uuid
import xml.etree.ElementTree as ET
from urllib.parse import urlencode, quote

from googlemaps.convert import decode_polyline

GPX_NS = "http://www.topografix.com/GPX/1/1"

# Points the user chose to visit — never thinned out while there is room for them.
PRIORITY_TYPES = ("attraction", "waypoint", "camping")
# A point this close to the previous kept one is treated as the same place.
DUPLICATE_RADIUS_M = 50.0

# Google Maps URLs (developers.google.com/maps/documentation/urls/get-started):
# "up to three waypoints supported on mobile browsers, and a maximum of nine waypoints
# supported otherwise"; URLs are limited to 2,048 characters.
MAPS_MAX_WAYPOINTS = 9
MAPS_MAX_WAYPOINTS_MOBILE_BROWSER = 3


class NavExportError(ValueError):
    """The day can't be exported (rest / stay day, no usable points)."""


# ── Points ────────────────────────────────────────────────────

def _coords(wp):
    """(lat, lng) as floats, or None when missing / not a number / out of range."""
    try:
        lat, lng = float(wp.get("lat")), float(wp.get("lng"))
    except (TypeError, ValueError, AttributeError):
        return None
    if not (math.isfinite(lat) and math.isfinite(lng)) or abs(lat) > 90 or abs(lng) > 180:
        return None
    return lat, lng


def _distance_m(a, b):
    """Haversine distance in metres between two (lat, lng) pairs."""
    lat1, lng1, lat2, lng2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2)
    return 2 * 6371000.0 * math.asin(math.sqrt(h))


def is_stay_day(day):
    """A rest / stay day: every waypoint is a "stay" → no driving."""
    wps = day.get("waypoints") or []
    return bool(wps) and all(w.get("type") == "stay" for w in wps)


def _line(day):
    """The day's decoded route_polyline as [(lat, lng)] ([] when missing / broken)."""
    poly = day.get("route_polyline")
    if not poly:
        return []
    try:
        return [(p["lat"], p["lng"]) for p in decode_polyline(poly)]
    except Exception:  # a broken polyline: fall back to the list order
        return []


def _position_on_line(line, c):
    """Index of the route vertex nearest to c (same idea as route_stop_add.insert_in_order)."""
    cos_lat = math.cos(math.radians(c[0]))
    return min(range(len(line)),
               key=lambda i: (line[i][0] - c[0]) ** 2 + ((line[i][1] - c[1]) * cos_lat) ** 2)


def _clean_points(day):
    """
    Day waypoints in driving order, without points lacking coordinates or repeating the
    previous one.

    The position in the list is the source of truth for origin (first) and destination
    (last) — the rest of the app (insert_in_order, add_attraction, campsite change)
    edits the list by position, and "order" can be missing (stops from add_route_stop)
    or not match the route (plan_route stores attractions before via points, but
    Directions drives via first). The points between are put in the order the route
    passes them: nearest vertex of the decoded route_polyline, ties keep the list order.
    Without a polyline the list order is kept.
    """
    pts = [{**w, "_c": c} for w in (day.get("waypoints") or []) for c in [_coords(w)] if c]
    if len(pts) > 2:
        line = _line(day)
        if line:
            inner = sorted(enumerate(pts[1:-1]),
                           key=lambda ip: (_position_on_line(line, ip[1]["_c"]), ip[0]))
            pts = [pts[0], *(p for _, p in inner), pts[-1]]

    kept = []
    last = len(pts) - 1
    for i, p in enumerate(pts):
        if kept and _distance_m(kept[-1]["_c"], p["_c"]) < DUPLICATE_RADIUS_M:
            # Same place twice in a row: the destination always stays (it's the last point
            # of the day), and a meaningful point wins over a via.
            if (i == last and len(kept) > 1) or (
                    kept[-1].get("type") == "via" and p.get("type") != "via" and len(kept) > 1):
                kept[-1] = p
            continue
        kept.append(p)
    return kept


def _evenly(items, k):
    """k items spread evenly along the list (order kept)."""
    n = len(items)
    if k >= n:
        return list(items)
    if k <= 0:
        return []
    return [items[int((i + 0.5) * n / k)] for i in range(k)]


def _public(p):
    return {k: v for k, v in p.items() if k != "_c"}


def day_nav_points(day, max_stops=None):
    """
    Pick the points to navigate a day through.

    origin = first point, destination = last point (camping / end). The points between
    become stops: attraction / waypoint / camping are kept first; "via" points fill the
    remaining room, spread evenly along the route. Points without lat/lng and a point
    < ~50 m from the previous one are skipped.

    Args:
        day: a daily schedule dict ({"waypoints": [...], ...}).
        max_stops: limit of intermediate stops (None = no limit). If even the priority
            points don't fit, they are thinned evenly too.

    Returns:
        {"origin": wp | None, "destination": wp, "stops": [wp], "dropped": [wp]}
        A single-point day has origin None (navigation starts from where you are).

    Raises:
        NavExportError: stay / rest day, or no waypoint with coordinates.
    """
    if is_stay_day(day):
        raise NavExportError("This is a stay / rest day — there is no driving to navigate.")
    pts = _clean_points(day)
    if not pts:
        raise NavExportError("This day has no waypoints with coordinates.")
    if len(pts) == 1:
        return {"origin": None, "destination": _public(pts[0]), "stops": [], "dropped": []}

    middle = list(enumerate(pts[1:-1]))  # (index, point) keeps the route order
    priority = [ip for ip in middle if ip[1].get("type") != "via"]
    vias = [ip for ip in middle if ip[1].get("type") == "via"]

    if max_stops is None:
        chosen = middle
    else:
        budget = max(0, int(max_stops))
        if len(priority) >= budget:
            chosen = _evenly(priority, budget)
        else:
            chosen = priority + _evenly(vias, budget - len(priority))
    chosen_idx = {i for i, _ in chosen}

    return {
        "origin": _public(pts[0]),
        "destination": _public(pts[-1]),
        "stops": [_public(p) for i, p in middle if i in chosen_idx],
        "dropped": [_public(p) for i, p in middle if i not in chosen_idx],
    }


# ── Google Maps link ──────────────────────────────────────────

def _latlng(wp):
    return f"{float(wp['lat']):.6f},{float(wp['lng']):.6f}"


def google_maps_url(day, max_waypoints=MAPS_MAX_WAYPOINTS):
    """
    A Google Maps directions link for the day (Maps URLs API, no key needed):
    https://www.google.com/maps/dir/?api=1&origin=LAT,LNG&destination=LAT,LNG
        &waypoints=LAT,LNG|LAT,LNG&travelmode=driving

    Coordinates, not labels (labels can be ambiguous). Values are URL-encoded
    ("," → %2C, "|" → %7C), as the docs ask.

    Waypoint limit (docs, checked 2026-12): "up to three waypoints supported on mobile
    browsers, and a maximum of nine waypoints supported otherwise" (desktop browsers and
    the Google Maps app). Default 9; pass max_waypoints=3 for links opened in a mobile
    browser. Nine coordinate waypoints keep the URL far below the 2,048-character limit.

    Raises:
        NavExportError: see day_nav_points.
    """
    pts = day_nav_points(day, max_stops=min(int(max_waypoints), MAPS_MAX_WAYPOINTS))
    params = {"api": "1"}
    if pts["origin"]:
        params["origin"] = _latlng(pts["origin"])
    params["destination"] = _latlng(pts["destination"])
    if pts["stops"]:
        params["waypoints"] = "|".join(_latlng(w) for w in pts["stops"])
    params["travelmode"] = "driving"
    return "https://www.google.com/maps/dir/?" + urlencode(params, quote_via=quote, safe="")


# ── GPX ───────────────────────────────────────────────────────

def _el(parent, tag, text=None, **attrs):
    e = ET.SubElement(parent, f"{{{GPX_NS}}}{tag}", attrs)
    if text is not None:
        e.text = str(text)
    return e


def _gpx_root(name):
    ET.register_namespace("", GPX_NS)
    root = ET.Element(f"{{{GPX_NS}}}gpx", {"version": "1.1", "creator": "VW California Trip Planner"})
    meta = _el(root, "metadata")
    _el(meta, "name", name)
    return root


def _add_wpts(root, day, prev=None):
    """
    <wpt> for every point worth seeing on a device — everything but "via" shape points.
    `prev` = the last (lat, lng) written (skips the same campsite as end of one day and
    start of the next). Returns the last (lat, lng) written.
    """
    for wp in _clean_points(day):
        if wp.get("type") == "via":
            continue
        if prev and _distance_m(prev, wp["_c"]) < DUPLICATE_RADIUS_M:
            continue
        prev = wp["_c"]
        lat, lng = wp["_c"]
        w = _el(root, "wpt", lat=f"{lat:.6f}", lon=f"{lng:.6f}")
        _el(w, "name", wp.get("label") or wp.get("type") or "Point")
        if wp.get("type"):
            _el(w, "type", wp["type"])
    return prev


def _track_points(day):
    """Full route geometry from the encoded polyline ([] when missing / broken)."""
    return _line(day)


def _add_trkseg(trk, coords):
    seg = _el(trk, "trkseg")
    for lat, lng in coords:
        _el(seg, "trkpt", lat=f"{lat:.6f}", lon=f"{lng:.6f}")


def _add_rte(root, name, day):
    rte = _el(root, "rte")
    _el(rte, "name", name)
    for wp in _clean_points(day):
        lat, lng = wp["_c"]
        rp = _el(rte, "rtept", lat=f"{lat:.6f}", lon=f"{lng:.6f}")
        _el(rp, "name", wp.get("label") or wp.get("type") or "Point")


def _to_xml(root):
    return ET.tostring(root, encoding="unicode", xml_declaration=True) + "\n"


def _day_name(trip, day):
    title = (trip or {}).get("title") or "VW trip"
    return f"{title} — Day {day.get('day_number', '')}".strip()


def day_gpx(trip, day):
    """
    GPX 1.1 for one day: <wpt> for start / attractions / stops / camping / end (no "via"),
    and a <trk> with the full route from route_polyline. Without a polyline: a <rte>
    through the day's points instead. Labels are XML-escaped by ElementTree.

    Raises:
        NavExportError: stay / rest day, or no waypoint with coordinates.
    """
    if is_stay_day(day):
        raise NavExportError("This is a stay / rest day — there is no driving to export.")
    if not _clean_points(day):
        raise NavExportError("This day has no waypoints with coordinates.")
    name = _day_name(trip, day)
    root = _gpx_root(name)
    _add_wpts(root, day)
    track = _track_points(day)
    if track:
        trk = _el(root, "trk")
        _el(trk, "name", name)
        _add_trkseg(trk, track)
    else:
        _add_rte(root, name, day)
    return _to_xml(root)


def trip_gpx(trip):
    """
    GPX 1.1 for the whole trip: <wpt> of every driving day, and one <trk> with a segment
    per driving day (polyline, or the day's points when there is none). Stay days are skipped.

    Raises:
        NavExportError: no driving day with coordinates.
    """
    title = (trip or {}).get("title") or "VW trip"
    root = _gpx_root(title)
    days = [d for d in (trip or {}).get("daily_schedules") or []
            if not is_stay_day(d) and _clean_points(d)]
    if not days:
        raise NavExportError("This trip has no driving days to export.")
    prev = None
    for d in days:
        prev = _add_wpts(root, d, prev)
    trk = _el(root, "trk")
    _el(trk, "name", title)
    for d in days:
        _add_trkseg(trk, _track_points(d) or [p["_c"] for p in _clean_points(d)])
    return _to_xml(root)


# ── Light DB read ─────────────────────────────────────────────

def load_trip_for_nav(trip_id):
    """
    Trip + day schedules with only what navigation needs (no campsite search, no photos).

    Returns:
        {"id", "user_id", "title", "daily_schedules": [{"day_number", "date", "waypoints",
        "route_polyline"}]}, or None when the trip doesn't exist / the id isn't a UUID.
    """
    try:
        uuid.UUID(str(trip_id))
    except ValueError:
        return None
    from sqlalchemy import text
    from tools.db import get_engine

    with get_engine().connect() as conn:
        row = conn.execute(
            text("SELECT id, user_id, title FROM trips WHERE id = :tid"), {"tid": str(trip_id)}
        ).fetchone()
        if not row:
            return None
        rows = conn.execute(
            text("SELECT day_number, schedule_date, waypoints, route_polyline "
                 "FROM daily_schedules WHERE trip_id = :tid ORDER BY day_number ASC"),
            {"tid": str(trip_id)},
        ).fetchall()
    return {
        "id": str(row[0]),
        "user_id": str(row[1]) if row[1] else None,
        "title": row[2],
        "daily_schedules": [{
            "day_number": r[0],
            "date": str(r[1]) if r[1] else "",
            "waypoints": r[2] if isinstance(r[2], list) else json.loads(r[2] or "[]"),
            "route_polyline": r[3],
        } for r in rows],
    }


def find_day(trip, day_number):
    """The schedule with this day_number, or None."""
    return next((d for d in (trip or {}).get("daily_schedules") or []
                 if d.get("day_number") == day_number), None)
