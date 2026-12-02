"""
Drawn points reached only by a long detour, and days over the daily limit (Dec 2026).

logs/chat.jsonl index 178 (tablet, 2 Dec): Brezovica -> Venice lagoon, a 346 km line; three
points in the Julian Alps (Vršič closed in winter) made the route 937 km and day 3 Bled ->
Kobarid 352 km / 7.8 h at a 6 h limit. Google routes through such points (no ZERO_RESULTS), so
they are found by measuring the route: thresholds in tools/plan_route.py (DETOUR_*), chosen on the
real routes of index 172-178. Google is mocked here.
"""

import json
import math
import os
from unittest.mock import MagicMock

import pytest

import tools.plan_route as pr
from tests.test_draw_route import _directions, _pt

FIXTURE = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "drawn_routes_offroad.json")))


def _key(p):
    return round(p[0], 6), round(p[1], 6)


def _logged(index):
    return dict(FIXTURE[f"log_index_{index}"]["plan_route"])


class DetourMaps:
    """
    Straight roads between the requested points, except between two consecutive points of
    `detour`: no road across, the road goes `detour_km` north (as Bled -> Kobarid in winter). `slow_from`: requests starting there (a day)
    take `slow` times longer. `wiggle`: every road is `wiggle` times the straight line.
    """

    def __init__(self, detour=(), detour_km=150, slow_from=None, slow=1.0, wiggle=1.0):
        self.detour = {_key((p["lat"], p["lng"])) for p in detour}
        self.dlat = detour_km / 111.0
        self.slow_from, self.slow, self.wiggle = slow_from, slow, wiggle
        self.calls = []

    def directions(self, **kwargs):
        self.calls.append(kwargs)
        wps, out = list(kwargs.get("waypoints") or []), []
        prev = _pt(kwargs["origin"])
        prev_in = _key(prev) in self.detour
        for i, w in enumerate(wps + [kwargs["destination"]]):
            lat, lng = _pt(w)
            if self.wiggle > 1:
                # a road bent away from the straight line: wiggle x longer
                h = math.sqrt(max(self.wiggle ** 2 - 1, 0)) / 2
                out.append(f"via:{(prev[0] + lat) / 2 + (lng - prev[1]) * h},{(prev[1] + lng) / 2 - (lat - prev[0]) * h}")
            here_in = _key((lat, lng)) in self.detour
            if here_in and prev_in:
                out.append(f"via:{(prev[0] + lat) / 2 + self.dlat},{(prev[1] + lng) / 2}")
            if i < len(wps):
                out.append(w)
            prev, prev_in = (lat, lng), here_in
        res = _directions(**{**kwargs, "waypoints": out})
        if self.slow_from and kwargs["origin"] == self.slow_from and kwargs.get("departure_time") != "now":
            for leg in res[0]["legs"]:
                leg["duration"]["value"] = int(leg["duration"]["value"] * self.slow)
        return res


@pytest.fixture
def planner(monkeypatch):
    def use(maps):
        monkeypatch.setattr(pr, "get_maps_client", lambda: maps)
        monkeypatch.setattr(pr, "get_weather_forecast", lambda *a, **k: {"status": "error"})
        monkeypatch.setattr(pr, "search_campings", lambda lat, lng, **k: {"status": "success", "results": [
            {"name": "Camp", "lat": lat, "lng": lng, "place_id": "c"}]})
        return maps
    return use


def _total_calls(maps):
    return [c for c in maps.calls if c.get("departure_time") == "now"]


# ── detour points of a drawn line ────────────────────────────

def test_alpine_points_are_left_out_with_one_more_call(planner):
    """Index 178: the three Julian Alps points (10-12) are found and the route is asked once more."""
    args = _logged(178)
    alps = [args["via_points"][i] for i in FIXTURE["log_index_178"]["detour_via_indices"]]
    maps = planner(DetourMaps(alps))
    result = pr.plan_route(**{**args, "start_date": "2027-05-10"})
    assert result["status"] == "success", result
    total = _total_calls(maps)
    assert len(total) == 2                                    # the route, then once without the 3 points
    assert len([w for w in total[1]["waypoints"] if w.startswith("via:")]) == 17
    assert any(w.startswith("Skipped 3 points of the drawn line that cross an area without a direct road")
               for w in result["warnings"])
    alps_keys = {_key((p["lat"], p["lng"])) for p in alps}
    assert len(result["trip"]["plan_params"]["via_points"]) == 17
    assert not alps_keys & {_key((w["lat"], w["lng"])) for d in result["daily_schedules"] for w in d["waypoints"]}
    assert max(d["driving_km"] for d in result["daily_schedules"]) < 300   # no 352 km day over the Alps


@pytest.mark.parametrize("index", [172, 173, 175, 176])
def test_good_drawings_are_not_touched(planner, index):
    """Roads up to 2.2x the straight line (the good drawings measured at most 2.14): no detour."""
    args = _logged(index)
    maps = planner(DetourMaps(wiggle=2.2))
    result = pr.plan_route(**{**args, "start_date": "2027-05-10", "num_days": 12})
    assert result["status"] == "success", result
    assert len(_total_calls(maps)) == 1
    assert len(result["trip"]["plan_params"]["via_points"]) == 20
    assert not any("direct road" in w for w in result["warnings"])


