"""
Out-and-back spurs on a single day (Dec 2026).

Tablet test 3 Dec (logs/chat.jsonl index 205, trip a91d8912): the whole route Bylin -> Venezia
was fitted without spurs, but day 3, asked for on its own from the campsite in Austria, went
24 km up to Forno di Zoldo and back for a drawn point near Longarone. The same can happen when a
day is recalculated (Change this part, another campsite). tools/plan_route.directions_without_spurs
checks a day's route for spurs at its drawn points (no Google call) and asks once more without
them. Google is mocked here.
"""

import json
from unittest.mock import MagicMock

import tools.plan_route as pr
from tests.test_draw_corridor import KM_LAT, LAT, Motorway, _answer, _line


def _via(p):
    return f"via:{p['lat']},{p['lng']}"


def _kwargs(points, extra=()):
    return {"origin": f"{LAT},15.0", "destination": f"{LAT},18.0", "mode": "driving",
            "waypoints": [_via(p) for p in points] + list(extra)}


BESIDE = [{"lat": LAT + 3 / KM_LAT, "lng": 15.5 + 0.5 * k} for k in range(5)]   # 3 km off the motorway


def test_points_reached_by_a_spur_are_left_out_with_one_call():
    client = Motorway()
    kw = _kwargs(BESIDE)
    first = client.directions(**kw)
    client.calls.clear()
    routes, dropped = pr.directions_without_spurs(client, kw, first)
    assert len(client.calls) == 1 and "waypoints" not in client.calls[0]
    assert len(dropped) == 5 and pr._route_km(routes) < pr._route_km(first) - 25


def test_no_spur_costs_no_call():
    client = Motorway()
    on_road = [{"lat": LAT, "lng": 15.5 + 0.5 * k} for k in range(5)]
    kw = _kwargs(on_road)
    first = client.directions(**kw)
    client.calls.clear()
    routes, dropped = pr.directions_without_spurs(client, kw, first)
    assert routes is first and dropped == [] and client.calls == []
    assert pr.directions_without_spurs(client, {"origin": "a", "destination": "b"}, first) == (first, [])


def test_stops_always_stay():
    client = Motorway()
    stop = f"{LAT},16.2"                                   # a stop on the road (no "via:")
    kw = _kwargs(BESIDE, extra=[stop])
    first = client.directions(**kw)
    client.calls.clear()
    pr.directions_without_spurs(client, kw, first)
    assert client.calls[0]["waypoints"] == [stop]


def test_a_retry_that_is_not_shorter_is_not_taken():
    """Spur found, but Google's route without the point is no shorter: keep the first route."""
    client = MagicMock()
    foot, tip = {"lat": LAT, "lng": 16.5}, {"lat": LAT + 6 / KM_LAT, "lng": 16.5}
    first = _answer([{"lat": LAT, "lng": 15.0}, foot, tip, foot, {"lat": LAT, "lng": 18.0}])
    client.directions.return_value = _answer([{"lat": LAT, "lng": 15.0}, {"lat": LAT + 1.0, "lng": 16.5},
                                              {"lat": LAT, "lng": 18.0}])
    routes, dropped = pr.directions_without_spurs(client, _kwargs([tip]), first)
    assert routes is first and dropped == [] and client.directions.call_count == 1


def _legs(path):
    return _answer(path)[0]["legs"]


JUNCTION = {"lat": LAT, "lng": 16.5}
TURN = {"lat": LAT + 18 / KM_LAT, "lng": 16.5}            # the road up the valley, 18 km
VALLEY = [{"lat": LAT, "lng": 15.0}, JUNCTION, TURN, JUNCTION, {"lat": LAT, "lng": 18.0}]


def test_a_point_on_the_way_in_is_found_and_the_junction_is_not():
    """Bylin -> Venezia, day 3 (real route, 3 Dec): the point is 8 km up the Zoldo valley, but
    Google turns round further on in Forno di Zoldo — the point is on the spur's way in, not at
    its tip. A point at the junction on the main road (Longarone) is passed anyway: not a spur."""
    legs = _legs(VALLEY)
    on_the_way = {"lat": LAT + 8 / KM_LAT, "lng": 16.5}
    found = pr.spur_points(legs, [on_the_way, JUNCTION, {"lat": LAT, "lng": 17.5}, TURN])
    assert [n for n, _ in found] == [0, 3]
    assert all(abs(km - 36) <= 1.5 for _, km in found)      # 18 km in and 18 km out


def test_mountain_hairpins_are_not_spurs():
    """A road climbing in hairpins: the ends of a 2 km stretch come close, but the turns are
    not far from them — no spur, so no drawn point on a pass is dropped for it."""
    path, lat = [{"lat": LAT, "lng": 15.0}, {"lat": LAT, "lng": 16.0}], LAT
    for k in range(40):                                     # 40 hairpins, 0.25 km legs, 60 m apart
        lng = 16.0 + (0.25 / 68.6 if k % 2 == 0 else 0.0)   # ~0.25 km east / back west (68.6 km/deg at 52°)
        lat += 0.06 / KM_LAT
        path.append({"lat": lat, "lng": lng})
    path.append({"lat": lat + 5 / KM_LAT, "lng": 16.0})
    legs = _legs(path)
    route = pr._with_km(pr._densify(pr._route_path(legs), pr.SPUR_PATH_STEP_KM))
    assert pr._route_spurs(route) == []
    assert pr.spur_points(legs, [path[6]]) == []


def test_plan_route_days_leave_out_spur_points(monkeypatch):
    """A line planned without the fit (chat changes keep every point): each day drops the points
    it reaches by a spur, and they are not saved on the day."""
    line = _line(18, lat=LAT + 3 / KM_LAT)
    client = Motorway()
    monkeypatch.setattr(pr, "get_maps_client", lambda: client)
    monkeypatch.setattr(pr, "get_weather_forecast", lambda *a, **k: {"status": "error"})
    monkeypatch.setattr(pr, "search_campings", lambda lat, lng, **k: {"status": "success", "results": [
        {"name": "Camp", "lat": LAT, "lng": lng, "place_id": "c"}]})
    res = pr.plan_route({"label": "W", **line[0]}, {"label": "E", **line[-1]}, num_days=2,
                        start_date="2027-05-10", via_points=line[1:-1])
    assert res["status"] == "success", res
    days = res["daily_schedules"]
    assert len(days) == 2
    assert not any(w.get("type") == "via" for d in days for w in d["waypoints"])
    assert sum(d["driving_km"] for d in days) < 220           # the motorway, not 18 spurs of ~6 km


def test_recalculating_a_day_leaves_out_spur_points(monkeypatch):
    """Change this part / another campsite: the day's spur points are not saved."""
    from navigation import dispatcher
    client = Motorway()
    monkeypatch.setattr("tools.maps_client.get_client", lambda: client)
    conn, report = MagicMock(), {}
    wps = [{"type": "start", "lat": LAT, "lng": 15.0},
           *[{"type": "via", **p} for p in BESIDE[:3]],
           {"type": "camping", "lat": LAT, "lng": 18.0}]
    assert dispatcher._recalculate_day_route(conn, "sid", wps, report=report)
    saved = json.loads(conn.execute.call_args.args[1]["wps"])
    assert [w["type"] for w in saved] == ["start", "camping"]
    assert len(report["spur_via"]) == 3
    assert conn.execute.call_args.args[1]["km"] < 215
    assert len(client.calls) == 2                               # the day, then once without the spurs
