"""
Food stops at any time, named stops (McDonald's, Shell) on short days, near a town (Dec 2026).

logs/chat.jsonl 1 Dec: find_route_stops(kind=restaurant, query="McDonald's", day_number=N) on
3.1-3.7 h days returned "These days end before lunchtime." without searching, the model asked
"look anyway?" and repeated the same call. Then the user: food is not tied to a lunchtime ("when
I want to eat, I want to eat"): every driving day is searched along its length, `at` picks a
time. Google is mocked here.
"""

import json
import math
import os

import pytest
from googlemaps.convert import encode_polyline

import tools.route_stops as rs
from tools import google_stops

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "short_days_route_stops.json")


def _line_km(start, km, n=200):
    lat, lng = start
    dlng = km / (111.32 * math.cos(math.radians(lat)))
    return encode_polyline([{"lat": lat, "lng": lng + dlng * i / n} for i in range(n + 1)])


def _day(n, hours, km, start=(50.0, 5.0)):
    return {"day_number": n, "driving_hours": hours, "route_polyline": _line_km(start, km),
            "waypoints": [{"type": "start"}, {"type": "camping"}]}


@pytest.fixture(autouse=True)
def _google_on(monkeypatch):
    monkeypatch.setattr(google_stops, "available", lambda: True)
    google_stops._cache.clear()
    rs._geocoded.clear()


@pytest.fixture
def calls(monkeypatch):
    """find_places mock: records (number of points, radius, query); finds nothing unless told."""
    log = {"calls": [], "places": lambda kind, points, radius_m, query: []}

    def fake(kind, points, radius_m=5000, query=None):
        log["calls"].append((len(points), radius_m, query))
        return log["places"](kind, points, radius_m, query)

    monkeypatch.setattr(google_stops, "find_places", fake)
    return log


def _mc_at(point, dlat=0.0, pid="mc"):
    return {"place_id": pid, "name": "McDonald's", "kind": "restaurant",
            "lat": point["lat"] + dlat, "lng": point["lng"], "address": "A9"}


# ── food on short days ───────────────────────────────────────────────────────

def test_short_day_with_query_gets_a_target_and_is_searched(calls):
    calls["places"] = lambda kind, points, r, q: [_mc_at(points[1], 0.02)]
    res = rs.plan_route_stops([_day(2, 3.2, 260)], "restaurant", day_number=2, query="McDonald's")
    assert res["status"] == "success"
    [t] = res["targets"]
    assert t["day_number"] == 2 and t["on_the_way"] is True
    assert t["reason"] == "food stop on the way"
    assert t["eta"] == "10:36" and abs(t["km"] - 130) < 2      # middle of the day: 1.6 h after 09:00
    assert calls["calls"] == [(3, 15000, "McDonald's")]          # 3 points along the day, found at 15 km
    c = t["candidates"][0]
    assert c["name"] == "McDonald's" and c["off_route_km"] < 3 and c["eta"] and c["detour_km"] < 6
    assert "probes" not in t and "search_radii" not in t


def test_short_day_without_query_is_searched_too(calls):
    """No lunchtime any more: a 2.8 h day without a name gets places to eat (Nearby, 5 km first)."""
    calls["places"] = lambda kind, points, r, q: [_mc_at(points[2], 0.01, "diner")]
    res = rs.plan_route_stops([_day(2, 2.8, 210)], "restaurant", day_number=2)
    [t] = res["targets"]
    assert t["reason"] == "food stop on the way" and "message" not in res
    assert calls["calls"] == [(3, 5000, None)]
    assert t["candidates"][0]["place_id"] == "diner" and t["candidates"][0]["eta"] > t["eta"]


def test_day_of_2_8_hours(calls):
    calls["places"] = lambda kind, points, r, q: [_mc_at(points[0])] if r == 30000 else []
    res = rs.plan_route_stops([_day(3, 2.8, 210)], "restaurant", day_number=3, query="McDonald's")
    [t] = res["targets"]
    assert t["candidates"][0]["name"] == "McDonald's"
    assert calls["calls"] == [(3, 15000, "McDonald's"), (3, 30000, "McDonald's")]   # max 6 calls


