"""
Named stops (McDonald's, Shell) on short days and near a named town (Dec 2026).

logs/chat.jsonl 1 Dec: find_route_stops(kind=restaurant, query="McDonald's", day_number=N) on
3.1-3.7 h days returned "These days end before lunchtime." without searching, the model asked
"look anyway?" and repeated the same call. Google is mocked here.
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


# ── short days + query ───────────────────────────────────────────────────────

def test_short_day_with_query_gets_a_target_and_is_searched(calls):
    calls["places"] = lambda kind, points, r, q: [_mc_at(points[1], 0.02)]
    res = rs.plan_route_stops([_day(2, 3.2, 260)], "restaurant", day_number=2, query="McDonald's")
    assert res["status"] == "success"
    [t] = res["targets"]
    assert t["day_number"] == 2 and t["on_the_way"] is True
    assert t["reason"] == "on the way (the day ends before lunchtime)"
    assert t["eta"] == "10:36" and abs(t["km"] - 130) < 2      # middle of the day: 1.6 h after 09:00
    assert calls["calls"] == [(3, 15000, "McDonald's")]          # 3 points along the day, found at 15 km
    c = t["candidates"][0]
    assert c["name"] == "McDonald's" and c["off_route_km"] < 3 and c["eta"] and c["detour_km"] < 6
    assert "probes" not in t and "search_radii" not in t


def test_short_day_without_query_is_unchanged(calls):
    res = rs.plan_route_stops([_day(2, 3.2, 260)], "restaurant", day_number=2)
    assert res["targets"] == [] and res["message"] == "These days end before lunchtime."
    assert "query" in res["note"] and calls["calls"] == []       # nothing searched, model told how


def test_day_of_2_8_hours(calls):
    calls["places"] = lambda kind, points, r, q: [_mc_at(points[0])] if r == 30000 else []
    res = rs.plan_route_stops([_day(3, 2.8, 210)], "restaurant", day_number=3, query="McDonald's")
    [t] = res["targets"]
    assert t["candidates"][0]["name"] == "McDonald's"
    assert calls["calls"] == [(3, 15000, "McDonald's"), (3, 30000, "McDonald's")]   # max 6 calls


def test_lunch_too_close_to_the_end_says_so(calls):
    # 3.6 h from 09:00: the clock reaches 12:45 with < 0.5 h left
    res = rs.plan_route_stops([_day(1, 3.6, 300)], "restaurant", query="McDonald's")
    assert res["targets"][0]["reason"] == "on the way (lunchtime is too close to the day's end)"


def test_nothing_found_tells_the_model_what_to_do_instead(calls):
    res = rs.plan_route_stops([_day(2, 3.2, 260)], "restaurant", day_number=2, query="Nando's")
    t = res["targets"][0]
    assert t["candidates"] == []
    assert "Nando's within 30 km of the day's route" in t["note"] and "same result" in t["note"]


def test_short_city_day_uses_one_point(calls):
    res = rs.plan_route_stops([_day(1, 0.8, 40)], "restaurant", query="pizza")
    assert calls["calls"][0] == (1, 15000, "pizza")


def test_lunch_days_keep_their_lunch_and_short_days_are_added(calls):
    trip = [_day(1, 6.0, 500), _day(2, 3.2, 260, start=(50.0, 12.0))]
    res = rs.plan_route_stops(trip, "restaurant", query="McDonald's")
    assert [(t["day_number"], t["reason"]) for t in res["targets"]] == [
        (1, "lunchtime"), (2, "on the way (the day ends before lunchtime)")]
    # lunch point from 5 km; the one short day from 3 points, starting at 15 km
    assert calls["calls"] == [(1, 5000, "McDonald's"), (4, 15000, "McDonald's"), (4, 30000, "McDonald's")]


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


def test_stay_day_with_query_has_no_target(calls):
    trip = [_day(1, 3.0, 230), {"day_number": 2, "route_polyline": None, "waypoints": [{"type": "stay"}]}]
    res = rs.plan_route_stops(trip, "restaurant", day_number=2, query="McDonald's")
    assert res["targets"] == [] and calls["calls"] == []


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
    assert calls["calls"] == [(1, 5000, "McDonald's")]       # around the town, the usual radii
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
    _geo(monkeypatch, 50.0, 6.0)
    rs.plan_route_stops([_day(1, 3.0, 230)], "fuel", near="Aachen")
    assert calls["calls"][0] == (1, 5000, None)


# ── chat tool and endpoint ───────────────────────────────────────────────────

def test_chat_tool_passes_near_and_query(monkeypatch):
    from navigation import dispatcher
    seen = {}

    def fake_plan(schedules, kind, vehicle, departure, day_number, query=None, near=None):
        seen.update(kind=kind, day=day_number, query=query, near=near)
        return {"status": "success", "targets": []}

    monkeypatch.setattr("tools.route_stops.plan_route_stops", fake_plan)
    monkeypatch.setattr("tools.trip_store.get_trip_data", lambda tid: None)
    dispatcher._handle_find_route_stops({"kind": "restaurant", "query": "McDonald's", "near": "Leipzig",
                                         "day_number": 2, "schedules": [_day(2, 3.2, 260)]})
    assert seen == {"kind": "restaurant", "day": 2, "query": "McDonald's", "near": "Leipzig"}
    tool = next(t for t in dispatcher.OPENAI_TOOL_DEFINITIONS if t["function"]["name"] == "find_route_stops")
    props = tool["function"]["parameters"]["properties"]
    assert "near" in props and "near" in props["query"]["description"]
    assert "look anyway" in tool["function"]["description"]


def test_endpoint_passes_near(monkeypatch):
    from tools import server
    seen = {}

    def fake_plan(schedules, kind, vehicle, departure, day_number, query=None, near=None):
        seen.update(query=query, near=near, day=day_number)
        return {"status": "success", "targets": []}

    monkeypatch.setattr("tools.route_stops.plan_route_stops", fake_plan)
    monkeypatch.setattr(server, "_get_trip_data", lambda tid: {"daily_schedules": [_day(2, 3.2, 260)]})
    monkeypatch.setattr("tools.user_memory.remembered_vehicle", lambda uid: None)
    client = server.app.test_client()
    r = client.post("/api/route_stops", json={"trip_id": "t", "kind": "restaurant", "day_number": 2,
                                              "query": "McDonald's", "near": "Leipzig"})
    assert r.status_code == 200
    assert seen == {"query": "McDonald's", "near": "Leipzig", "day": 2}


# ── the user's real days (read once from the DB, only the fields route_stops reads) ──

@pytest.mark.parametrize("trip,day", [("cf708af5", 2), ("5e6fca98", 3)])
def test_real_short_days_now_search_mcdonalds(calls, trip, day):
    days = [d for d in json.load(open(FIXTURE)) if d["trip"] == trip]
    assert days[0]["driving_hours"] in (3.2, 3.7)
    assert rs.find_targets(days, "restaurant", day_number=day) == []   # no lunch point by the clock
    calls["places"] = lambda kind, points, r, q: [_mc_at(points[1], 0.01)]
    res = rs.plan_route_stops(days, "restaurant", day_number=day, query="McDonald's")
    [t] = res["targets"]
    assert t["on_the_way"] and "before lunchtime" not in res.get("message", "")
    assert calls["calls"] == [(3, 15000, "McDonald's")]
    assert t["candidates"][0]["name"] == "McDonald's"
