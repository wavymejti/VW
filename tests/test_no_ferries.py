"""
Trips never use a ferry (Dec 2026, product decision).

Tablet test 3 Dec (logs/chat.jsonl index 209, trip 70a4e72a): a line Ostrowite -> Stockholm
was planned over the Gdynia - Karlskrona ferry (303 km, 10 h 27 min), counted as driving, and
day 1 ended in the middle of the Baltic Sea (55.25 N, 17.45 E). Every Directions request goes
through tools/maps_client.get_client(), whose client always adds avoid=ferries.
"""

from unittest.mock import patch

import pytest

import tools.maps_client as mc
import tools.plan_route as pr


@pytest.mark.parametrize("given, expected", [
    (None, ["ferries"]),
    ("", ["ferries"]),
    ("tolls", ["tolls", "ferries"]),
    ("tolls|highways", ["tolls", "highways", "ferries"]),
    (["tolls"], ["tolls", "ferries"]),
    ("ferries", ["ferries"]),
    (["highways", "ferries"], ["highways", "ferries"]),
])
def test_ferries_are_always_avoided(given, expected):
    assert mc.no_ferries(given) == expected


def test_every_directions_request_of_the_client_avoids_ferries(monkeypatch):
    """The client from get_client() adds avoid=ferries to whatever the caller asks for."""
    monkeypatch.setattr(mc, "GOOGLE_MAPS_API_KEY", "AIza" + "x" * 35)
    monkeypatch.setattr(mc, "maps_allows", lambda feature: True)
    client = mc.get_client()
    sent = []
    with patch("googlemaps.client.Client._request", lambda self, url, params, **kw: sent.append(params) or
               {"status": "OK", "routes": []}):
        client.directions("52.4,16.9", "59.3,18.1", waypoints=["via:55.0,17.0"])
        client.directions("52.4,16.9", "59.3,18.1", avoid="tolls")
    assert [p["avoid"] for p in sent] == ["ferries", "tolls|ferries"]


FERRY_ROUTE = {"summary": "E22", "warnings": [], "legs": [{"steps": [
    {"maneuver": "turn-left", "html_instructions": "Turn <b>left</b>"},
    {"maneuver": "ferry", "html_instructions": "Take the <b>Nynäshamn - Visby</b> ferry"}]}]}
ROAD_ROUTE = {"summary": "E4", "warnings": [], "legs": [{"steps": [
    {"maneuver": "turn-left", "html_instructions": "Turn <b>left</b> onto <b>E4</b>"}]}]}


@pytest.mark.parametrize("route, ferry", [
    (FERRY_ROUTE, True),
    (ROAD_ROUTE, False),
    ({"warnings": ["This route includes a ferry."], "legs": []}, True),
    ({"legs": [{"steps": [{"maneuver": "ferry-train", "html_instructions": "Le Shuttle"}]}]}, True),
    ({"legs": [{"steps": [{"html_instructions": "Take the <b>Gdynia - Karlskrona</b> ferry"}]}]}, True),
])
def test_ferry_routes_are_recognised(route, ferry):
    assert mc.route_has_ferry(route) is ferry


def test_a_route_that_still_uses_a_ferry_is_no_route(monkeypatch):
    """avoid=ferries is only a preference: Gdańsk -> Visby (3 Dec) still came with a ferry.
    Such routes are dropped; with none left the answer is [] (as ZERO_RESULTS)."""
    monkeypatch.setattr(mc, "GOOGLE_MAPS_API_KEY", "AIza" + "x" * 35)
    monkeypatch.setattr(mc, "maps_allows", lambda feature: True)
    client = mc.get_client()
    with patch("googlemaps.client.Client._request",
               lambda self, url, params, **kw: {"status": "OK", "routes": [FERRY_ROUTE]}):
        assert client.directions("54.35,18.65", "57.64,18.29") == []
    with patch("googlemaps.client.Client._request",
               lambda self, url, params, **kw: {"status": "OK", "routes": [FERRY_ROUTE, ROAD_ROUTE]}):
        assert client.directions("54.19,18.72", "59.33,18.12") == [ROAD_ROUTE]


def test_get_client_is_the_ferry_free_client(monkeypatch):
    monkeypatch.setattr(mc, "GOOGLE_MAPS_API_KEY", "AIza" + "x" * 35)
    monkeypatch.setattr(mc, "maps_allows", lambda feature: True)
    assert isinstance(mc.get_client(), mc._NoFerryClient)


def test_no_road_route_says_ferries_are_not_used(monkeypatch):
    """An island (no road): the user is told why there is no route."""
    class NoRoad:
        def directions(self, **kw):
            return []
    monkeypatch.setattr(pr, "get_maps_client", lambda: NoRoad())
    res = pr._compute_total_route({"label": "Gdańsk", "lat": 54.35, "lng": 18.65},
                                  {"label": "Visby", "lat": 57.64, "lng": 18.29})
    assert res["status"] == "error"
    assert res["message"].startswith("No route found") and "ferry" in res["message"]


def test_a_line_far_from_any_road_is_told(monkeypatch):
    """Ostrowite -> Stockholm (3 Dec): a line across the Baltic; by road the route keeps far
    from it. The user is told how far, not only that some points were skipped."""
    from tests.test_draw_corridor import KM_LAT, LAT, Motorway, _line
    line = _line(18, lat=LAT + 30 / KM_LAT)                  # 30 km off the only road
    client = Motorway()
    monkeypatch.setattr(pr, "get_maps_client", lambda: client)
    monkeypatch.setattr(pr, "get_weather_forecast", lambda *a, **k: {"status": "error"})
    monkeypatch.setattr(pr, "search_campings", lambda lat, lng, **k: {"status": "success", "results": [
        {"name": "Camp", "lat": LAT, "lng": lng, "place_id": "c"}]})
    res = pr.plan_route({"label": "W", **line[0]}, {"label": "E", **line[-1]}, num_days=1,
                        start_date="2027-05-10", via_points=line[1:-1], fit_drawn_line=True)
    assert res["status"] == "success", res
    far = [w for w in res["warnings"] if w.startswith("The route keeps up to")]
    assert len(far) == 1 and "ferry" in far[0]
    km = int(far[0].split("up to ")[1].split(" km")[0])
    assert 25 <= km <= 35                                     # ~30 km


def test_a_line_along_the_road_is_not_warned(monkeypatch):
    from tests.test_draw_corridor import KM_LAT, LAT, Motorway, _line
    line = _line(18, lat=LAT + 3 / KM_LAT)
    monkeypatch.setattr(pr, "get_maps_client", lambda: Motorway())
    monkeypatch.setattr(pr, "get_weather_forecast", lambda *a, **k: {"status": "error"})
    monkeypatch.setattr(pr, "search_campings", lambda lat, lng, **k: {"status": "success", "results": [
        {"name": "Camp", "lat": LAT, "lng": lng, "place_id": "c"}]})
    res = pr.plan_route({"label": "W", **line[0]}, {"label": "E", **line[-1]}, num_days=1,
                        start_date="2027-05-10", via_points=line[1:-1], fit_drawn_line=True)
    assert res["status"] == "success" and not any(w.startswith("The route keeps up to") for w in res["warnings"])
