"""
A drawn line as a corridor on the main roads, not a list of points to hit (Dec 2026).

Tablet test 3 Dec (logs/chat.jsonl index 189-196): a pass-through point every ~10 km of a
finger-drawn line pulled Google off the motorway onto small roads beside it, with out-and-back
spurs to points next to the road (Poznań -> Berlin 403 km / 8.7 h instead of ~270 km / 3 h).
tools/plan_route.fit_line_to_roads keeps only the line's bends, adds points only where the route
leaves the corridor, and drops points the route reaches by a spur. Google is mocked here.
"""

import math

import pytest

import tools.plan_route as pr
from navigation.plan_form import form_to_plan_args

LAT = 52.0                      # the motorway runs along this latitude
WEST, EAST = 15.0, 18.0         # ~205 km
KM_LAT = 110.57


def _pt(v):
    if isinstance(v, str):
        lat, lng = v.replace("via:", "").split(",")
        return {"lat": float(lat), "lng": float(lng)}
    return {"lat": v["lat"], "lng": v["lng"]}


def _steps(points):
    """Directions steps every <= 5 km along a polyline (no encoded polyline: straight steps)."""
    steps, prev = [], points[0]
    for p in points[1:]:
        d = pr._haversine_distance(prev["lat"], prev["lng"], p["lat"], p["lng"])
        n = max(1, int(math.ceil(d / 5)))
        for k in range(1, n + 1):
            f = k / n
            end = {"lat": prev["lat"] + (p["lat"] - prev["lat"]) * f, "lng": prev["lng"] + (p["lng"] - prev["lng"]) * f}
            steps.append({"start_location": dict(steps[-1]["end_location"]) if steps else dict(prev),
                          "end_location": end, "distance": {"value": int(d / n * 1000)},
                          "duration": {"value": int(d / n * 36)}})   # 100 km/h
        prev = p
    return steps


def _answer(path):
    steps = _steps(path)
    km = sum(s["distance"]["value"] for s in steps) / 1000
    return [{"legs": [{"steps": steps, "distance": {"value": int(km * 1000)},
                       "duration": {"value": int(km * 36)}}],
             "overview_polyline": {"points": "x"}, "waypoint_order": []}]


class Motorway:
    """
    One road only: the motorway along LAT. A requested point beside it is reached by a side
    road straight to it and back the same way (an out-and-back spur), as Google does with a
    "via:" point next to the motorway. Points north of `sea_lat` have no road: ZERO_RESULTS.
    """

    def __init__(self, sea_lat=None):
        self.calls, self.sea_lat = [], sea_lat

    def directions(self, **kw):
        self.calls.append(kw)
        o, d = _pt(kw["origin"]), _pt(kw["destination"])
        vias = [_pt(w) for w in kw.get("waypoints") or []]
        if self.sea_lat and any(v["lat"] > self.sea_lat for v in vias):
            return []
        path = [o, {"lat": LAT, "lng": o["lng"]}]
        for v in sorted(vias, key=lambda v: v["lng"]):
            foot = {"lat": LAT, "lng": v["lng"]}
            path += [foot, v, foot] if abs(v["lat"] - LAT) * KM_LAT > 0.2 else [foot]
        path += [{"lat": LAT, "lng": d["lng"]}, d]
        return _answer(path)


class StraightRoads:
    """Straight roads between the requested points; `bulge`: a road between two points bends
    this share of its length north in the middle (the route leaves the drawn line)."""

    def __init__(self, bulge=0.0, sea_lat=None):
        self.calls, self.bulge, self.sea_lat = [], bulge, sea_lat

    def directions(self, **kw):
        self.calls.append(kw)
        pts = [_pt(kw["origin"]), *[_pt(w) for w in kw.get("waypoints") or []], _pt(kw["destination"])]
        if self.sea_lat and any(p["lat"] > self.sea_lat for p in pts[1:-1]):
            return []
        path = [pts[0]]
        for a, b in zip(pts, pts[1:]):
            if self.bulge:
                seg = pr._haversine_distance(a["lat"], a["lng"], b["lat"], b["lng"])
                path.append({"lat": (a["lat"] + b["lat"]) / 2 + seg * self.bulge / KM_LAT,
                             "lng": (a["lng"] + b["lng"]) / 2})
            path.append(b)
        return _answer(path)