def test_at_a_time_on_a_long_day(calls):
    res = rs.plan_route_stops([_day(1, 6.0, 480)], "restaurant", at="15:30", query="McDonald's")
    [t] = res["targets"]
    assert t["eta"] == "15:30" and t["reason"] == "around 15:30" and res["at"] == "15:30"
    assert calls["calls"][0] == (1, 5000, "McDonald's")          # one point, the usual radii


def test_at_a_time_after_the_day_ends_is_the_days_end(calls):
    res = rs.plan_route_stops([_day(1, 3.0, 230)], "restaurant", at="15:30")
    [t] = res["targets"]
    assert t["reason"] == "at the day's end (you arrive before 15:30)"
    assert abs(t["km"] - 230) < 2 and t["eta"] == "12:15"
    assert rs.plan_route_stops([_day(1, 3.0, 230)], "restaurant", at="15")["at"] == "15:00"


def test_at_that_is_not_a_time(calls):
    res = rs.plan_route_stops([_day(1, 3.0, 230)], "restaurant", at="evening")
    assert res["status"] == "error" and calls["calls"] == []


def test_nothing_found_tells_the_model_what_to_do_instead(calls):
    res = rs.plan_route_stops([_day(2, 3.2, 260)], "restaurant", day_number=2, query="Nando's")
    t = res["targets"][0]
    assert t["candidates"] == []
    assert "Nando's within 30 km of the day's route" in t["note"] and "same result" in t["note"]


def test_short_city_day_uses_one_point(calls):
    res = rs.plan_route_stops([_day(1, 0.8, 40)], "restaurant", query="pizza")
    assert calls["calls"][0] == (1, 15000, "pizza")


def test_every_day_gets_food_long_or_short(calls):
    trip = [_day(1, 6.0, 500), _day(2, 3.2, 260, start=(50.0, 12.0))]
    res = rs.plan_route_stops(trip, "restaurant", query="McDonald's")
    assert [(t["day_number"], t["reason"]) for t in res["targets"]] == [
        (1, "food stop on the way"), (2, "food stop on the way")]
    # several days: the middle of each
    assert calls["calls"] == [(2, 15000, "McDonald's"), (2, 30000, "McDonald's")]


def test_stops_panel_whole_trip_without_query_is_capped(calls):
    """The Stops panel asks for the whole trip, no name: one Nearby call per day (6 days max)."""
    trip = [_day(n, 5.0, 400) for n in range(1, 10)]
    res = rs.plan_route_stops(trip, "restaurant")
    assert len(res["targets"]) == 6 and "7, 8, 9" in res["note"]
    assert calls["calls"] == [(6, 5000, None), (6, 15000, None)]   # 6 calls, 12 if nothing at 5 km


def test_many_short_days_are_capped(calls):
    trip = [_day(n, 3.0, 230) for n in range(1, 10)]
    res = rs.plan_route_stops(trip, "restaurant", query="McDonald's")
    assert [t["day_number"] for t in res["targets"]] == [1, 2, 3, 4, 5, 6]
    assert "7, 8, 9" in res["note"]
    assert max(n for n, _, _ in calls["calls"]) == 6             # one point per day


def test_fuel_with_brand_on_a_day_without_a_fuel_stop(calls):
    res = rs.plan_route_stops([_day(1, 3.0, 250)], "fuel", query="Shell")
    [t] = res["targets"]
    assert t["reason"] == "on the way (no fuel stop needed on this day)"
    res = rs.plan_route_stops([_day(1, 3.0, 250)], "fuel")
    assert res["targets"] == [] and res["message"] == "No fuel stop needed on these days."


def test_fuel_brand_uses_the_planned_stop_when_there_is_one(calls):
    trip = [_day(1, 6.0, 500), _day(2, 5.5, 450, start=(50.0, 12.0))]
    res = rs.plan_route_stops(trip, "fuel", query="Shell")
    assert [t["day_number"] for t in res["targets"]] == [2] and not res["targets"][0].get("on_the_way")


def test_ev_brand_on_a_short_day(calls):
    res = rs.plan_route_stops([_day(1, 2.0, 150)], "ev_charging", "ev", query="IONITY")
    assert res["targets"][0]["reason"] == "on the way (no charging needed on this day)"