def test_detour_check_costs_no_call_without_suspects():
    args = _logged(178)
    anchors = [args["origin"], *args["via_points"], args["destination"]]
    maps = DetourMaps()
    kwargs = {"origin": "45.73,15.91", "destination": "45.33,12.52", "departure_time": "now",
              "waypoints": [f"via:{p['lat']},{p['lng']}" for p in args["via_points"]]}
    first = maps.directions(**kwargs)
    routes, skipped = pr.directions_without_detours(maps, kwargs, first, anchors, range(1, 21))
    assert routes is first and skipped == [] and len(maps.calls) == 1


def test_detour_kept_when_leaving_points_out_does_not_help():
    """The retry is only taken when clearly shorter (DETOUR_ACCEPT_SHARE)."""
    args = _logged(178)
    alps = [args["via_points"][i] for i in (10, 11, 12)]
    anchors = [args["origin"], *args["via_points"], args["destination"]]
    kwargs = {"origin": f"{args['origin']['lat']},{args['origin']['lng']}",
              "destination": f"{args['destination']['lat']},{args['destination']['lng']}",
              "waypoints": [f"via:{p['lat']},{p['lng']}" for p in args["via_points"]]}
    maps = DetourMaps(alps)
    first = maps.directions(**kwargs)
    maps.directions = lambda **kw: maps.calls.append(kw) or first     # still the same long route
    routes, skipped = pr.directions_without_detours(maps, kwargs, first, anchors, range(1, 21))
    assert routes is first and skipped == [] and len(maps.calls) == 2


def test_at_most_four_points_go():
    args = _logged(178)
    many = [args["via_points"][i] for i in range(2, 9)]   # 7 points in a row without roads between them
    kwargs = {"origin": f"{args['origin']['lat']},{args['origin']['lng']}",
              "destination": f"{args['destination']['lat']},{args['destination']['lng']}",
              "waypoints": [f"via:{p['lat']},{p['lng']}" for p in args["via_points"]]}
    first = DetourMaps(many, detour_km=300).directions(**kwargs)
    anchors = [args["origin"], *args["via_points"], args["destination"]]
    assert len(pr.detour_via_points(first[0]["legs"], anchors, range(1, 21))) == pr.MAX_DETOUR_VIA


def test_recalculating_a_day_leaves_out_a_detour_point(monkeypatch):
    from navigation import dispatcher
    args = _logged(178)
    bled = {"type": "start", "lat": 46.36, "lng": 14.09}
    kobarid = {"type": "camping", "lat": 46.248, "lng": 13.545}
    alp = {"type": "via", "lat": 46.269, "lng": 13.697}
    near = {"type": "via", "lat": 46.33, "lng": 13.95}
    maps = DetourMaps([alp, kobarid])                       # no road across from the alp to Kobarid
    monkeypatch.setattr("tools.maps_client.get_client", lambda: maps)
    conn, report = MagicMock(), {}
    assert dispatcher._recalculate_day_route(conn, "sid", [bled, near, alp, kobarid], report=report)
    saved = json.loads(conn.execute.call_args.args[1]["wps"])
    assert [(w["type"], w["lat"]) for w in saved] == [("start", 46.36), ("via", 46.33), ("camping", 46.248)]
    assert report["detour_via"] == [{"lat": 46.269, "lng": 13.697}] and "direct road" in report["warning"]
    assert len(maps.calls) == 2 and args


# ── a day over the daily limit ───────────────────────────────

POZNAN = {"label": "Poznań", "lat": 52.4084, "lng": 16.9342}
SALZBURG = {"label": "Salzburg", "lat": 47.8095, "lng": 13.0550}


def _slow_first_day(slow):
    return DetourMaps(slow_from=f"{POZNAN['lat']},{POZNAN['lng']}", slow=slow)


def test_long_day_with_auto_days_gets_one_more_day(planner):
    maps = planner(_slow_first_day(1.6))                 # 5.8 h: 2 days of 2.9 h, day 1 x 1.6 = 4.6 h > 3.75
    result = pr.plan_route(POZNAN, SALZBURG, num_days=1, start_date="2027-05-10", more_days_if_needed=True,
                           max_daily_drive_hours=3.0)
    assert result["status"] == "success", result
    assert max(d["driving_hours"] for d in result["daily_schedules"]) <= 3.0 * pr.LONG_DAY_FACTOR
    assert len(_total_calls(maps)) == 1                  # the re-plan reuses the total route
    assert not any("over your" in w for w in result["warnings"])


def test_long_day_retries_are_capped_then_said(planner):
    maps = planner(_slow_first_day(5.0))                 # day 1 always far too long
    result = pr.plan_route(POZNAN, SALZBURG, num_days=1, start_date="2027-05-10", more_days_if_needed=True,
                           max_daily_drive_hours=3.0)
    assert result["status"] == "success"
    plans = sum(1 for c in maps.calls if c["origin"] == f"{POZNAN['lat']},{POZNAN['lng']}"
                and c.get("departure_time") != "now")
    assert plans == 1 + pr.MAX_LONG_DAY_RETRIES          # first plan + 2 re-plans
    assert any(w.startswith("Day 1 is about") and "over your 3 h a day" in w for w in result["warnings"])


def test_long_day_without_auto_days_is_only_said(planner):
    maps = planner(_slow_first_day(2.5))                 # 3 days of 1.9 h, day 1 x 2.5 = 4.8 h
    result = pr.plan_route(POZNAN, SALZBURG, num_days=3, start_date="2027-05-10", max_daily_drive_hours=3.0)
    assert result["status"] == "success" and result["num_days"] == 3
    assert any(w.startswith("Day 1 is about") for w in result["warnings"])
    assert sum(1 for c in maps.calls if c.get("departure_time") == "now") == 1