def _line(n, lat=LAT, west=WEST, east=EAST, bend=None):
    """A drawn line west -> east with n points between the ends; bend = (lng, lat) apex."""
    pts = []
    for k in range(n + 2):
        lng = west + (east - west) * k / (n + 1)
        y = lat
        if bend:
            blng, blat = bend
            y = lat + (blat - lat) * max(0.0, 1 - abs(lng - blng) / (blng - west if lng <= blng else east - blng))
        pts.append({"lat": y, "lng": lng})
    return pts


def _total(client, line, fit=True):
    o, d = {"label": "W", **line[0]}, {"label": "E", **line[-1]}
    return pr._compute_total_route(o, d, False, [], ordered=True, via_points=line[1:-1], fit_line=fit)


def _route_points(res):
    return pr._densify(pr._route_path(res["legs"]), 1.0)


# ── the tablet case: a straight line drawn beside the motorway ──

def test_line_beside_the_motorway_stays_on_it(monkeypatch):
    """Poznań -> Berlin on 3 Dec: 18 points ~3 km off the motorway gave 18 spurs. Fitted: no
    point is needed, one request, the motorway's length."""
    line = _line(18, lat=LAT + 3 / KM_LAT)
    client = Motorway()
    monkeypatch.setattr(pr, "get_maps_client", lambda: client)
    res = _total(client, line)
    assert res["status"] == "success"
    assert res["fitted_via"] == [] and res["fit"]["requests"] == 1 and len(client.calls) == 1
    assert res["distance_km"] < 215                      # ~205 km of motorway (+ 2 x 3 km to the ends)
    assert pr.spur_points(res["legs"], line[1:-1]) == []


def test_without_fit_every_point_is_still_passed(monkeypatch):
    """The default (chat changes, stops): unchanged — all points, with the spurs they cause."""
    line = _line(18, lat=LAT + 3 / KM_LAT)
    client = Motorway()
    monkeypatch.setattr(pr, "get_maps_client", lambda: client)
    res = _total(client, line, fit=False)
    assert "fitted_via" not in res
    assert len([w for w in client.calls[0]["waypoints"] if w.startswith("via:")]) == 18
    assert res["distance_km"] > 300                      # 18 spurs of ~6 km


# ── bends, corrections, spurs, sea ──

def test_a_bend_keeps_one_point_at_its_apex(monkeypatch):
    """A line with a 110 km bend north: the apex is kept, the straight parts need no points."""
    line = _line(18, bend=(16.5, LAT + 1.0))
    client = StraightRoads()
    monkeypatch.setattr(pr, "get_maps_client", lambda: client)
    res = _total(client, line)
    assert res["status"] == "success" and res["fit"]["requests"] == 1
    assert len(res["fitted_via"]) == 1
    apex = res["fitted_via"][0]
    assert abs(apex["lng"] - 16.5) < 0.2 and apex["lat"] > LAT + 0.9


def test_points_are_added_where_the_route_leaves_the_corridor(monkeypatch):
    """A straight line, but the road bends 40% of its length north: points are added (a few per
    round, at most FIT_MAX_ROUTES requests) and the route comes back much closer to the line."""
    line = _line(18)
    client = StraightRoads(bulge=0.4)
    monkeypatch.setattr(pr, "get_maps_client", lambda: client)
    corridor = pr.line_corridor_km(line)
    res = _total(client, line)
    assert res["status"] == "success"
    assert 1 < res["fit"]["requests"] <= pr.FIT_MAX_ROUTES and res["fit"]["added"] > 0
    assert 0 < len(res["fitted_via"]) <= pr.MAX_VIA_POINTS
    first = pr._distances_to_path_km(line, pr._densify(pr._route_path(StraightRoads(bulge=0.4).directions(
        origin=f"{line[0]['lat']},{line[0]['lng']}", destination=f"{line[-1]['lat']},{line[-1]['lng']}")[0]["legs"]), 1.0))
    last = pr._distances_to_path_km(line, _route_points(res))
    assert max(first) > 3 * corridor and max(last) < max(first) / 3
    for p in res["fitted_via"]:                         # added points are on the drawn line
        assert min(pr._segment_distance_km(p, a, b) for a, b in zip(line, line[1:])) < 0.5