def _with_stay(stay_wps=None):
    return [_day(1, 3.0, 230), {"day_number": 2, "route_polyline": None,
                                "waypoints": stay_wps if stay_wps is not None else
                                [{"type": "stay", "label": "Camp Elbe", "lat": 51.0, "lng": 12.0}]},
            _day(3, 3.0, 230, start=(51.0, 12.0))]


def test_stay_day_with_query_searches_around_the_campsite(calls):
    calls["places"] = lambda kind, points, r, q: [_mc_at(points[0], 0.03)]
    res = rs.plan_route_stops(_with_stay(), "restaurant", day_number=2, query="McDonald's")
    [t] = res["targets"]
    assert t["stay_day"] and t["reason"] == "near Camp Elbe (stay day)" and t["eta"] is None
    assert t["point"] == {"lat": 51.0, "lng": 12.0} and "anchor" not in t
    assert calls["calls"] == [(1, 5000, "McDonald's")]
    c = t["candidates"][0]
    assert 3 < c["from_point_km"] < 4 and "off_route_km" not in c and "eta" not in c
    assert "can't be added" in t["note"] and "before lunchtime" not in res.get("message", "")


def test_stay_day_without_coordinates_uses_the_end_of_the_day_before(calls):
    res = rs.plan_route_stops(_with_stay([{"type": "stay"}]), "restaurant", day_number=2)
    t = res["targets"][0]
    assert t["reason"] == "near the campsite (stay day)" and abs(t["point"]["lng"] - 8.21) < 0.01
    assert calls["calls"] == [(1, 5000, None), (1, 15000, None)]  # food: searched even without query


def test_stay_day_fuel_without_query_is_said_without_promising_query(calls):
    res = rs.plan_route_stops(_with_stay(), "fuel", day_number=2)
    assert res["status"] == "success" and res["targets"] == []
    assert res["message"] == "Day 2 is a stay day (no driving)."
    assert "near=" in res["note"] and "whole day is searched" not in res["note"]
    assert calls["calls"] == []


def test_stay_day_near_a_town(monkeypatch, calls):
    _geo(monkeypatch, 51.05, 13.0)
    calls["places"] = lambda kind, points, r, q: [_mc_at(points[0])]
    res = rs.plan_route_stops(_with_stay(), "restaurant", day_number=2, query="McDonald's", near="Dresden")
    t = res["targets"][0]
    assert t["reason"] == "near Dresden (stay day)" and t["candidates"][0]["from_point_km"] == 0.0


@pytest.mark.parametrize("day", [12, 0, "x"])
def test_day_outside_the_trip_is_an_error(calls, day):
    res = rs.plan_route_stops(_with_stay(), "restaurant", day_number=day, query="McDonald's")
    assert res["status"] == "error" and calls["calls"] == []
    if day != "x":
        assert res["message"] == "Trip has days 1–3."


def test_query_hint_only_when_there_is_a_day_to_search(calls):
    only_stay = [{"day_number": 1, "route_polyline": None, "waypoints": [{"type": "stay"}]}]
    res = rs.plan_route_stops(only_stay, "fuel")
    assert res["targets"] == [] and "note" not in res and res["message"] == "No driving days to search along."


def test_add_route_stop_refuses_a_stay_day(monkeypatch):
    """Stay-day places are only told to the user: add_route_stop rejects the day."""
    from navigation import route_stop_add

    class Conn:
        def execute(self, *a, **k):
            class R:
                def fetchone(self):
                    return ("d2", [{"type": "stay", "lat": 51.0, "lng": 12.0}], None)
            return R()

    class Begin:
        def __enter__(self):
            return Conn()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr("tools.trip_store.get_trip_data", lambda tid: {"daily_schedules": []})
    monkeypatch.setattr("tools.db.get_engine", lambda: type("E", (), {"begin": lambda self: Begin()})())
    res = route_stop_add.add_route_stop("t", 2, {"name": "McDonald's", "lat": 51.0, "lng": 12.03},
                                        "restaurant", None)
    assert res == {"status": "error", "message": "Day 2 has no driving."}


