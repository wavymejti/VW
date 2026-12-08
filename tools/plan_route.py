"""
Route planning tool for the VW California AI Trip Planner.

Generates a multi-day driving itinerary with waypoints,
campground stops, daily schedules, and precise route polylines.

See: architecture/routing_sop.md
"""

import math
import uuid
from datetime import datetime, timedelta

from tools.db import get_engine
from tools.maps_client import get_client as get_maps_client
from tools.search_campings import search_campings
from tools.get_weather import get_weather_forecast

from sqlalchemy import text


def _haversine_distance(lat1, lon1, lat2, lon2):
    """Calculate great-circle distance between two points in kilometers."""
    r = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(dlon / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return r * c


def _normalize_waypoints(waypoints, client=None):
    """
    Normalize waypoints into a list of dicts with label, lat, lng.
    Geocodes via Google Maps API if lat/lng are missing.
    """
    if not waypoints:
        return []
    if isinstance(waypoints, (str, dict)):
        waypoints = [waypoints]

    normalized = []
    for item in waypoints:
        if not item:
            continue
        if isinstance(item, str):
            label = item.strip()
            lat, lng, place_id = None, None, None
            notes = None
            emoji = "📍"
            color = "#001E50"
            category_label = "Punkt na trasie"
        elif isinstance(item, dict):
            label = item.get("label") or item.get("name") or "Waypoint"
            lat = item.get("lat")
            lng = item.get("lng")
            place_id = item.get("place_id")
            notes = item.get("notes")
            emoji = item.get("emoji") or "📍"
            color = item.get("color") or "#001E50"
            category_label = item.get("category_label") or "Punkt na trasie"
        else:
            continue

        if (lat is None or lng is None) and client and label:
            try:
                res = client.geocode(label)
                if res:
                    loc = res[0]["geometry"]["location"]
                    lat, lng = loc["lat"], loc["lng"]
                    place_id = place_id or res[0].get("place_id")
                    if not label or label == "Waypoint":
                        label = res[0].get("formatted_address", label)
            except Exception as e:
                print(f"Failed to geocode waypoint '{label}': {e}")

        if lat is not None and lng is not None:
            normalized.append({
                "label": label,
                "lat": float(lat),
                "lng": float(lng),
                "place_id": place_id,
                "type": "attraction",
                "emoji": emoji,
                "color": color,
                "category_label": category_label,
                "notes": notes,
            })
    return normalized


def _ensure_coords(place, client=None):
    """
    Return {label, lat, lng} for a place given as a dict or a plain name.
    Geocodes via Google Maps when lat/lng are missing. Returns None if it can't.
    """
    if not place:
        return None
    if isinstance(place, str):
        place = {"label": place}
    if not isinstance(place, dict):
        return None
    label = place.get("label") or place.get("name")
    lat, lng = place.get("lat"), place.get("lng")
    if (lat is None or lng is None) and client and label:
        try:
            res = client.geocode(label)
            if res:
                loc = res[0]["geometry"]["location"]
                lat, lng = loc["lat"], loc["lng"]
        except Exception as e:
            print(f"Failed to geocode '{label}': {e}")
    if lat is None or lng is None:
        return None
    out = dict(place)
    out["label"] = label or f"{float(lat):.4f},{float(lng):.4f}"
    out["lat"], out["lng"] = float(lat), float(lng)
    return out


def _normalize_overnight_stops(overnight_stops, client=None):
    """
    Normalize the requested overnight places (in travel order).

    Returns:
        tuple: (resolved stops [{label, lat, lng}], labels that could not be located)
    """
    if not overnight_stops:
        return [], []
    if isinstance(overnight_stops, (str, dict)):
        overnight_stops = [overnight_stops]
    resolved, failed = [], []
    for item in overnight_stops:
        place = _ensure_coords(item, client)
        if place:
            resolved.append({"label": place["label"], "lat": place["lat"], "lng": place["lng"],
                             **({"seq": place["seq"]} if "seq" in place else {})})
        else:
            failed.append(item.get("label") if isinstance(item, dict) else str(item))
    return resolved, failed


def _apply_overnight_stops(points, stops):
    """
    Put the requested overnight places in place of the interpolated day ends.

    Each stop (kept in the given travel order) replaces the nearest still-free
    interpolated point, keeping days in order; leftover days stay interpolated.
    Requires len(points) >= len(stops).
    """
    if not stops:
        return points
    points = list(points)
    last = -1
    for i, stop in enumerate(stops):
        remaining = len(stops) - i - 1
        candidates = range(last + 1, len(points) - remaining)
        best = min(
            candidates,
            key=lambda k: _haversine_distance(
                points[k]["lat"], points[k]["lng"], stop["lat"], stop["lng"]
            ),
        )
        points[best] = {
            "label": stop["label"],
            "lat": stop["lat"],
            "lng": stop["lng"],
            "requested_overnight": True,
        }
        if stop.get("stay_days"):
            points[best]["stay_days"] = stop["stay_days"]
        last = best
    return points


def _normalize_stays(stays, client, destination):
    """
    Normalize requested stays (full days without driving at one place).

    stays: list of {"label": str|None, "days": int} (or "nights"); a stay without a
    label, or at the destination (same name or within 30 km), is a stay at the
    destination / turnaround point.

    Returns:
        tuple: (destination_days, [intermediate stays {label, lat, lng, stay_days}], failed labels)
    """
    if not stays:
        return 0, [], []
    if isinstance(stays, (str, dict)):
        stays = [stays]
    dest_days, places, failed = 0, [], []
    dest_label = (destination.get("label") or "").strip().casefold()
    for item in stays:
        if isinstance(item, str):
            item = {"label": item}
        if not isinstance(item, dict):
            continue
        try:
            days = int(item.get("days") or item.get("nights") or 1)
        except (TypeError, ValueError):
            days = 1
        days = max(1, min(days, 60))
        label = (item.get("label") or "").strip()
        if not label or label.casefold() == dest_label:
            dest_days += days
            continue
        place = _ensure_coords(item if item.get("lat") is not None else label, client)
        if place is None:
            failed.append(label)
            continue
        if _haversine_distance(place["lat"], place["lng"], destination["lat"], destination["lng"]) <= 30:
            dest_days += days
            continue
        places.append({"label": place["label"], "lat": place["lat"], "lng": place["lng"],
                       "stay_days": days, **({"seq": item["seq"]} if "seq" in item else {})})
    return dest_days, places, failed


def _route_position(legs, lat, lng):
    """Index of the route step nearest to a point (orders stops along the route)."""
    best_d, best_i, i = float("inf"), 0, 0
    for leg in legs:
        for step in leg.get("steps", []):
            i += 1
            loc = step.get("end_location") or {}
            if loc.get("lat") is None:
                continue
            d = _haversine_distance(loc["lat"], loc["lng"], lat, lng)
            if d < best_d:
                best_d, best_i = d, i
    return best_i


_OFFICE_WORDS = ("siège", "siege social", "head office", "headquarters", "hauptsitz",
                 "zentrale", "verwaltung", "biuro", "bureau", "office")
_STAY_SPOT_CODES = {"C", "ACC_P", "ACC_PR"}  # park4night: campsite, paid / private motorhome area


def _is_proper_campsite(option):
    """A campsite / paid motorhome area, not a parking spot (park4night spots cached
    in the DB lose their type code, so the name is checked too)."""
    if option.get("source") != "park4night":
        return True
    if option.get("spot_code") in _STAY_SPOT_CODES:
        return True
    name = (option.get("name") or "").lower()
    return any(w in name for w in ("camping", "campsite", "camp ", "kamp", "campingplatz",
                                   "wohnmobilstellplatz", "aire de camping"))


def _pick_campsite(options, long_stay=False):
    """
    Choose the night's campsite from search results (nearest first).

    Company offices tagged as campgrounds are skipped. For a stay of one or more
    days a real campsite / paid motorhome area beats a street parking spot.

    Returns:
        tuple: (campsite or None, True if a stay had to use a non-campsite spot)
    """
    if not options:
        return None, False
    good = [o for o in options
            if not any(w in (o.get("name") or "").lower() for w in _OFFICE_WORDS)] or options
    if long_stay:
        proper = [o for o in good if _is_proper_campsite(o)]
        if proper:
            return proper[0], False
        return good[0], True
    return good[0], False


def _stay_day(anchor, kind, date_str, weather, is_return):
    """A day spent at one place: no driving, one 'stay' waypoint at that night's campsite."""
    camp = anchor.get("overnight_camping")
    place = camp or anchor["waypoints"][-1]
    label = place.get("name") or place.get("label") or "Stay"
    return {
        "id": str(uuid.uuid4()),
        "day_number": 0,
        "date": date_str,
        "driving_hours": 0.0,
        "driving_km": 0.0,
        "waypoints": [{
            "order": 1,
            "type": "stay",
            "stay_kind": kind,
            "label": label,
            "lat": place["lat"],
            "lng": place["lng"],
            "place_id": place.get("place_id"),
        }],
        "overnight_camping": camp,
        "overnight_options": [],
        "route_polyline": None,
        "weather": weather if weather and weather.get("status") == "success" else None,
        "is_return": is_return,
        "stay": True,
        "stay_kind": kind,
    }


def _overnight_setting_for_day(preferences, day_num):
    """
    The requested surroundings for the night after `day_num` ("by a lake", "forest"...).

    preferences: list of {"setting": str, "day_number": int|None} or plain strings
    (a plain string / missing day_number applies to every night). A day-specific
    entry wins over a general one.
    """
    if not preferences:
        return None
    if isinstance(preferences, (str, dict)):
        preferences = [preferences]
    general = None
    for pref in preferences:
        if isinstance(pref, str):
            general = general or pref.strip() or None
            continue
        if not isinstance(pref, dict):
            continue
        setting = (pref.get("setting") or pref.get("near") or "").strip()
        if not setting:
            continue
        day = pref.get("day_number")
        if day is None:
            general = general or setting
        else:
            try:
                if int(day) == day_num:
                    return setting
            except (TypeError, ValueError):
                continue
    return general


def _find_overnight_by_setting(lat, lng, setting, radius_km=50):
    """
    Campsites matching the requested surroundings (e.g. "by a lake") near a point,
    via a Places text search; nearest first, only campsites / RV parks within radius_km.
    """
    from tools.maps_client import maps_allows, places_text_basic, get_client as maps_client

    if not maps_allows("places"):
        return []
    query = f"campsite {setting}".strip()
    try:
        if maps_allows("places_rich"):
            res = maps_client().places(query=query, location=(lat, lng), radius=radius_km * 1000)
        else:
            res = places_text_basic(query, lat=lat, lng=lng,
                                    radius_m=radius_km * 1000, max_results=10)
    except Exception as e:
        print(f"[plan_route] themed campsite search failed ({query!r}): {e}")
        return []

    found = []
    for place in res.get("results", []):
        loc = (place.get("geometry") or {}).get("location") or {}
        if loc.get("lat") is None or loc.get("lng") is None:
            continue
        name = place.get("name") or ""
        types = place.get("types") or []
        if not ({"campground", "rv_park"} & set(types) or "camp" in name.lower()):
            continue
        dist = _haversine_distance(lat, lng, loc["lat"], loc["lng"])
        if dist > radius_km:
            continue
        found.append({
            "id": None,
            "name": name,
            "lat": loc["lat"],
            "lng": loc["lng"],
            "place_id": place.get("place_id"),
            "address": place.get("vicinity") or place.get("formatted_address"),
            "rating": place.get("rating"),
            "photos": [],
            "source": "google_maps",
            "distance_km": round(dist, 1),
            "setting": setting,
        })
    found.sort(key=lambda c: c["distance_km"])
    return found


MAX_VIA_POINTS = 20
# Routes never use a ferry (tools/maps_client.get_client): a place reachable only by sea gets this.
NO_ROAD_ROUTE_MESSAGE = ("No route found between origin and destination by road (trips never use a "
                         "ferry, so an island or a place across the sea can't be reached).")
# A day this much over max_daily_drive_hours (7.5 h at 6 h): re-plan with a day more, if allowed.
LONG_DAY_FACTOR = 1.25
MAX_LONG_DAY_RETRIES = 2
# Google Directions takes at most 25 waypoints per request (pass-through ones included).
MAX_DIRECTIONS_WAYPOINTS = 23


def thin_via(waypoints, limit=MAX_DIRECTIONS_WAYPOINTS):
    """Drop every other pass-through point until the waypoints fit Google's limit; stops stay."""
    out = list(waypoints)
    while len(out) > limit:
        vias = [i for i, w in enumerate(out) if (w.get("type") == "via" if isinstance(w, dict) else False)]
        if len(vias) < 2:
            break
        drop = set(vias[1::2])
        out = [w for i, w in enumerate(out) if i not in drop]
    return out


# Drawn lines cross fields, forests and lakes: a pass-through point Google can't reach makes the
# whole Directions request ZERO_RESULTS (logs/chat.jsonl 24.11-02.12: Šumava, Bayerischer Wald,
# Schwalmtal...). Such points are found and left out instead of failing the route.
MAX_DROPPED_VIA = 4          # more bad points than this: the line is not usable, say so
MAX_VIA_REPAIR_CALLS = 20    # extra Directions calls at most (only when a route already failed): ~6 per bad point
OFF_ROAD_SHARE_WARN = 0.35   # this share of the line's points left out: tell the user clearly


def _is_via(w):
    return isinstance(w, str) and w.startswith("via:")


def _via_point(w):
    lat, lng = w[4:].split(",")
    return {"lat": float(lat), "lng": float(lng)}


def directions_skipping_bad_via(client, kwargs, max_drops=MAX_DROPPED_VIA, max_calls=MAX_VIA_REPAIR_CALLS,
                                log_label="directions"):
    """
    client.directions(**kwargs), leaving out pass-through points ("via:lat,lng" in
    kwargs["waypoints"]) that Google can't route through. Stops (other waypoints) always stay.

    Cost: no extra call when the route works. On ZERO_RESULTS: one call without any via point
    (still nothing: the ends or stops are the problem, give up), then for each bad point a
    binary search over growing prefixes of the via points (~log2(n) calls) and one call with
    the rest; at most `max_drops` points left out and `max_calls` extra calls.

    Returns:
        (directions, dropped): Google's routes ([] if no route) and the via points left out
        ([{"lat", "lng"}], in drawing order).
    """
    waypoints = list(kwargs.get("waypoints") or [])
    first = client.directions(**kwargs)
    via_pos = [i for i, w in enumerate(waypoints) if _is_via(w)]
    if first or not via_pos:
        return first, []

    calls = 0

    def run(keep):
        nonlocal calls
        calls += 1
        keep = set(keep)
        wps = [w for i, w in enumerate(waypoints) if not _is_via(w) or i in keep]
        kw = {k: v for k, v in kwargs.items() if k != "waypoints"}
        if wps:
            kw["waypoints"] = wps
        return client.directions(**kw)

    print(f"[{log_label}] Google ZERO_RESULTS with {len(via_pos)} via point(s), "
          f"{kwargs.get('origin')} -> {kwargs.get('destination')}: looking for off-road points")
    if not run([]):
        print(f"[{log_label}] no route even without the via points")
        return [], []

    good, rest, dropped = [], list(via_pos), []
    while rest and len(dropped) < max_drops and calls < max_calls:
        lo, hi = 0, len(rest)       # good + rest[:lo] routes, good + rest[:hi] does not
        while hi - lo > 1 and calls < max_calls:
            mid = (lo + hi) // 2
            if run(good + rest[:mid]):
                lo = mid
            else:
                hi = mid
        if hi - lo > 1:
            break                   # out of calls before the bad point was found
        dropped.append(rest[hi - 1])
        good, rest = good + rest[:hi - 1], rest[hi:]
        if calls >= max_calls:
            break
        routed = run(good + rest)
        if routed:
            points = [_via_point(waypoints[i]) for i in dropped]
            print(f"[{log_label}] left out {len(points)} off-road via point(s): {points} ({calls} extra calls)")
            return routed, points
    print(f"[{log_label}] gave up after {calls} extra calls, {len(dropped)} bad point(s) found")
    return [], [_via_point(waypoints[i]) for i in dropped]


# A drawn point Google can reach, but only by a long detour (a mountain range without a road
# across, a pass closed in winter): logs/chat.jsonl index 178, Brezovica -> Venice lagoon, three
# points in the Julian Alps made the route 937 km for a 346 km line (Bled -> Kobarid 352 km).
# Measured on the real routes (route km between a point's neighbours / straight km through it):
# those three 4.8, 7.2 and 9.5 (127-281 km extra); five good drawings (index 172, 173, 175, 176)
# at most 2.14 (but up to 215 km extra on long segments) -> both conditions.
DETOUR_RATIO = 4.0
DETOUR_EXCESS_KM = 100
MAX_DETOUR_VIA = 4
# Without them the route must be clearly shorter to be taken (178: 937 -> 726 km = 0.78; the rest
# of the line still crosses the Alps, so not much shorter than that).
DETOUR_ACCEPT_SHARE = 0.85


def _route_path(legs):
    """Points along the route ([{"lat", "lng", "km"}]) from its steps' polylines."""
    pts, prev = [], None
    for leg in legs or []:
        for step in leg.get("steps") or []:
            for p in _step_geometry(step, prev or step.get("start_location") or step["end_location"]):
                pts.append(p)
                prev = p
    out, km = [], 0.0
    for i, p in enumerate(pts):
        if i:
            km += _haversine_distance(pts[i - 1]["lat"], pts[i - 1]["lng"], p["lat"], p["lng"])
        out.append({"lat": p["lat"], "lng": p["lng"], "km": km})
    return out


def detour_via_points(legs, anchors, via_index, ratio=DETOUR_RATIO, excess_km=DETOUR_EXCESS_KM,
                      max_points=MAX_DETOUR_VIA):
    """
    Pass-through points the route reaches only by a long detour. No Google call: the route
    (legs) is measured between each point's neighbours in `anchors` (start, points in order,
    end) and compared with the straight line through the point.

    Args:
        anchors: [{"lat", "lng"}] in route order; via_index: which of them are pass-through
            points that may be left out (positions in `anchors`).
    Returns:
        [position in anchors], the worst first, at most `max_points`.
    """
    path = _route_path(legs)
    if len(path) < 2 or len(anchors) < 3:
        return []
    # Nearest route point of each anchor, never going back along the route.
    pos, start = [], 0
    for a in anchors:
        coslat = math.cos(math.radians(a["lat"]))
        best = min(range(start, len(path)),
                   key=lambda i: (path[i]["lat"] - a["lat"]) ** 2 + ((path[i]["lng"] - a["lng"]) * coslat) ** 2)
        pos.append(best)
        start = best
    found = []
    for i in via_index:
        if not 0 < i < len(anchors) - 1:
            continue
        along = path[pos[i + 1]]["km"] - path[pos[i - 1]]["km"]
        straight = sum(_haversine_distance(x["lat"], x["lng"], y["lat"], y["lng"])
                       for x, y in ((anchors[i - 1], anchors[i]), (anchors[i], anchors[i + 1])))
        if straight > 0 and along / straight >= ratio and along - straight >= excess_km:
            found.append((along - straight, i))
    return [i for _, i in sorted(found, reverse=True)[:max_points]]


def detour_warning(skipped):
    if not skipped:
        return None
    n = len(skipped)
    return (f"Skipped {n} point{'s' if n > 1 else ''} of the drawn line that cross{'es' if n == 1 else ''} "
            "an area without a direct road (the route would make a long detour).")


def _route_km(directions):
    return sum(l["distance"]["value"] for l in directions[0].get("legs", [])) / 1000 if directions else 0


def directions_without_detours(client, kwargs, directions, anchors, via_index, log_label="directions"):
    """
    After a route along a drawn line was found: leave out the points it reaches only by a long
    detour (detour_via_points) and ask Google once more. The new route is taken only when it is
    clearly shorter (DETOUR_ACCEPT_SHARE). Cost: no call without such points, one with them.

    Args:
        kwargs: the Directions request that gave `directions`; its waypoints hold the points of
            `anchors[1:-1]` in the same order.
    Returns:
        (directions, skipped positions in anchors)
    """
    bad = detour_via_points(directions[0].get("legs") if directions else [], anchors, via_index)
    if not bad:
        return directions, []
    drop = {f"{anchors[i]['lat']},{anchors[i]['lng']}" for i in bad}
    wps = [w for w in kwargs.get("waypoints") or [] if (w[4:] if _is_via(w) else w) not in drop]
    retry = client.directions(**{**kwargs, "waypoints": wps})
    old_km, new_km = _route_km(directions), _route_km(retry)
    if retry and new_km <= old_km * DETOUR_ACCEPT_SHARE:
        print(f"[{log_label}] left out {len(bad)} detour point(s): {old_km:.0f} -> {new_km:.0f} km")
        return retry, sorted(bad)
    print(f"[{log_label}] detour point(s) {sorted(bad)} kept: without them {new_km:.0f} km "
          f"(was {old_km:.0f} km)")
    return directions, []


def off_road_warning(dropped, total):
    """User-facing note on drawn points left out (None if none were)."""
    if not dropped:
        return None
    n = len(dropped)
    text = (f"Skipped {n} point{'s' if n > 1 else ''} of the drawn line that "
            f"{'are' if n > 1 else 'is'} off roads (Google finds no road there).")
    if total and n / total >= OFF_ROAD_SHARE_WARN:
        text += (f" That is {n} of {total} points: the route follows the drawing only roughly — "
                 "redraw it closer to roads if it matters.")
    return text


# ── A drawn line as a corridor, not a list of points to hit (Dec 2026) ──────────
# Tablet test 3 Dec (logs/chat.jsonl index 189-196): a pass-through point every ~10 km on a
# finger-drawn line pulled Google off the motorways onto the small roads next to it, with
# out-and-back spurs to points beside the road: Poznań -> Berlin 403 km / 8.7 h instead of
# ~270 km / 3 h; 2-14 spurs (2-61 km each) per trip. So for a line drawn on the map:
#   1. keep only the line's bends (Ramer-Douglas-Peucker, tolerance = the corridor width);
#   2. ask Google; where the route leaves the corridor around the line, add the line's point
#      that is farthest off (a few per round) and ask again;
#   3. a kept point the route reaches by an out-and-back spur is dropped and not used again;
#   4. of the routes asked for, the best is returned: fewest spur km, then the least straying.
# A straight line costs one request (as before, but with no points to hit); bends and
# corrections at most FIT_MAX_ROUTES requests and FIT_MAX_CALLS Directions calls in all
# (off-road points are still skipped by directions_skipping_bad_via inside a request). The
# long-detour check in _compute_total_route runs after the fit: one more call, only when it
# finds such points.
# Corridor checked on the real routes of index 189-194 (3 Dec): 12 km never settled (every line
# used all rounds, still on small roads); a finger line is not drawn that precisely.
FIT_CORRIDOR_SHARE = 0.04      # corridor half-width: 4% of the line's length,
FIT_CORRIDOR_MIN_KM = 20.0     # at least 20 km (a finger on a map of a country),
FIT_CORRIDOR_MAX_KM = 40.0     # at most 40 km (a line across Europe)
FIT_MAX_ROUTES = 4             # Directions requests for one line at most
FIT_MAX_CALLS = 12             # Directions calls for one line at most, off-road repairs included
FIT_ADD_PER_ROUND = 3          # line points added per correction round at most
FIT_SAMPLE_STEP_KM = 5.0       # the line is checked every 5 km at least (more apart on long lines)
FIT_PATH_STEP_KM = 1.0         # route resolution for the corridor check
SPUR_PATH_STEP_KM = 0.5        # route resolution for spurs
SPUR_MIN_KM = 4.0              # out-and-back at least this long (2 km each way) is a spur
SPUR_ARMS_KM = (2, 3, 5, 8, 12, 20, 30, 50)
SPUR_GAP_SHARE = 0.3           # the two arms stay at most 30% of the distance from the turn apart
SPUR_GAP_MIN_KM = 1.0          # (at least 1 km allowed: the route is sampled every 0.5 km),
SPUR_TIP_SHARE = 0.5           # and the turn is at least half an arm away from their ends
SPUR_ON_KM = 2.0               # a point whose nearest route point is on a spur (past its base, at
                               # most this far) is reached by it
SPUR_BASE_KM = 2.0             # the first / last 2 km of a spur are its base on the main road


def _km_between(a, b):
    return _haversine_distance(a["lat"], a["lng"], b["lat"], b["lng"])


def _flat(p, lat0):
    """Local plane (km) around latitude lat0 — good for distances of tens of km."""
    return p["lng"] * 111.32 * math.cos(math.radians(lat0)), p["lat"] * 110.57


def _segment_distance_km(p, a, b):
    """Distance (km) from point p to the segment a-b."""
    lat0 = (a["lat"] + b["lat"] + p["lat"]) / 3
    (px, py), (ax, ay), (bx, by) = _flat(p, lat0), _flat(a, lat0), _flat(b, lat0)
    dx, dy = bx - ax, by - ay
    seg2 = dx * dx + dy * dy
    t = 0.0 if seg2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _densify(points, step_km):
    """Points along a polyline at most step_km apart ([{"lat", "lng"}], ends kept)."""
    out = []
    for a, b in zip(points, points[1:]):
        out.append({"lat": a["lat"], "lng": a["lng"]})
        n = int(_km_between(a, b) // step_km)
        for k in range(1, n + 1):
            f = k / (n + 1)
            out.append({"lat": a["lat"] + (b["lat"] - a["lat"]) * f, "lng": a["lng"] + (b["lng"] - a["lng"]) * f})
    if points:
        out.append({"lat": points[-1]["lat"], "lng": points[-1]["lng"]})
    return out


def _with_km(points):
    out, km = [], 0.0
    for i, p in enumerate(points):
        if i:
            km += _km_between(points[i - 1], p)
        out.append({"lat": p["lat"], "lng": p["lng"], "km": km})
    return out


def _rdp(points, tol_km):
    """Indices of the points a Ramer-Douglas-Peucker simplification keeps (ends included)."""
    if len(points) < 3:
        return list(range(len(points)))
    keep, stack = {0, len(points) - 1}, [(0, len(points) - 1)]
    while stack:
        lo, hi = stack.pop()
        best, best_d = None, tol_km
        for i in range(lo + 1, hi):
            d = _segment_distance_km(points[i], points[lo], points[hi])
            if d > best_d:
                best, best_d = i, d
        if best is not None:
            keep.add(best)
            stack += [(lo, best), (best, hi)]
    return sorted(keep)


def line_corridor_km(line):
    """Half-width (km) of the corridor around a drawn line (line: [{"lat", "lng"}], ends included)."""
    length = sum(_km_between(a, b) for a, b in zip(line, line[1:]))
    return max(FIT_CORRIDOR_MIN_KM, min(FIT_CORRIDOR_MAX_KM, FIT_CORRIDOR_SHARE * length))


def _distances_to_path_km(points, path):
    """
    Distance (km) from each of `points` to the nearest point of the route (path densified to
    ~1 km, so the error is under 0.5 km). Local flat approximation around each point: only the
    nearest route points matter, and they are close.
    """
    import numpy as np
    if not path:
        return [float("inf")] * len(points)
    lat = np.fromiter((q["lat"] for q in path), float, len(path))
    lng = np.fromiter((q["lng"] for q in path), float, len(path))
    out = []
    for p in points:
        dx = (lng - p["lng"]) * 111.32 * math.cos(math.radians(p["lat"]))
        dy = (lat - p["lat"]) * 110.57
        out.append(float(np.sqrt((dx * dx + dy * dy).min())))
    return out


def _route_spurs(path):
    """
    Out-and-back stretches of a route: it turns round and comes back the same way.

    For every route point t and arm length a: the points k km before and after t lie close
    together for k = a/4, a/2, 3a/4 and a (<= SPUR_GAP_SHARE x k, at least SPUR_GAP_MIN_KM),
    while t itself is far from the arm's ends (>= SPUR_TIP_SHARE x a) — a long, thin loop.
    The tip-far condition keeps mountain hairpins out (their ends come close too, but the turn
    is not far from them).

    Args:
        path: route points with "km" (_with_km), about SPUR_PATH_STEP_KM apart.
    Returns:
        [(lo, hi, length km)]: index range of each spur on the path, longest first, no overlaps.
    """
    import bisect
    kms = [q["km"] for q in path]

    def side_by_side(t, arm):
        """The way in and the way out run next to each other all along the arm (not only at its
        ends: around a junction the main road comes close to itself too, e.g. at Longarone)."""
        for f in (0.25, 0.5, 0.75, 1.0):
            k = arm * f
            i = bisect.bisect_right(kms, kms[t] - k) - 1
            j = bisect.bisect_left(kms, kms[t] + k)
            if _km_between(path[i], path[j]) > max(SPUR_GAP_SHARE * k, SPUR_GAP_MIN_KM):
                return False
        return True

    def extent(t):
        """How far (km) the way in and out stay together on both sides of the turn t: walked out
        in SPUR_PATH_STEP_KM steps while they are within SPUR_GAP_MIN_KM. Past the spur's base
        the main road goes off both ways, so this ends at the junction (not at an arm length)."""
        k = 0.0
        while True:
            nk = k + SPUR_PATH_STEP_KM
            i = bisect.bisect_right(kms, kms[t] - nk) - 1
            j = bisect.bisect_left(kms, kms[t] + nk)
            if i < 0 or j >= len(path) or _km_between(path[i], path[j]) > SPUR_GAP_MIN_KM:
                return k
            k = nk

    cands = []
    for t in range(1, len(path) - 1):
        found = False
        for arm in SPUR_ARMS_KM:
            lo = bisect.bisect_right(kms, kms[t] - arm) - 1
            hi = bisect.bisect_left(kms, kms[t] + arm)
            if lo < 0 or hi >= len(path):
                break
            a, b = path[lo], path[hi]
            if not side_by_side(t, arm):
                continue
            mid = {"lat": (a["lat"] + b["lat"]) / 2, "lng": (a["lng"] + b["lng"]) / 2}
            if _km_between(path[t], mid) >= SPUR_TIP_SHARE * arm:
                found = True
                break
        if found:
            half = extent(t)                 # the real turn gives the longest stretch together
            if 2 * half >= SPUR_MIN_KM:
                lo = bisect.bisect_right(kms, kms[t] - half) - 1
                hi = bisect.bisect_left(kms, kms[t] + half)
                cands.append((max(lo, 0), min(hi, len(path) - 1), 2 * half))
    spurs = []
    for lo, hi, length in sorted(cands, key=lambda c: -c[2]):
        if all(hi < s_lo or lo > s_hi for s_lo, s_hi, _ in spurs):
            spurs.append((lo, hi, length))
    return spurs


def spur_points(legs, points):
    """
    Which of `points` (a drawn line's pass-through points) the route reaches by an out-and-back
    spur: the point lies on a stretch where the route turns round and comes back the same way —
    at the spur's tip, or on its way in (Google may go past the point to turn round further on:
    Bylin -> Venezia 3 Dec, the point in the Zoldo valley, the turn 8 km on in Forno di Zoldo).
    Points near the spur's base on the main road don't count. No Google call.

    Returns:
        [(position in points, spur length km)], only spurs of at least SPUR_MIN_KM.
    """
    path = _with_km(_densify(_route_path(legs), SPUR_PATH_STEP_KM))
    if len(path) < 3 or not points:
        return []
    spurs = [s for s in _route_spurs(path) if s[2] >= SPUR_MIN_KM]
    if not spurs:
        return []
    found = []
    for n, p in enumerate(points):
        # Where the route comes nearest to the point: a point the route passes anyway (on the
        # main road, e.g. at the junction where the spur starts) is not the spur's cause.
        coslat = math.cos(math.radians(p["lat"]))
        j = min(range(len(path)),
                key=lambda i: (path[i]["lat"] - p["lat"]) ** 2 + ((path[i]["lng"] - p["lng"]) * coslat) ** 2)
        if _km_between(p, path[j]) > SPUR_ON_KM:
            continue
        for lo, hi, length in spurs:
            if path[j]["km"] - path[lo]["km"] >= SPUR_BASE_KM and path[hi]["km"] - path[j]["km"] >= SPUR_BASE_KM:
                found.append((n, length))
                break
    return found


def directions_without_spurs(client, kwargs, directions, log_label="directions"):
    """
    After a route with a drawn line's pass-through points ("via:" in kwargs["waypoints"]):
    leave out the points it reaches by an out-and-back spur (spur_points) and ask Google once
    more. Stops (other waypoints) always stay. The new route is taken only when it is shorter.

    A day is asked for on its own (from the night before), so Google may reach a point by a
    spur there even if the whole route did not (Bylin -> Venezia, 3 Dec: day 3 went 24 km up
    to Forno di Zoldo and back for a point near Longarone). Cost: none without a spur, one call
    with spurs.

    Returns:
        (directions, dropped): the route to use and the points left out ([{"lat", "lng"}]).
    """
    wps = list(kwargs.get("waypoints") or [])
    via = [(i, _via_point(w)) for i, w in enumerate(wps) if _is_via(w)]
    if not directions or not via:
        return directions, []
    found = spur_points(directions[0].get("legs") or [], [p for _, p in via])
    if not found:
        return directions, []
    drop = {via[pos][0] for pos, _ in found}
    rest = [w for i, w in enumerate(wps) if i not in drop]
    kw = {k: v for k, v in kwargs.items() if k != "waypoints"}
    if rest:
        kw["waypoints"] = rest
    retry = client.directions(**kw)
    old_km, new_km = _route_km(directions), _route_km(retry)
    if retry and new_km < old_km:
        dropped = [via[pos][1] for pos, _ in found]
        print(f"[{log_label}] left out {len(dropped)} point(s) reached by a spur: {old_km:.0f} -> {new_km:.0f} km")
        return retry, dropped
    print(f"[{log_label}] spur point(s) kept: without them {new_km:.0f} km (was {old_km:.0f} km)")
    return directions, []


def fit_line_to_roads(client, kwargs, line, log_label="drawn line"):
    """
    A route that keeps to the corridor around a drawn line without having to hit every point
    of it (see the block comment above FIT_CORRIDOR_SHARE).

    Args:
        kwargs: the Directions request without the line's points (origin, destination, mode...).
        line: the drawn line, [{"lat", "lng"}] from origin to destination (ends included).
    Returns:
        (directions, kept, dropped, info): Google's routes ([] if none), the line's points the
        route is asked to pass ([{"lat", "lng"}], in line order), the points left out as off
        roads, and {"requests", "corridor_km", "spurs": [km], "added": n}.
    """
    corridor = line_corridor_km(line)
    length = sum(_km_between(a, b) for a, b in zip(line, line[1:]))
    sample_step = max(FIT_SAMPLE_STEP_KM, corridor / 2, length / 400)
    dense = _densify(line, sample_step)
    inner = range(1, len(dense) - 1)
    chosen = set(_rdp(dense, corridor)) & set(inner)
    if len(chosen) > MAX_VIA_POINTS:            # a very wiggly line: the strongest bends only
        chosen = set(_rdp(dense, corridor * len(chosen) / MAX_VIA_POINTS)) & set(inner)
    if len(chosen) > MAX_VIA_POINTS:            # still too many: evenly along the line
        order = sorted(chosen)
        chosen = {order[int((k + 0.5) * len(order) / MAX_VIA_POINTS)] for k in range(MAX_VIA_POINTS)}
    banned, dropped, spurs, added = set(), [], [], 0
    info = {"requests": 0, "calls": 0, "corridor_km": round(corridor, 1), "spurs": spurs, "added": 0}

    class _Counted:                              # every Directions call counts against FIT_MAX_CALLS
        def directions(self, **kw):
            info["calls"] += 1
            return client.directions(**kw)
    counted = _Counted()

    # Each answered round: (spur km left, how far the route strays beyond the corridor, points
    # used, directions, kept points). The best one is returned, not simply the last: a late
    # round may add points that bring new spurs (Braniewo -> Uvarovo, 3 Dec: 40 and 60 km).
    rounds = []
    for rnd in range(FIT_MAX_ROUTES):
        room_calls = FIT_MAX_CALLS - info["calls"]
        # A failed request always costs one more call (the check without any point, in
        # directions_skipping_bad_via), so a new request needs room for two.
        if rnd and room_calls < 2:
            break
        order = sorted(chosen)
        req = {**kwargs, "waypoints": [f"via:{dense[i]['lat']},{dense[i]['lng']}" for i in order]}
        if not order:
            req.pop("waypoints")
        directions, bad = directions_skipping_bad_via(counted, req, max_calls=max(0, room_calls - 1),
                                                      log_label=log_label)
        info["requests"] += 1
        if bad:
            bad_keys = {(round(b["lat"], 6), round(b["lng"], 6)) for b in bad}
            gone = {i for i in order if (round(dense[i]["lat"], 6), round(dense[i]["lng"], 6)) in bad_keys}
            chosen -= gone
            banned |= gone
            dropped += bad
        if not directions:
            break                                # no route with these points: keep the rounds so far
        legs = directions[0].get("legs") or []
        order = sorted(chosen)
        found = spur_points(legs, [dense[i] for i in order])
        path = _densify(_route_path(legs), FIT_PATH_STEP_KM)
        free = [i for i in inner if i not in chosen and i not in banned]
        off = sorted(zip(_distances_to_path_km([dense[i] for i in free], path), free), reverse=True)
        stray = max(0.0, off[0][0] - corridor) if off else 0.0
        rounds.append((sum(km for _, km in found), stray, len(order), directions, [dense[i] for i in order]))
        last = rnd == FIT_MAX_ROUTES - 1 or info["calls"] >= FIT_MAX_CALLS
        if found and not last:
            for pos, km in found:
                chosen.discard(order[pos])
                banned.add(order[pos])
                spurs.append(round(km, 1))
            print(f"[{log_label}] {len(found)} spur(s) to the line's points: asking again without them")
            continue
        far = [(d, i) for d, i in off if d > corridor]
        room = MAX_VIA_POINTS - len(chosen)
        if far and not last and room > 0:
            picks = []
            for d, i in far:                     # the worst first, not two next to each other
                if all(abs(i - j) > 2 for j in picks):
                    picks.append(i)
                if len(picks) == min(FIT_ADD_PER_ROUND, room):
                    break
            chosen |= set(picks)
            added += len(picks)
            print(f"[{log_label}] route up to {far[0][0]:.0f} km off the line (corridor {corridor:.0f} km): "
                  f"adding {len(picks)} point(s)")
            continue
        break
    info["added"] = added
    if not rounds:
        print(f"[{log_label}] no route along the line ({info['calls']} call(s))")
        return [], [], dropped, info
    # Fewest spur km first, then the least straying from the corridor, then the fewest points.
    spur_km, stray, _, directions, kept = min(rounds, key=lambda r: (r[0], r[1], r[2]))
    info["stray_km"] = round(stray, 1)
    print(f"[{log_label}] fitted to the line: {len(kept)} point(s), {info['requests']} request(s), "
          f"{info['calls']} call(s), {len(spurs)} spur(s) dropped, {spur_km:.0f} km of spurs left, "
          f"{stray:.0f} km beyond the {corridor:.0f} km corridor")
    return directions, kept, dropped, info


def _via_for_day(via, legs, day_start, day_end):
    """The drawn pass-through points between this day's start and end, in route order."""
    if not via:
        return []
    start_pos = _route_position(legs, day_start["lat"], day_start["lng"])
    end_pos = _route_position(legs, day_end["lat"], day_end["lng"])
    out = []
    for p in via:
        pos = _route_position(legs, p["lat"], p["lng"])
        # Not right at the day's start or end (a via point there only adds a kink).
        near_end = min(_haversine_distance(p["lat"], p["lng"], q["lat"], q["lng"])
                       for q in (day_start, day_end))
        if start_pos < pos <= end_pos and near_end > 5:
            out.append((pos, p))
    return [p for _, p in sorted(out, key=lambda x: x[0])]


# A day end this close to a place on the route moves to that place (km; also at most a
# quarter of an average driving day, so short days are not stretched).
SNAP_MAX_KM = 60.0


def _snap_day_ends_to_waypoints(points, waypoints, avg_day_km):
    """
    Move a day end onto a nearby waypoint so the night is spent where the user is visiting.

    Day ends the user fixed (overnight stops, stays, the turnaround) are kept. Each waypoint
    takes at most one night. Snapped points carry `night_near` (the waypoint's label).
    """
    if not points or not waypoints:
        return points
    limit = min(SNAP_MAX_KM, 0.25 * (avg_day_km or 0))
    used, out = set(), []
    for pt in points:
        if pt.get("requested_overnight") or pt.get("stay_days") or pt.get("turnaround"):
            out.append(pt)
            continue
        best = None
        for i, wp in enumerate(waypoints):
            if i in used or wp.get("lat") is None or wp.get("lng") is None:
                continue
            d = _haversine_distance(pt["lat"], pt["lng"], wp["lat"], wp["lng"])
            if d <= limit and (best is None or d < best[0]):
                best = (d, i)
        if best is None:
            out.append(pt)
            continue
        used.add(best[1])
        wp = waypoints[best[1]]
        out.append({**pt, "label": wp.get("label") or pt.get("label"),
                    "lat": wp["lat"], "lng": wp["lng"], "night_near": wp.get("label")})
    return out


def plan_route(
    origin,
    destination,
    num_days,
    start_date,
    max_daily_drive_hours=6.0,
    preferred_amenities=None,
    budget_per_night_eur=None,
    user_id=None,
    title=None,
    notes=None,
    round_trip=False,
    waypoints=None,
    overnight_stops=None,
    max_daily_km=None,
    overnight_preferences=None,
    stays=None,
    rest_day_every=None,
    allow_far_waypoints=False,
    route_stops=None,
    via_points=None,
    more_days_if_needed=False,
    fit_drawn_line=False,
    _retry=0,
    _total_route=None,
):
    """
    Plan a multi-day route from origin to destination.

    One travel day ends at each overnight stop, so num_days is at least
    len(overnight_stops) + 1 (a trip with one night on the way = 2 days).

    Args:
        origin (dict): Origin with keys: label, lat, lng.
        destination (dict): Destination with keys: label, lat, lng.
        num_days (int): Number of travel days.
        start_date (str): Start date in YYYY-MM-DD format.
        max_daily_drive_hours (float): Max driving per day.
        preferred_amenities (list): Desired camping amenities.
        budget_per_night_eur (float): Max nightly budget.
        user_id (str): User UUID for persistence.
        title (str): Trip title.
        overnight_stops (list): Optional places to sleep, in travel order
            (dicts with label and optional lat/lng, or plain names).
        max_daily_km (float): Optional daily distance limit; days are added when
            the route doesn't fit and days are split by distance instead of time.
        overnight_preferences (list): Surroundings wanted for the nights, e.g.
            [{"day_number": 2, "setting": "by a lake"}] (no day_number = every night).
        stays (list): Full days without driving, e.g. [{"label": "Dubrovnik", "days": 7}];
            no label = at the destination (the turnaround point of a round trip).
            They are part of num_days.
        rest_day_every (int): Add one day off at the campsite after every N driving
            days (also part of num_days).
        route_stops (list): Stops in the order the user gave them (the start form):
            [{"label", "lat", "lng", "nights", "leg": "out" | "back"}]. nights 0 = pass
            through, 1 = one night there, n = a stay of n-1 full days. "back" stops are on
            the way home of a round trip. The route keeps this order (no reordering).
        via_points (list): Points the route must pass through without stopping, in order
            ([{"lat", "lng"}], e.g. a line drawn on the map). They shape the route and each
            day's directions but are no stops: no marker, no day split of their own.
        more_days_if_needed (bool): num_days was only estimated (the start form's "Auto"): add
            driving days when the route needs more than num_days x max_daily_drive_hours,
            instead of failing, and when one day comes out much longer than that
            (LONG_DAY_FACTOR; at most MAX_LONG_DAY_RETRIES more plans).
        fit_drawn_line (bool): via_points are a line drawn on the map (the start form, extending
            a trip): the route keeps to a corridor around the line on the main roads instead of
            passing every point (fit_line_to_roads); the points it was asked to pass replace
            via_points for the days and the saved drawing. Only without stops / round trip.
        _retry, _total_route: internal (a re-plan with one more day reuses the total route).

    Returns:
        dict: Complete trip plan with daily schedules, plus `warnings`
            (things the user should be told, e.g. no campsite found).
    """
    # The arguments as given (a re-plan with one more day repeats the call).
    call_args = {k: v for k, v in locals().items() if k not in ("_retry", "_total_route")}
    if preferred_amenities is None:
        preferred_amenities = []

    client = get_maps_client()
    warnings = []

    # A line drawn on the map: pass-through points, in drawing order.
    via = []
    for p in (via_points or [])[:MAX_VIA_POINTS]:
        try:
            via.append({"lat": float(p["lat"]), "lng": float(p["lng"])})
        except (TypeError, ValueError, KeyError):
            continue

    # The start form gives the stops in travel order: keep that order everywhere.
    ordered = bool(route_stops) or bool(via)
    route_out, route_back = [], []
    kept_route_stops = []  # resolved, kept with the trip so modify_route can keep the order
    if ordered:
        waypoints = list(waypoints or [])
        overnight_stops = list(overnight_stops or [])
        stays = list(stays or [])
        for seq, stop in enumerate(route_stops or []):
            place = _ensure_coords(stop, client)
            if place is None:
                warnings.append(f"Could not locate the stop '{(stop or {}).get('label')}'; it is skipped.")
                continue
            place = {"label": place["label"], "lat": place["lat"], "lng": place["lng"], "seq": seq}
            kept_route_stops.append({"label": place["label"], "lat": place["lat"], "lng": place["lng"],
                                     "nights": stop.get("nights") or 0, "leg": stop.get("leg") or "out"})
            leg = stop.get("leg") or "out"
            if leg == "back" and round_trip:
                route_back.append(place)
            elif leg != "turn":  # "turn": a night at the destination itself
                route_out.append(place)
            try:
                nights = max(0, int(stop.get("nights") or 0))
            except (TypeError, ValueError):
                nights = 0
            if nights == 0:
                waypoints.append(place)
            elif nights == 1:
                overnight_stops.append(place)
            else:
                stays.append({**place, "days": nights - 1})
        allow_far_waypoints = True  # the user placed every stop on purpose

    origin = _ensure_coords(origin, client)
    destination = _ensure_coords(destination, client)
    if origin is None or destination is None:
        return {
            "status": "error",
            "message": "Could not locate the origin or the destination.",
        }

    try:
        num_days = max(1, int(num_days))
    except (TypeError, ValueError):
        return {"status": "error", "message": f"Invalid num_days: {num_days!r}."}

    requested_stops, failed_stops = _normalize_overnight_stops(overnight_stops, client)
    if failed_stops:
        warnings.append(
            "Could not locate the requested overnight place(s): "
            + ", ".join(failed_stops) + "."
        )
    min_days = len(requested_stops) + 1
    if num_days < min_days:
        warnings.append(
            f"num_days raised from {num_days} to {min_days} so that each of the "
            f"{len(requested_stops)} overnight stop(s) gets its own night."
        )
        num_days = min_days

    # Stay / rest days are carved out of num_days; the rest are driving days.
    dest_stay_days, stay_places, failed_stays = _normalize_stays(stays, client, destination)
    if failed_stays:
        warnings.append("Could not locate the stay place(s): " + ", ".join(failed_stays) + ".")
    try:
        rest_day_every = int(rest_day_every) if rest_day_every else None
    except (TypeError, ValueError):
        rest_day_every = None
    if rest_day_every is not None and rest_day_every < 1:
        rest_day_every = None
    total_days_requested = num_days
    stay_days_total = dest_stay_days + sum(p["stay_days"] for p in stay_places)
    min_driving = len(requested_stops) + len(stay_places) + (
        2 if (round_trip and dest_stay_days) else 1)
    driving_days = num_days - stay_days_total
    if driving_days < min_driving:
        driving_days = min_driving
    num_days = driving_days  # from here until the stay days are added: driving days only

    normalized_waypoints = _normalize_waypoints(waypoints, client)

    # Skip places far off the route (a vague name geocoded to another country, or a
    # castle on the other side of Poland): they would wreck the day split. The route
    # runs through the stay places and overnight stops, so detours are measured
    # against the nearest leg of origin -> stops/stays -> destination.
    anchors = sorted(list(requested_stops) + list(stay_places),
                     key=lambda a: _haversine_distance(origin["lat"], origin["lng"], a["lat"], a["lng"]))
    if round_trip:
        anchors = anchors + [destination]
    path = [origin] + anchors + [origin if round_trip else destination]
    legs_km = [(a, b, _haversine_distance(a["lat"], a["lng"], b["lat"], b["lng"]))
               for a, b in zip(path, path[1:])]
    max_detour_km = max(150.0, 0.35 * max(l[2] for l in legs_km))
    kept_waypoints = []
    for wp in normalized_waypoints:
        detour = min(
            _haversine_distance(a["lat"], a["lng"], wp["lat"], wp["lng"])
            + _haversine_distance(wp["lat"], wp["lng"], b["lat"], b["lng"]) - d
            for a, b, d in legs_km
        )
        if detour > max_detour_km and not allow_far_waypoints:
            warnings.append(
                f"Skipped '{wp['label']}': about {detour:.0f} km off the route "
                f"(limit {max_detour_km:.0f} km). If the trip should END there, make it the "
                "destination (one-way) and put the turnaround city in stays; otherwise use a "
                "more specific place, or confirm the detour with the user and pass "
                "allow_far_waypoints=true."
            )
        else:
            kept_waypoints.append(wp)
    normalized_waypoints = kept_waypoints

    # Step 1: Get the total route via Google Maps
    if _total_route is not None:
        total_route = _total_route
    elif ordered:
        # Every stop (also the ones to sleep at) shapes the route, in the user's order;
        # include any extra non-route_stops waypoints (e.g. added via modify_route on a drawn trip).
        route_stop_coords = {
            (round(p["lat"], 6), round(p["lng"], 6)) for p in (route_out + route_back)
        }
        total_out_wps = route_out + [
            w for w in normalized_waypoints
            if (round(w["lat"], 6), round(w["lng"], 6)) not in route_stop_coords
        ]
        total_route = _compute_total_route(origin, destination, round_trip, total_out_wps,
                                           return_waypoints=route_back, ordered=True,
                                           via_points=via, fit_line=bool(fit_drawn_line))
    else:
        total_route = _compute_total_route(origin, destination, round_trip, normalized_waypoints)

    if total_route["status"] == "error":
        return total_route
    if total_route.get("fitted_via") is not None:
        # A drawn line fitted to the roads: the days and the saved drawing use the points the
        # route was asked to pass (not the ones left out as off roads or long detours).
        total_route.setdefault("via_drawn", len(via))
        gone = {(round(p["lat"], 6), round(p["lng"], 6))
                for p in (total_route.get("dropped_via") or []) + (total_route.get("detour_via") or [])}
        via = [p for p in total_route["fitted_via"] if (round(p["lat"], 6), round(p["lng"], 6)) not in gone]
        fit = total_route.get("fit") or {}
        if fit.get("stray_km"):
            # Parts of the line have no road near them (the sea, without ferries): say how far.
            warnings.append(
                f"The route keeps up to {fit['stray_km'] + fit.get('corridor_km', 0):.0f} km away from parts "
                "of your line: there is no road closer (trips never use a ferry).")
    if total_route.get("dropped_via"):
        # Off-road points of a drawn line: left out of the days and of the saved drawing too.
        bad = {(round(p["lat"], 6), round(p["lng"], 6)) for p in total_route["dropped_via"]}
        drawn = total_route.setdefault("via_drawn", len(via))
        via = [p for p in via if (round(p["lat"], 6), round(p["lng"], 6)) not in bad]
        warnings.append(off_road_warning(total_route["dropped_via"], drawn))
    if total_route.get("detour_via"):
        bad = {(round(p["lat"], 6), round(p["lng"], 6)) for p in total_route["detour_via"]}
        via = [p for p in via if (round(p["lat"], 6), round(p["lng"], 6)) not in bad]
        warnings.append(detour_warning(total_route["detour_via"]))

    total_duration_hours = total_route["duration_hours"]
    total_distance_km = total_route["distance_km"]
    legs = total_route.get("legs", [])

    try:
        max_daily_km = float(max_daily_km) if max_daily_km else None
    except (TypeError, ValueError):
        max_daily_km = None
    km_needed = 0
    if max_daily_km and max_daily_km > 0:
        needed = math.ceil(total_distance_km / max_daily_km)
        km_needed = needed
        if needed > num_days:
            warnings.append(
                f"num_days raised from {num_days} to {needed} to keep days under "
                f"{max_daily_km:.0f} km ({total_distance_km:.0f} km in total)."
            )
            num_days = needed

    if more_days_if_needed and total_duration_hours > num_days * max_daily_drive_hours:
        needed = math.ceil(total_duration_hours / max_daily_drive_hours - 1e-9)
        warnings.append(
            f"Driving days raised from {num_days} to {needed} to keep days under "
            f"{max_daily_drive_hours:g} h ({total_duration_hours:.1f} h in total)."
        )
        num_days = needed

    # Validate feasibility (after any day-count adjustment)
    if total_duration_hours > num_days * max_daily_drive_hours:
        return {
            "status": "error",
            "message": (
                f"Route requires ~{total_duration_hours:.1f}h of driving, "
                f"but {num_days} days × {max_daily_drive_hours}h = "
                f"{num_days * max_daily_drive_hours}h available. "
                "Consider adding more days or increasing daily hours."
            ),
        }

    # Step 2: Divide route into equal daily segments (time, or km with a km limit)
    total_duration_s = total_duration_hours * 3600
    route_end = origin if round_trip else destination
    forced_stops = list(requested_stops) + list(stay_places)
    if round_trip and dest_stay_days:
        forced_stops.append({"label": destination["label"], "lat": destination["lat"],
                             "lng": destination["lng"], "stay_days": dest_stay_days,
                             "turnaround": True})
    if ordered and all("seq" in st for st in forced_stops if not st.get("turnaround")):
        turn_key = max([p["seq"] for p in route_out], default=-1) + 0.5
        forced_stops.sort(key=lambda st: turn_key if st.get("turnaround") else st["seq"])
    elif stay_places or (round_trip and dest_stay_days):
        forced_stops.sort(key=lambda st: _route_position(legs, st["lat"], st["lng"]))
    one_way_dest_stay = bool(dest_stay_days) and not round_trip
    metric = "distance" if max_daily_km else "duration"

    turn_step = None
    if round_trip and dest_stay_days:
        all_steps = [st for leg in legs for st in leg.get("steps", [])]
        turn_step = _route_position(legs, destination["lat"], destination["lng"])
        key = "distance" if metric == "distance" else "duration"
        out_value = sum(st.get(key, {}).get("value", 0) for st in all_steps[:turn_step])
        all_value = sum(st.get(key, {}).get("value", 0) for st in all_steps) or 1
        out_share = out_value / all_value

    def _half_points(steps, n, start, end):
        return _interpolate_stops_along_route(
            [{"steps": steps}], 0, n, start, end, metric=metric)

    def _layout(n_driving):
        """Day ends for n driving days + what follows each day (stay / rest days)."""
        if turn_step and n_driving >= 2:
            # Outbound and return get their own days in proportion to their length,
            # with a day end exactly at the turnaround (the stay).
            n_out = min(max(1, round(n_driving * out_share)), n_driving - 1)
            pts = (_half_points(all_steps[:turn_step], n_out, origin, destination)
                   + [{"label": destination["label"], "lat": destination["lat"],
                       "lng": destination["lng"], "requested_overnight": True,
                       "stay_days": dest_stay_days, "turnaround": True}]
                   + _half_points(all_steps[turn_step:], n_driving - n_out, destination, origin))
            others = [st for st in forced_stops if not st.get("turnaround")]
            if others:
                fixed = pts[n_out - 1]
                rest = pts[:n_out - 1] + pts[n_out:]
                rest = _apply_overnight_stops(rest, others) if len(rest) >= len(others) else rest
                pts = rest[:n_out - 1] + [fixed] + rest[n_out - 1:]
        else:
            pts = _interpolate_stops_along_route(
                legs, total_duration_s, n_driving, origin, route_end, metric=metric)
            pts = _apply_overnight_stops(pts, forced_stops)
        if round_trip and dest_stay_days:
            for pt in pts:
                if pt.get("stay_days") and _haversine_distance(
                        pt["lat"], pt["lng"], destination["lat"], destination["lng"]) < 1:
                    pt["turnaround"] = True
        room = total_days_requested - n_driving - stay_days_total
        extra, streak, rests = {}, 0, 0
        for d in range(1, n_driving + 1):
            streak += 1
            if d < n_driving:
                k = pts[d - 1].get("stay_days", 0)
            else:
                k = dest_stay_days if one_way_dest_stay else 0
            if k:
                extra[d] = (k, "stay")
                streak = 0
            elif (rest_day_every and d < n_driving and streak >= rest_day_every
                  and rests < room):
                extra[d] = (1, "rest")
                rests += 1
                streak = 0
            else:
                extra[d] = (0, None)
        return pts, extra, n_driving + stay_days_total + rests, rests

    # Without rest days: as many driving days as the request allows. With rest days:
    # fewer driving days so rests fit, preferring the requested day count, then
    # more rests, then more driving days (shorter legs).
    lower = max(min_driving, km_needed,
                math.ceil(total_duration_hours / max_daily_drive_hours - 1e-9))
    candidates = range(num_days, max(lower, 1) - 1, -1) if rest_day_every else [num_days]
    best = None
    for n in candidates:
        lay = _layout(n)
        score = (lay[2] == total_days_requested, lay[3], n)
        if best is None or score > best[0]:
            best = (score, n, lay)
    num_days = best[1]
    intermediate_points, extra_after = best[2][0], best[2][1]

    # A place to visit close to where a day would end becomes that night's place
    # (Wolfgangsee 50 km before Teisendorf: sleep by the lake, not 50 km further on).
    intermediate_points = _snap_day_ends_to_waypoints(
        intermediate_points, normalized_waypoints,
        total_distance_km / max(1, num_days))

    day_offset, offset = {}, 0
    for d in range(1, num_days + 1):
        day_offset[d] = offset
        offset += 1 + extra_after[d][0]

    # Pre-calculate nominal start and end for each day to assign waypoints
    day_nominal_segments = {}
    for d in range(1, num_days + 1):
        d_start = origin if d == 1 else intermediate_points[d - 2]
        d_end = (
            origin if (d == num_days and round_trip)
            else destination if (d == num_days and not round_trip)
            else intermediate_points[d - 1]
        )
        day_nominal_segments[d] = (d_start, d_end)

    day_waypoints_map = {d: [] for d in range(1, num_days + 1)}
    for wp in normalized_waypoints:
        best_day = 1
        min_detour = float("inf")
        for d, (s_loc, e_loc) in day_nominal_segments.items():
            s_lat, s_lng = s_loc["lat"], s_loc["lng"]
            e_lat, e_lng = e_loc["lat"], e_loc["lng"]
            if s_lat == e_lat and s_lng == e_lng:
                detour = 2 * _haversine_distance(s_lat, s_lng, wp["lat"], wp["lng"])
            else:
                detour = (
                    _haversine_distance(s_lat, s_lng, wp["lat"], wp["lng"])
                    + _haversine_distance(wp["lat"], wp["lng"], e_lat, e_lng)
                    - _haversine_distance(s_lat, s_lng, e_lat, e_lng)
                )
            if detour < min_detour:
                min_detour = detour
                best_day = d
        day_waypoints_map[best_day].append(wp)

    # Step 3: Find campgrounds and precise daily routes
    daily_schedules = []
    start = datetime.strptime(start_date, "%Y-%m-%d")

    previous_day_end = None
    full_route_path = _route_path(legs)
    prev_path_idx = 0

    def _day_guide_line(d_start, d_end, d_via):
        """Monotonic slice of total-route geometry for a single day (with fallback chain)."""
        nonlocal prev_path_idx
        if len(full_route_path) >= 2:
            cos_s = math.cos(math.radians(d_start["lat"]))
            s_idx = min(
                range(prev_path_idx, len(full_route_path)),
                key=lambda i: (
                    (full_route_path[i]["lat"] - d_start["lat"]) ** 2
                    + ((full_route_path[i]["lng"] - d_start["lng"]) * cos_s) ** 2
                ),
            )
            cos_e = math.cos(math.radians(d_end["lat"]))
            e_idx = min(
                range(s_idx, len(full_route_path)),
                key=lambda i: (
                    (full_route_path[i]["lat"] - d_end["lat"]) ** 2
                    + ((full_route_path[i]["lng"] - d_end["lng"]) * cos_e) ** 2
                ),
            )
            prev_path_idx = e_idx
            if e_idx > s_idx:
                return [d_start, *full_route_path[s_idx:e_idx + 1], d_end]
        return [d_start, *d_via, d_end]

    def _make_attraction_wp(wp):
        return {
            "type": "attraction",
            "label": wp.get("label", "Waypoint"),
            "lat": wp["lat"],
            "lng": wp["lng"],
            "place_id": wp.get("place_id"),
            "address": wp.get("address", ""),
            "rating": wp.get("rating"),
            "emoji": wp.get("emoji", "📍"),
            "color": wp.get("color", "#001E50"),
            "category_label": wp.get("category_label", "Punkt na trasie"),
            "notes": wp.get("notes"),
        }

    for day_num in range(1, num_days + 1):
        day_date = start + timedelta(days=day_offset[day_num])

        # Determine start and end points for this day
        if day_num == 1:
            day_start = origin
        else:
            day_start = previous_day_end if previous_day_end else intermediate_points[day_num - 2]

        day_end = (
            origin if (day_num == num_days and round_trip)
            else destination if (day_num == num_days and not round_trip)
            else intermediate_points[day_num - 1]
        )

        day_wps = day_waypoints_map.get(day_num, [])

        # Find overnight camping (except last day at destination)
        overnight_camping = None
        overnight_options = []
        if day_num < num_days or one_way_dest_stay:
            setting = _overnight_setting_for_day(overnight_preferences, day_num)
            if setting:
                themed = _find_overnight_by_setting(day_end["lat"], day_end["lng"], setting)
                if themed:
                    overnight_options = themed[:6]
                    overnight_camping, _ = _pick_campsite(
                        themed, long_stay=extra_after[day_num][1] == "stay")
                else:
                    warnings.append(
                        f"Day {day_num}: no campsite '{setting}' found within 50 km of "
                        f"{day_end.get('label', 'the day end')}; a regular campsite is used."
                    )
            for radius_km in (() if overnight_camping else (30, 50)):
                camping_results = search_campings(
                    lat=day_end["lat"],
                    lng=day_end["lng"],
                    radius_km=radius_km,
                    amenities=preferred_amenities,
                    max_cost_eur=budget_per_night_eur,
                    vw_compatible=True,
                    limit=6,
                )
                if camping_results.get("results"):
                    overnight_options = camping_results["results"]
                    long_stay = extra_after[day_num][1] == "stay"
                    overnight_camping, makeshift = _pick_campsite(overnight_options, long_stay)
                    if makeshift:
                        # The nearest spots are city parkings: look for real campsites
                        # a bit further out before settling for a street.
                        campsites = [c for c in _find_overnight_by_setting(
                            day_end["lat"], day_end["lng"], "", radius_km=40)
                            if not any(w in (c.get("name") or "").lower() for w in _OFFICE_WORDS)]
                        if campsites:
                            overnight_options = campsites[:6] + overnight_options
                            overnight_camping, makeshift = campsites[0], False
                    if makeshift:
                        warnings.append(
                            f"Day {day_num}: no proper campsite found near "
                            f"{day_end.get('label', 'the stay place')} for the "
                            f"{extra_after[day_num][0]}-day stay; using "
                            f"{overnight_camping.get('name')} — worth choosing another."
                        )
                    break
            if not overnight_camping:
                warnings.append(
                    f"Day {day_num}: no campsite found within 50 km of "
                    f"{day_end.get('label', 'the day end')}; the night is marked "
                    "at that point on the route — the user should pick a place to sleep."
                )

        # Get exact directions for this day
        target_end = overnight_camping if overnight_camping else day_end
        ordered_day_wps = [_make_attraction_wp(w) for w in day_wps]
        day_via = []
        mixed_inner = list(ordered_day_wps)
        try:
            from googlemaps.convert import decode_polyline
            from navigation.route_stop_add import order_inner_along_line

            directions_kwargs = {
                "origin": f"{day_start['lat']},{day_start['lng']}",
                "destination": f"{target_end['lat']},{target_end['lng']}",
                "mode": "driving",
                "departure_time": max(datetime.now(), datetime.combine(day_date, datetime.min.time())),
                "traffic_model": "best_guess",
            }
            day_via = _via_for_day(via, legs, day_start, target_end)
            day_guide = _day_guide_line(day_start, target_end, day_via)
            if day_via:
                via_dicts = [
                    {"type": "via", "label": "via", "lat": p["lat"], "lng": p["lng"]}
                    for p in day_via
                ]
                if ordered_day_wps:
                    mixed_inner = order_inner_along_line([*via_dicts, *ordered_day_wps], day_guide)
                else:
                    mixed_inner = via_dicts
                if len(mixed_inner) > MAX_DIRECTIONS_WAYPOINTS:
                    mixed_inner = thin_via(mixed_inner, MAX_DIRECTIONS_WAYPOINTS)
                # Drawn line + interleaved stops: keep driving order without Google re-ordering.
                directions_kwargs["waypoints"] = [
                    (f"via:{w['lat']},{w['lng']}" if w.get("type") == "via" else f"{w['lat']},{w['lng']}")
                    for w in mixed_inner
                ]
            elif ordered_day_wps:
                mixed_inner = list(ordered_day_wps)
                directions_kwargs["waypoints"] = [f"{w['lat']},{w['lng']}" for w in mixed_inner]
                directions_kwargs["optimize_waypoints"] = True

            day_directions, day_dropped = directions_skipping_bad_via(
                client, directions_kwargs, log_label=f"day {day_num}")
            if day_dropped:
                bad = {(round(p["lat"], 6), round(p["lng"], 6)) for p in day_dropped}
                mixed_inner = [
                    w for w in mixed_inner
                    if not (w.get("type") == "via" and (round(w["lat"], 6), round(w["lng"], 6)) in bad)
                ]
                warnings.append(f"Day {day_num}: " + off_road_warning(day_dropped, 0))
            if day_directions and any(w.get("type") == "via" for w in mixed_inner):
                # The day on its own may reach a drawn point by an out-and-back spur.
                spur_kwargs = {
                    **directions_kwargs,
                    "waypoints": [
                        (f"via:{w['lat']},{w['lng']}" if w.get("type") == "via" else f"{w['lat']},{w['lng']}")
                        for w in mixed_inner
                    ],
                }
                day_directions, day_spur = directions_without_spurs(
                    client, spur_kwargs, day_directions, log_label=f"day {day_num}")
                if day_spur:
                    gone = {(round(p["lat"], 6), round(p["lng"], 6)) for p in day_spur}
                    mixed_inner = [
                        w for w in mixed_inner
                        if not (w.get("type") == "via" and (round(w["lat"], 6), round(w["lng"], 6)) in gone)
                    ]
            if day_directions:
                day_route = day_directions[0]
                day_legs = day_route.get("legs", [])
                day_distance_km = sum(l["distance"]["value"] for l in day_legs) / 1000
                day_duration_hours = sum(l["duration"]["value"] for l in day_legs) / 3600
                route_polyline = day_route["overview_polyline"]["points"]

                if directions_kwargs.get("optimize_waypoints") and ordered_day_wps and day_route.get("waypoint_order"):
                    wp_order = day_route["waypoint_order"]
                    ordered_day_wps = [ordered_day_wps[i] for i in wp_order if i < len(ordered_day_wps)]
                    mixed_inner = list(ordered_day_wps)
                elif route_polyline and ordered_day_wps and any(w.get("type") == "via" for w in mixed_inner):
                    mixed_inner = order_inner_along_line(mixed_inner, decode_polyline(route_polyline))
                    ordered_day_wps = [w for w in mixed_inner if w.get("type") != "via"]
            else:
                day_distance_km = total_distance_km / num_days
                day_duration_hours = total_duration_hours / num_days
                route_polyline = None
        except Exception as e:
            print(f"Failed to get daily route for day {day_num}: {e}")
            day_distance_km = total_distance_km / num_days
            day_duration_hours = total_duration_hours / num_days
            route_polyline = None

        ordered_day_wps = [w for w in mixed_inner if w.get("type") != "via"]

        # Build waypoints for this day in the exact driving order sent to Directions
        day_schedule_waypoints = [
            {
                "order": 1,
                "type": "start",
                "label": day_start.get(
                    "label", f"Day {day_num} Start"
                ),
                "lat": day_start["lat"],
                "lng": day_start["lng"],
            },
        ]

        for item in mixed_inner:
            if item.get("type") == "via" and not via:
                continue
            day_schedule_waypoints.append({
                **item,
                "order": len(day_schedule_waypoints) + 1,
            })

        if overnight_camping:
            day_schedule_waypoints.append({
                "order": len(day_schedule_waypoints) + 1,
                "type": "camping",
                "label": overnight_camping["name"],
                "lat": overnight_camping["lat"],
                "lng": overnight_camping["lng"],
                "place_id": overnight_camping.get("place_id"),
            })
        else:
            day_schedule_waypoints.append({
                "order": len(day_schedule_waypoints) + 1,
                "type": "end",
                "label": day_end.get(
                    "label", f"Day {day_num} End"
                ),
                "lat": day_end["lat"],
                "lng": day_end["lng"],
            })

        # Fetch weather for the end location of the day
        weather = get_weather_forecast(
            day_end["lat"], day_end["lng"], day_date.strftime("%Y-%m-%d")
        )

        # Determine if this day is on the return leg
        is_return_leg = False
        if round_trip:
            is_return_leg = day_num > (num_days / 2)
        elif origin.get("lat") == destination.get("lat") and origin.get("lng") == destination.get("lng"):
            is_return_leg = day_num > (num_days / 2)

        schedule = {
            "id": str(uuid.uuid4()),
            "day_number": day_num,
            "date": day_date.strftime("%Y-%m-%d"),
            "driving_hours": round(day_duration_hours, 1),
            "driving_km": round(day_distance_km, 1),
            "waypoints": day_schedule_waypoints,
            "overnight_camping": overnight_camping,
            "overnight_options": overnight_options,
            "route_polyline": route_polyline,
            "weather": weather if weather["status"] == "success" else None,
            "is_return": is_return_leg
        }
        if day_end.get("night_near"):
            schedule["night_near"] = day_end["night_near"]
        if overnight_camping and ordered_day_wps:
            # How far the night is from the day's places, so a reply never calls a
            # campsite 50 km away "near" one of them.
            schedule["campsite_km_from_stops"] = [
                {"stop": wp.get("label"),
                 "km": round(_haversine_distance(overnight_camping["lat"], overnight_camping["lng"],
                                                 wp["lat"], wp["lng"]), 1)}
                for wp in ordered_day_wps
            ]

        # Remember this day's actual end point to be the start point of the next day
        if overnight_camping:
            previous_day_end = {
                "label": overnight_camping["name"],
                "lat": overnight_camping["lat"],
                "lng": overnight_camping["lng"]
            }
        else:
            previous_day_end = day_end

        daily_schedules.append(schedule)

    # Insert the stay / rest days after their driving day, then renumber.
    turnaround_day = None
    if round_trip and dest_stay_days:
        for d in range(1, num_days):
            if intermediate_points[d - 1].get("turnaround"):
                turnaround_day = d
    final_schedules = []
    for d, sched in enumerate(daily_schedules, 1):
        if turnaround_day is not None:
            sched["is_return"] = d > turnaround_day
        final_schedules.append(sched)
        k, kind = extra_after[d]
        if not k:
            continue
        if kind == "rest" and not sched.get("overnight_camping"):
            continue  # no campsite to rest at
        anchor_place = sched.get("overnight_camping") or sched["waypoints"][-1]
        for i in range(1, k + 1):
            stay_date = start + timedelta(days=day_offset[d] + i)
            weather = get_weather_forecast(anchor_place["lat"], anchor_place["lng"],
                                           stay_date.strftime("%Y-%m-%d"))
            is_ret = sched.get("is_return", False) if turnaround_day is None else False
            final_schedules.append(_stay_day(sched, kind, stay_date.strftime("%Y-%m-%d"),
                                             weather, is_ret))
    for i, sched in enumerate(final_schedules, 1):
        sched["day_number"] = i
        sched["date"] = (start + timedelta(days=i - 1)).strftime("%Y-%m-%d")
    driving_day_count = num_days
    daily_schedules = final_schedules
    num_days = len(final_schedules)
    stay_count = sum(1 for x in daily_schedules if x.get("stay_kind") == "stay")
    rest_count = sum(1 for x in daily_schedules if x.get("stay_kind") == "rest")
    if num_days != total_days_requested:
        warnings.append(
            f"The trip has {num_days} days instead of {total_days_requested}: "
            f"{driving_day_count} driving, {stay_count} stay and {rest_count} rest day(s)."
        )

    if max_daily_km:
        for d in daily_schedules:
            if d["driving_km"] > max_daily_km * 1.1:
                warnings.append(
                    f"Day {d['day_number']}: {d['driving_km']:.0f} km, above the "
                    f"{max_daily_km:.0f} km limit (campsite detour or a long stretch)."
                )

    # One day much longer than the daily limit (the equal split meets a slow stretch, or the
    # campsite is far on): with an estimated day count, plan again with one more day.
    long_days = [d for d in daily_schedules
                 if (d.get("driving_hours") or 0) > max_daily_drive_hours * LONG_DAY_FACTOR]
    if long_days and more_days_if_needed and _retry < MAX_LONG_DAY_RETRIES:
        print(f"  ↻ day(s) {[d['day_number'] for d in long_days]} over "
              f"{max_daily_drive_hours * LONG_DAY_FACTOR:g} h: planning again with {num_days + 1} days")
        return plan_route(**{**call_args, "num_days": num_days + 1, "via_points": via},
                          _retry=_retry + 1, _total_route=total_route)
    for d in long_days:
        warnings.append(f"Day {d['day_number']} is about {d['driving_hours']:.1f} h of driving "
                        f"(over your {max_daily_drive_hours:g} h a day).")

    # Step 4: Build trip object
    trip = {
        "id": str(uuid.uuid4()),
        "user_id": user_id,
        "title": title or (
            f"{origin['label']} to {destination['label']}"
        ),
        "origin": origin,
        "destination": destination,
        "start_date": start_date,
        "end_date": (
            start + timedelta(days=num_days - 1)
        ).strftime("%Y-%m-%d"),
        "status": "planned",
        "total_driving_hours": round(sum(d["driving_hours"] for d in daily_schedules), 1),
        "total_driving_km": round(sum(d["driving_km"] for d in daily_schedules), 1),
    }
    # How the route was shaped (start form / drawn line) and the daily driving limit:
    # modify_route re-plans with it, so a later change in the chat keeps the stop order,
    # the drawing and the limit.
    plan_params = {k: v for k, v in (("route_stops", kept_route_stops), ("via_points", via),
                                     ("max_daily_km", max_daily_km),
                                     ("max_daily_drive_hours",
                                      max_daily_drive_hours if max_daily_drive_hours != 6.0 else None)) if v}
    if plan_params:
        trip["plan_params"] = plan_params

    # Step 5: Persist to database if user_id provided
    save_error = _persist_trip(trip, daily_schedules) if user_id else None

    return {
        "status": "success",
        "trip": trip,
        "daily_schedules": daily_schedules,
        "total_driving_hours": trip["total_driving_hours"],
        "total_driving_km": trip["total_driving_km"],
        "num_days": num_days,
        "overnight_count": num_days - 1,
        "driving_days": driving_day_count,
        "stay_days": stay_count,
        "rest_days": rest_count,
        "warnings": warnings,
        "saved": bool(user_id) and save_error is None,
        "save_error": save_error,
    }


def _compute_total_route(origin, destination, round_trip=False, waypoints=None,
                         return_waypoints=None, ordered=False, via_points=None, fit_line=False):
    """
    Compute the total route between origin and destination
    using Google Maps Directions API.

    fit_line: via_points are a line drawn on the map (start form / extend): the route keeps to
        a corridor around it instead of passing every point (fit_line_to_roads). Only for a
        plain line: no stops, not a round trip; otherwise every via point is passed as before.

    Returns:
        dict: Route info with distance_km, duration_hours, and legs; with fit_line also
        "fitted_via" (the line's points the route was asked to pass) and "fit".
    """
    if waypoints is None:
        waypoints = []

    detour_via = []
    fitted_via, fit_info = None, None
    try:
        client = get_maps_client()
        normalized_wps = _normalize_waypoints(waypoints, client)
        norm_return_wps = _normalize_waypoints(return_waypoints, client) if round_trip else []
        extra_rt = (
            (1 if round_trip and destination["label"] != origin["label"] else 0)
            + len(norm_return_wps)
        )
        out_limit = max(1, MAX_DIRECTIONS_WAYPOINTS - extra_rt)
        if via_points and normalized_wps:
            from navigation.route_stop_add import order_inner_along_line
            guide = [origin, *via_points, destination]
            mixed_out = order_inner_along_line(
                [
                    *[{"lat": p["lat"], "lng": p["lng"], "type": "via"} for p in via_points],
                    *[{"lat": wp["lat"], "lng": wp["lng"], "type": "stop"} for wp in normalized_wps],
                ],
                guide,
            )
            if len(mixed_out) > out_limit:
                mixed_out = thin_via(mixed_out, out_limit)
            wp_list = [
                f"via:{w['lat']},{w['lng']}" if w.get("type") == "via" else f"{w['lat']},{w['lng']}"
                for w in mixed_out
            ]
        else:
            wp_list = [f"{wp['lat']},{wp['lng']}" for wp in normalized_wps]
            # A drawn line: pass-through points ("via:" = no stop, no extra leg).
            wp_list += [f"via:{p['lat']},{p['lng']}" for p in (via_points or [])]
        # ordered or drawn via_points: Google must not reorder the waypoints
        optimize = len(wp_list) > 1 and not ordered and not via_points

        if round_trip:
            # Add destination to waypoints as the turnaround point if it's different from origin
            if destination['label'] != origin['label']:
                wp_list.append(f"{destination['lat']},{destination['lng']}")
            # Stops on the way home come after the turnaround.
            wp_list += [f"{wp['lat']},{wp['lng']}" for wp in norm_return_wps]
            optimize = len(wp_list) > 1 and not ordered and not via_points
                
            directions, dropped_via = directions_skipping_bad_via(client, dict(
                origin=f"{origin['lat']},{origin['lng']}",
                destination=f"{origin['lat']},{origin['lng']}",
                waypoints=wp_list,
                mode="driving",
                departure_time="now",
                traffic_model="best_guess",
                optimize_waypoints=optimize
            ), log_label="total route")
        elif fit_line and via_points and not normalized_wps:
            # A drawn line: a corridor around it, not every point of it (Dec 2026).
            directions, fitted_via, dropped_via, fit_info = fit_line_to_roads(client, dict(
                origin=f"{origin['lat']},{origin['lng']}",
                destination=f"{destination['lat']},{destination['lng']}",
                mode="driving",
                departure_time="now",
                traffic_model="best_guess",
                optimize_waypoints=False,
            ), [origin, *via_points, destination], log_label="total route")
            via_points = fitted_via   # the detour check below looks at these points only
        else:
            directions, dropped_via = directions_skipping_bad_via(client, dict(
                origin=f"{origin['lat']},{origin['lng']}",
                destination=f"{destination['lat']},{destination['lng']}",
                waypoints=wp_list,
                mode="driving",
                departure_time="now",
                traffic_model="best_guess",
                optimize_waypoints=optimize
            ), log_label="total route")

        if directions and via_points and not normalized_wps and not round_trip:
            # A pure drawn line (no stops): points only reachable by a long detour go too.
            kept = [p for p in via_points
                    if not any(abs(p["lat"] - d["lat"]) < 1e-6 and abs(p["lng"] - d["lng"]) < 1e-6
                               for d in dropped_via)]
            anchors = [origin, *kept, destination]
            req = dict(origin=f"{origin['lat']},{origin['lng']}",
                       destination=f"{destination['lat']},{destination['lng']}",
                       waypoints=[f"via:{p['lat']},{p['lng']}" for p in kept], mode="driving",
                       departure_time="now", traffic_model="best_guess", optimize_waypoints=False)
            directions, skipped = directions_without_detours(
                client, req, directions, anchors, range(1, len(anchors) - 1), log_label="total route")
            detour_via = [anchors[i] for i in skipped]

        if not directions:
            if via_points or fitted_via is not None:
                print(f"[total route] no route: {len(via_points or [])} via point(s), "
                      f"{len(dropped_via)} found off roads before giving up")
                return {
                    "status": "error",
                    "message": ("No route found along the drawn line: too many of its points are off roads "
                                f"({len(dropped_via)} found so far). Redraw it closer to roads."
                                if dropped_via else NO_ROAD_ROUTE_MESSAGE),
                }
            if normalized_wps:
                wp_names = ", ".join(w.get("label", "waypoint") for w in normalized_wps)
                return {
                    "status": "error",
                    "message": f"Nie można wyznaczyć trasy przejazdu przez punkt: {wp_names}. Upewnij się, że miejsce posiada bezpośredni dojazd samochodowy.",
                }
            return {
                "status": "error",
                "message": NO_ROAD_ROUTE_MESSAGE,
            }

        # Extract total distance and duration from the route
        route = directions[0]
        legs = route.get("legs", [])

        total_distance_m = sum(
            leg["distance"]["value"] for leg in legs
        )
        total_duration_s = sum(
            leg["duration"]["value"] for leg in legs
        )

        return {
            "status": "success",
            "distance_km": total_distance_m / 1000,
            "duration_hours": total_duration_s / 3600,
            "legs": legs,
            "dropped_via": dropped_via,
            "detour_via": detour_via,
            **({"fitted_via": fitted_via, "fit": fit_info} if fitted_via is not None else {}),
        }

    except Exception as e:
        return {
            "status": "error",
            "message": f"Route computation failed: {e}",
        }


def _point_along_polyline(points, fraction):
    """Point at `fraction` (0..1) of a polyline's length (points: [{lat, lng}, ...])."""
    if not points:
        return None
    if len(points) == 1 or fraction <= 0:
        return dict(points[0])
    seg_lengths = [
        _haversine_distance(a["lat"], a["lng"], b["lat"], b["lng"])
        for a, b in zip(points, points[1:])
    ]
    total = sum(seg_lengths)
    if total <= 0 or fraction >= 1:
        return dict(points[-1])
    target = total * fraction
    walked = 0.0
    for (a, b), seg in zip(zip(points, points[1:]), seg_lengths):
        if walked + seg >= target and seg > 0:
            f = (target - walked) / seg
            return {
                "lat": a["lat"] + (b["lat"] - a["lat"]) * f,
                "lng": a["lng"] + (b["lng"] - a["lng"]) * f,
            }
        walked += seg
    return dict(points[-1])


def _step_geometry(step, fallback_start):
    """Decoded polyline of a Directions step, or a straight start→end line."""
    encoded = (step.get("polyline") or {}).get("points")
    if encoded:
        try:
            from googlemaps.convert import decode_polyline
            pts = decode_polyline(encoded)
            if pts:
                return pts
        except Exception:
            pass
    start = step.get("start_location") or fallback_start
    end = step["end_location"]
    return [{"lat": start["lat"], "lng": start["lng"]}, {"lat": end["lat"], "lng": end["lng"]}]


def _interpolate_stops_along_route(legs, total_duration_s, num_days, origin, destination,
                                   metric="duration"):
    """
    Find the num_days - 1 day-end points by cutting the route into equal parts.

    A cut can fall inside a long Directions step (a motorway step can last hours):
    the point is then placed along that step's polyline, so one step can hold
    several cuts and days come out even.

    Args:
        legs (list): Route legs from Google Maps Directions API.
        total_duration_s (float): Total route duration in seconds (metric="duration").
        num_days (int): Number of travel days.
        origin (dict): Origin coordinates.
        destination (dict): Destination coordinates.
        metric (str): "duration" (equal driving time) or "distance" (equal km).

    Returns:
        list: Intermediate point dicts (num_days - 1 points).
    """
    if num_days <= 1:
        return []

    steps = [step for leg in legs for step in leg.get("steps", [])]
    key = "distance" if metric == "distance" else "duration"
    total = sum(st.get(key, {}).get("value", 0) for st in steps)
    if metric != "distance" and not total:
        total = total_duration_s
    interval = total / num_days if total else 0

    points = []
    elapsed = 0.0
    prev_end = origin
    if interval > 0:
        for step in steps:
            value = step.get(key, {}).get("value", 0)
            geometry = None
            while len(points) < num_days - 1:
                target = interval * (len(points) + 1)
                if value <= 0 or target > elapsed + value + 1e-6:
                    break
                if geometry is None:
                    geometry = _step_geometry(step, prev_end)
                pt = _point_along_polyline(geometry, (target - elapsed) / value)
                points.append({
                    "label": f"Waypoint {len(points) + 1}",
                    "lat": pt["lat"],
                    "lng": pt["lng"],
                })
            elapsed += value
            prev_end = step.get("end_location", prev_end)
            if len(points) == num_days - 1:
                return points

    # Fallback if the steps were missing: straight-line interpolation
    lat1, lng1 = origin["lat"], origin["lng"]
    lat2, lng2 = destination["lat"], destination["lng"]
    while len(points) < num_days - 1:
        idx = len(points) + 1
        fraction = idx / num_days
        points.append({
            "label": f"Fallback Waypoint {idx}",
            "lat": lat1 + (lat2 - lat1) * fraction,
            "lng": lng1 + (lng2 - lng1) * fraction,
        })
    return points


def _json_default(value):
    """json.dumps fallback: Decimal (NUMERIC columns) -> float, anything else -> str."""
    from decimal import Decimal
    if isinstance(value, Decimal):
        return float(value)
    return str(value)


_PLAN_PARAMS_READY = False


def _ensure_plan_params_column():
    """trips.plan_params (migration 009), added here too if the migration hasn't run (idempotent)."""
    global _PLAN_PARAMS_READY
    if not _PLAN_PARAMS_READY:
        with get_engine().begin() as conn:
            conn.execute(text("ALTER TABLE trips ADD COLUMN IF NOT EXISTS plan_params JSONB"))
        _PLAN_PARAMS_READY = True


def _save_plan_params(trip_id, plan_params):
    """Keep route_stops / via_points / the daily limit with a saved trip. Failing here never fails the trip."""
    import json
    try:
        _ensure_plan_params_column()
        with get_engine().begin() as conn:
            conn.execute(text("UPDATE trips SET plan_params = CAST(:p AS jsonb) WHERE id = :id"),
                         {"p": json.dumps(plan_params, default=_json_default), "id": trip_id})
    except Exception as e:
        print(f"  ⚠️  Could not save plan_params: {e}")


def load_plan_params(trip_id):
    """route_stops / via_points / max_daily_km / max_daily_drive_hours a saved trip was planned
    with ({} if none or unknown)."""
    import json
    if not trip_id:
        return {}
    try:
        _ensure_plan_params_column()
        with get_engine().connect() as conn:
            row = conn.execute(text("SELECT plan_params FROM trips WHERE id = :id"), {"id": trip_id}).fetchone()
    except Exception as e:
        print(f"  ⚠️  Could not read plan_params: {e}")
        return {}
    val = row[0] if row else None
    if isinstance(val, str):
        try:
            val = json.loads(val)
        except ValueError:
            val = None
    return val if isinstance(val, dict) else {}


def _persist_trip(trip, daily_schedules):
    """
    Save trip and daily schedules to the database.

    Args:
        trip (dict): Trip data.
        daily_schedules (list): List of daily schedule dicts.

    Returns:
        str | None: Error description if saving failed, else None.
    """
    try:
        engine = get_engine()
        with engine.connect() as conn:
            # Insert trip
            conn.execute(
                text("""
                    INSERT INTO trips
                        (id, user_id, title, origin_label,
                         origin_lat, origin_lng,
                         destination_label, destination_lat,
                         destination_lng, start_date, end_date,
                         status)
                    VALUES
                        (:id, :user_id, :title,
                         :origin_label, :origin_lat, :origin_lng,
                         :dest_label, :dest_lat, :dest_lng,
                         :start_date, :end_date, :status)
                """),
                {
                    "id": trip["id"],
                    "user_id": trip["user_id"],
                    "title": trip["title"],
                    "origin_label": trip["origin"]["label"],
                    "origin_lat": trip["origin"]["lat"],
                    "origin_lng": trip["origin"]["lng"],
                    "dest_label": trip["destination"]["label"],
                    "dest_lat": trip["destination"]["lat"],
                    "dest_lng": trip["destination"]["lng"],
                    "start_date": trip["start_date"],
                    "end_date": trip["end_date"],
                    "status": trip["status"],
                },
            )

            # Insert daily schedules
            for schedule in daily_schedules:
                import json
                camping_id = None
                if schedule.get("overnight_camping"):
                    camping_id = schedule[
                        "overnight_camping"
                    ].get("id")

                conn.execute(
                    text("""
                        INSERT INTO daily_schedules
                            (id, trip_id, day_number,
                             schedule_date, driving_hours,
                             driving_km, waypoints,
                             overnight_camping_id, route_polyline)
                        VALUES
                            (:id, :trip_id, :day_number,
                             :schedule_date, :driving_hours,
                             :driving_km, CAST(:waypoints AS jsonb),
                             :camping_id, :route_polyline)
                    """),
                    {
                        "id": schedule["id"],
                        "trip_id": trip["id"],
                        "day_number": schedule["day_number"],
                        "schedule_date": schedule["date"],
                        "driving_hours": schedule["driving_hours"],
                        "driving_km": schedule["driving_km"],
                        "waypoints": json.dumps(schedule["waypoints"], default=_json_default),
                        "camping_id": camping_id,
                        "route_polyline": schedule.get("route_polyline"),
                    },
                )

            conn.commit()
            print(f"  ✅ Trip '{trip['title']}' saved to DB")
        if trip.get("plan_params"):
            _save_plan_params(trip["id"], trip["plan_params"])
        return None

    except Exception as e:
        print(f"  ⚠️  Failed to persist trip: {e}")
        return f"{type(e).__name__}: {str(e)[:400]}"


if __name__ == "__main__":
    # Example: Plan a 3-day trip from Munich to Split
    print("🗺️  Planning route: Munich → Split (3 days)...")
    result = plan_route(
        origin={
            "label": "Munich, Germany",
            "lat": 48.1351,
            "lng": 11.5820,
        },
        destination={
            "label": "Split, Croatia",
            "lat": 43.5081,
            "lng": 16.4402,
        },
        num_days=3,
        start_date="2026-07-01",
        preferred_amenities=["power", "showers"],
    )

    if result["status"] == "success":
        trip = result["trip"]
        print(f"\n  📋 {trip['title']}")
        print(f"  📅 {trip['start_date']} → {trip['end_date']}")
        print(f"  🚗 {result['total_driving_km']}km total, "
              f"{result['total_driving_hours']}h driving")
        print()
        for day in result["daily_schedules"]:
            print(f"  Day {day['day_number']} ({day['date']}):")
            for wp in day["waypoints"]:
                print(f"    → {wp['label']} ({wp['type']})")
            if day.get("overnight_camping"):
                print(f"    🏕️  Overnight: "
                      f"{day['overnight_camping']['name']}")
            print(f"    (Polyline included: {bool(day.get('route_polyline'))})")
            print()
    else:
        print(f"  ❌ {result['message']}")