def test_a_point_reached_by_a_spur_is_dropped(monkeypatch):
    """A bend 25 km off the only road: Google would go there and back. The apex is dropped and
    not used again; the final route has no spur; the number of requests stays bounded."""
    line = _line(18, bend=(16.5, LAT + 25 / KM_LAT))
    client = Motorway()
    monkeypatch.setattr(pr, "get_maps_client", lambda: client)
    res = _total(client, line)
    assert res["status"] == "success"
    assert res["fit"]["spurs"] and min(res["fit"]["spurs"]) >= pr.SPUR_MIN_KM
    assert res["fit"]["requests"] <= pr.FIT_MAX_ROUTES
    assert pr.spur_points(res["legs"], res["fitted_via"]) == []
    assert res["distance_km"] < 215


def test_points_in_the_sea_are_left_out(monkeypatch):
    """The bend's apex is in the sea (no road): Google says ZERO_RESULTS, the point is left out
    as off road and the route is still found."""
    line = _line(18, bend=(16.5, LAT + 2.0))
    client = StraightRoads(sea_lat=LAT + 1.5)
    monkeypatch.setattr(pr, "get_maps_client", lambda: client)
    res = _total(client, line)
    assert res["status"] == "success"
    assert res["dropped_via"] and all(p["lat"] > LAT + 1.5 for p in res["dropped_via"])
    assert all(p["lat"] <= LAT + 1.5 for p in res["fitted_via"])
    assert res["fit"]["requests"] <= pr.FIT_MAX_ROUTES


def test_the_best_round_is_returned_not_the_last(monkeypatch):
    """A line 30 km off the only road (beyond the 20 km corridor): every point added to pull the
    route over brings a 60 km spur (Braniewo -> Uvarovo on 3 Dec ended with 40 and 60 km spurs
    from the last round). The spur-free route on the road is returned, not the last one."""
    line = _line(18, lat=LAT + 30 / KM_LAT)
    client = Motorway()
    monkeypatch.setattr(pr, "get_maps_client", lambda: client)
    res = _total(client, line)
    assert res["status"] == "success"
    assert res["fit"]["requests"] == pr.FIT_MAX_ROUTES             # it kept trying...
    last_request = [w for w in client.calls[-1].get("waypoints") or [] if w.startswith("via:")]
    assert last_request                                             # ...and the last try had points
    assert res["fitted_via"] == [] and pr.spur_points(res["legs"], res["fitted_via"]) == []
    assert res["distance_km"] < 275                                 # the road (+ 2 x 30 km to the ends)


def test_google_calls_are_capped(monkeypatch):
    """A bend with all its points in the sea: off-road repairs and rounds together never exceed
    FIT_MAX_CALLS Directions calls."""
    line = _line(18, bend=(16.5, LAT + 3.0))
    client = StraightRoads(sea_lat=LAT + 0.3)
    monkeypatch.setattr(pr, "get_maps_client", lambda: client)
    res = _total(client, line)
    assert len(client.calls) <= pr.FIT_MAX_CALLS
    assert res["status"] == "success"            # the straight request (no points) works


def test_very_wiggly_line_is_capped(monkeypatch):
    """A zigzag line: never more than MAX_VIA_POINTS points in a request."""
    line = [{"lat": LAT + (0.4 if k % 2 else 0.0), "lng": WEST + 3.0 * k / 61} for k in range(62)]
    client = StraightRoads()
    monkeypatch.setattr(pr, "get_maps_client", lambda: client)
    res = _total(client, line)
    assert res["status"] == "success"
    assert all(len(c.get("waypoints") or []) <= pr.MAX_VIA_POINTS for c in client.calls)
    assert len(res["fitted_via"]) <= pr.MAX_VIA_POINTS


# ── helpers ──