def test_food_along_the_day_offers_early_middle_and_late(calls):
    """Three diners at the first stretch right on the route, one each later: not all three early."""
    def places(kind, points, r, q):
        a, b, c = points
        return ([_mc_at(a, 0.001 * i, f"early{i}") for i in range(3)]
                + [_mc_at(b, 0.004, "middle"), _mc_at(c, 0.006, "late")])
    calls["places"] = places
    t = rs.plan_route_stops([_day(2, 3.2, 260)], "restaurant", day_number=2)["targets"][0]
    assert [c["place_id"] for c in t["candidates"]] == ["early0", "middle", "late"]
    assert [c["eta"] for c in t["candidates"]] == sorted(c["eta"] for c in t["candidates"])


# ── near ─────────────────────────────────────────────────────────────────────

def _geo(monkeypatch, lat, lng, seen=None):
    class Client:
        def geocode(self, name):
            if seen is not None:
                seen.append(name)
            return [{"geometry": {"location": {"lat": lat, "lng": lng}}, "formatted_address": f"{name}, DE"}]
    monkeypatch.setattr("tools.maps_client.get_client", lambda: Client())


def test_near_a_town_on_the_route_picks_the_closest_day(monkeypatch, calls):
    trip = [_day(1, 6.0, 500), _day(2, 3.2, 260, start=(51.0, 12.0))]
    seen = []
    _geo(monkeypatch, 51.05, 13.0, seen)            # ~5 km north of day 2, ~70 km into it
    calls["places"] = lambda kind, points, r, q: [_mc_at(points[0], -0.02)]
    res = rs.plan_route_stops(trip, "restaurant", query="McDonald's", near="Dresden")
    [t] = res["targets"]
    assert t["day_number"] == 2 and t["reason"] == "near Dresden"
    assert t["near"]["off_route_km"] < 6 and not t.get("far_from_route")
    assert abs(t["km"] - 70) < 3
    # the town and the route's closest point to it (the motorway exit), the usual radii
    assert calls["calls"] == [(2, 5000, "McDonald's")]
    assert t["candidates"][0]["off_route_km"] < 4 and t["candidates"][0]["eta"]
    rs.plan_route_stops(trip, "restaurant", query="McDonald's", near="dresden ")
    assert seen == ["Dresden"]                               # geocoded once


def test_near_far_from_the_route_is_said_and_route_not_changed(monkeypatch, calls):
    trip = [_day(1, 3.2, 260, start=(51.0, 12.0))]
    _geo(monkeypatch, 51.6, 12.5)                            # ~65 km north
    calls["places"] = lambda kind, points, r, q: [_mc_at(points[0])]
    res = rs.plan_route_stops(trip, "restaurant", query="McDonald's", near="Wittenberg")
    t = res["targets"][0]
    assert t["far_from_route"] is True and t["near"]["off_route_km"] > 60
    assert "NOT changed" in t["note"] and "modify_route" in t["note"]
    assert t["candidates"][0]["off_route_km"] > 60 and t["candidates"][0]["detour_km"] > 120
    assert calls["calls"] == [(1, 5000, "McDonald's")]       # far away: only the town
    assert trip[0]["route_polyline"] == _line_km((51.0, 12.0), 260)


def test_near_on_a_given_day(monkeypatch, calls):
    trip = [_day(1, 6.0, 500), _day(2, 3.2, 260, start=(51.0, 12.0))]
    _geo(monkeypatch, 51.05, 13.0)
    res = rs.plan_route_stops(trip, "restaurant", day_number=1, query="McDonald's", near="Dresden")
    assert res["targets"][0]["day_number"] == 1 and res["targets"][0]["far_from_route"]


def test_near_not_found_or_geocoding_off(monkeypatch, calls):
    class Empty:
        def geocode(self, name):
            return []
    monkeypatch.setattr("tools.maps_client.get_client", lambda: Empty())
    res = rs.plan_route_stops([_day(1, 3.0, 230)], "restaurant", query="McDonald's", near="Nowhereville")
    assert res["status"] == "error" and "Nowhereville" in res["message"]

    def off():
        raise ValueError("switched off")
    monkeypatch.setattr("tools.maps_client.get_client", off)
    res = rs.plan_route_stops([_day(1, 3.0, 230)], "restaurant", query="McDonald's", near="Leipzig")
    assert res["status"] == "error" and calls["calls"] == []


def test_near_without_query_searches_by_type(monkeypatch, calls):
    _geo(monkeypatch, 50.0, 6.0)                             # on the route: the town alone
    rs.plan_route_stops([_day(1, 3.0, 230)], "fuel", near="Aachen")
    assert calls["calls"][0] == (1, 5000, None)


def test_near_prefers_the_place_at_the_motorway_over_the_centre(monkeypatch, calls):
    _geo(monkeypatch, 50.12, 6.0)                            # ~13 km off the route
    centre, exit_ = {"lat": 50.12, "lng": 6.0}, {"lat": 50.0, "lng": 6.0}
    calls["places"] = lambda kind, points, r, q: [_mc_at(centre, 0.0, "town"), _mc_at(exit_, 0.005, "exit")]
    t = rs.plan_route_stops([_day(1, 3.0, 230)], "restaurant", query="McDonald's", near="Town")["targets"][0]
    assert [c["place_id"] for c in t["candidates"]] == ["exit", "town"]


# ── chat tool and endpoint ───────────────────────────────────────────────────

def test_chat_tool_passes_near_and_query(monkeypatch):
    from navigation import dispatcher
    seen = {}

    def fake_plan(schedules, kind, vehicle, departure, day_number, query=None, near=None, at=None):
        seen.update(kind=kind, day=day_number, query=query, near=near, at=at)
        return {"status": "success", "targets": []}

    monkeypatch.setattr("tools.route_stops.plan_route_stops", fake_plan)
    monkeypatch.setattr("tools.trip_store.get_trip_data", lambda tid: None)
    dispatcher._handle_find_route_stops({"kind": "restaurant", "query": "McDonald's", "near": "Leipzig",
                                         "at": "15:00", "day_number": 2, "schedules": [_day(2, 3.2, 260)]})
    assert seen == {"kind": "restaurant", "day": 2, "query": "McDonald's", "near": "Leipzig", "at": "15:00"}
    tool = next(t for t in dispatcher.OPENAI_TOOL_DEFINITIONS if t["function"]["name"] == "find_route_stops")
    props = tool["function"]["parameters"]["properties"]
    assert "near" in props and "at" in props and "near" in props["query"]["description"]
    assert "12:45" not in tool["function"]["description"] and "lunch" not in tool["function"]["description"]
    assert "look anyway" in tool["function"]["description"]


def test_endpoint_passes_near(monkeypatch):
    from tools import server
    seen = {}

    def fake_plan(schedules, kind, vehicle, departure, day_number, query=None, near=None, at=None):
        seen.update(query=query, near=near, day=day_number, at=at)
        return {"status": "success", "targets": []}

    monkeypatch.setattr("tools.route_stops.plan_route_stops", fake_plan)
    monkeypatch.setattr(server, "_get_trip_data", lambda tid: {"daily_schedules": [_day(2, 3.2, 260)]})
    monkeypatch.setattr("tools.user_memory.remembered_vehicle", lambda uid: None)
    client = server.app.test_client()
    r = client.post("/api/route_stops", json={"trip_id": "t", "kind": "restaurant", "day_number": 2,
                                              "query": "McDonald's", "near": "Leipzig", "at": "15:00"})
    assert r.status_code == 200
    assert seen == {"query": "McDonald's", "near": "Leipzig", "day": 2, "at": "15:00"}


# ── the user's real days (read once from the DB, only the fields route_stops reads) ──

@pytest.mark.parametrize("trip,day", [("cf708af5", 2), ("5e6fca98", 3)])
def test_real_short_days_now_search_mcdonalds(calls, trip, day):
    days = [d for d in json.load(open(FIXTURE)) if d["trip"] == trip]
    assert days[0]["driving_hours"] in (3.2, 3.7)                 # had no lunch point by the clock
    calls["places"] = lambda kind, points, r, q: [_mc_at(points[1], 0.01)]
    res = rs.plan_route_stops(days, "restaurant", day_number=day, query="McDonald's")
    [t] = res["targets"]
    assert t["on_the_way"] and t["reason"] == "food stop on the way" and "message" not in res
    assert calls["calls"] == [(3, 15000, "McDonald's")]
    assert t["candidates"][0]["name"] == "McDonald's"