def test_spur_points_measures_the_spur():
    """A 6 km side road to a point and back: one spur of at least 4 km; on the road: none."""
    foot = {"lat": LAT, "lng": 16.5}
    tip = {"lat": LAT + 6 / KM_LAT, "lng": 16.5}
    path = [{"lat": LAT, "lng": WEST}, foot, tip, foot, {"lat": LAT, "lng": EAST}]
    legs = _answer(path)[0]["legs"]
    found = pr.spur_points(legs, [tip])
    assert len(found) == 1 and found[0][0] == 0 and found[0][1] >= pr.SPUR_MIN_KM
    assert pr.spur_points(legs, [{"lat": LAT, "lng": 17.0}]) == []


def test_rdp_keeps_the_ends_and_the_bends():
    straight = _line(10)
    assert pr._rdp(straight, 5.0) == [0, len(straight) - 1]
    bent = _line(10, bend=(16.5, LAT + 0.5))
    kept = pr._rdp(bent, 5.0)
    assert kept[0] == 0 and kept[-1] == len(bent) - 1 and len(kept) >= 3


def test_corridor_width_scales_with_the_line():
    short = [{"lat": LAT, "lng": 15.0}, {"lat": LAT, "lng": 15.5}]       # ~34 km
    country = [{"lat": LAT, "lng": 15.0}, {"lat": LAT, "lng": 25.0}]     # ~685 km
    europe = [{"lat": 38.7, "lng": -9.1}, {"lat": 59.4, "lng": 24.7}]   # ~3500 km
    assert pr.line_corridor_km(short) == pr.FIT_CORRIDOR_MIN_KM
    assert pr.FIT_CORRIDOR_MIN_KM < pr.line_corridor_km(country) < pr.FIT_CORRIDOR_MAX_KM
    assert pr.line_corridor_km(europe) == pr.FIT_CORRIDOR_MAX_KM


# ── who asks for the fit ──

def test_plan_route_saves_the_fitted_points(monkeypatch):
    """Through plan_route: the days and the saved drawing use the fitted points (none here), and
    no day goes off the motorway."""
    line = _line(18, lat=LAT + 3 / KM_LAT)
    client = Motorway()
    monkeypatch.setattr(pr, "get_maps_client", lambda: client)
    monkeypatch.setattr(pr, "get_weather_forecast", lambda *a, **k: {"status": "error"})
    monkeypatch.setattr(pr, "search_campings", lambda lat, lng, **k: {"status": "success", "results": [
        {"name": "Camp", "lat": lat, "lng": lng, "place_id": "c"}]})
    res = pr.plan_route({"label": "W", **line[0]}, {"label": "E", **line[-1]}, num_days=1,
                        start_date="2027-05-10", via_points=line[1:-1], fit_drawn_line=True)
    assert res["status"] == "success", res
    assert not (res["trip"].get("plan_params") or {}).get("via_points")
    assert not any(w.get("type") == "via" for d in res["daily_schedules"] for w in d["waypoints"])
    assert sum(d["driving_km"] for d in res["daily_schedules"]) < 215


def test_the_drawn_form_asks_for_the_fit():
    form = {"mode": "drawn", "origin": {"label": "Poznań", "lat": 52.40, "lng": 16.92},
            "destination": {"label": "Berlin", "lat": 52.52, "lng": 13.40},
            "via_points": [{"lat": 52.45, "lng": 15.5}], "start_date": "2099-05-10"}
    args, _ = form_to_plan_args(form)
    assert args["fit_drawn_line"] is True
    direct = {"mode": "direct", "origin": form["origin"], "destination": form["destination"],
              "start_date": "2099-05-10"}
    args, _ = form_to_plan_args(direct)
    assert "fit_drawn_line" not in args


def test_extending_a_trip_asks_for_the_fit(env):
    import navigation.route_extend as re_
    from tests.test_route_extend import LINE
    state, _ = env
    res = re_.extend_route("t1", LINE, end_label="Ivano-Frankivsk", extra_days=3)
    assert res["status"] == "success", res
    assert state["planned"]["fit_drawn_line"] is True


from tests.test_route_extend import env  # noqa: E402,F401  (fixture)
