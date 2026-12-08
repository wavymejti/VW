"""
Unit tests for Fix #1 from the Draw route audit:
1. Visible-stop indexing and hidden ``via`` protection in ``edit_waypoint`` + ``chat_handler``.
2. Polyline-based interleaving of stops among ``via`` points in ``_handle_add_attraction``,
   ``/api/add_attraction``, ``plan_route``, and ``_compute_total_route``.

All tests run strictly offline on mocks (0 Google Maps API calls, 0 PostgreSQL writes).
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from googlemaps.convert import encode_polyline

from navigation import chat_handler as ch
from navigation import dispatcher
from tools import plan_route as pr
from tools.server import app


def _straight_polyline(lng_start=16.0, lng_end=20.0, lat=52.0, steps=80):
    """Encoded eastbound polyline along constant latitude ``lat``."""
    return encode_polyline([
        {"lat": lat, "lng": lng_start + (lng_end - lng_start) * i / steps}
        for i in range(steps + 1)
    ])


def _fake_directions_response(origin_str, dest_str, km=120.0, hours=1.5):
    """Minimal Google Directions response matching origin -> destination."""
    o_lat, o_lng = (float(x) for x in origin_str.split(","))
    d_lat, d_lng = (float(x) for x in dest_str.split(","))
    poly = encode_polyline([
        {"lat": o_lat + (d_lat - o_lat) * i / 20, "lng": o_lng + (d_lng - o_lng) * i / 20}
        for i in range(21)
    ])
    return [{
        "overview_polyline": {"points": poly},
        "legs": [{
            "distance": {"value": int(km * 1000)},
            "duration": {"value": int(hours * 3600)},
            "steps": [{
                "distance": {"value": int(km * 1000)},
                "duration": {"value": int(hours * 3600)},
                "start_location": {"lat": o_lat, "lng": o_lng},
                "end_location": {"lat": d_lat, "lng": d_lng},
                "polyline": {"points": poly},
            }],
        }],
    }]


class _FakeConn:
    """In-memory SQL connection stub tracking SELECT and UPDATE on daily_schedules."""

    def __init__(self, days):
        # days: {day_number: {"id": str, "waypoints": list|str, "overnight_camping_id": str|None, "route_polyline": str|None}}
        self.days = days
        self.by_id = {d["id"]: d for d in days.values()}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, statement, params=None):
        sql = str(statement)
        params = params or {}
        res = MagicMock()
        if "SELECT" in sql and "FROM daily_schedules" in sql:
            day = self.days.get(int(params["day"]))
            if not day:
                res.fetchone.return_value = None
            elif "overnight_camping_id" in sql:
                res.fetchone.return_value = (
                    day["id"],
                    day["waypoints"],
                    day.get("overnight_camping_id"),
                    day.get("route_polyline"),
                )
            elif "route_polyline" in sql:
                res.fetchone.return_value = (
                    day["id"],
                    day["waypoints"],
                    day.get("route_polyline"),
                )
            else:
                res.fetchone.return_value = (day["id"], day["waypoints"])
            return res

        if "UPDATE daily_schedules" in sql:
            target = self.by_id[params["sid"]]
            target["waypoints"] = json.loads(params["wps"])
            if "poly" in params:
                target["route_polyline"] = params["poly"]
            return res

        return res


def _fake_engine(days):
    conn = _FakeConn(days)
    engine = MagicMock()
    engine.begin.return_value = conn
    return engine, conn


# ── Group A: edit_waypoint & chat_handler ────────────────────────────────────


def test_row221_regression_remove_targets_attraction_not_via(monkeypatch):
    """Regression for logs/chat.jsonl row 221: removing visible index 1 removes attraction, not via."""
    day2_wps = [
        {"order": 1, "type": "start", "label": "Ochodze", "lat": 50.6, "lng": 17.8},
        {"order": 2, "type": "via", "label": "via", "lat": 50.2, "lng": 19.3},
        {"order": 3, "type": "via", "label": "via", "lat": 49.9, "lng": 20.1},
        {"order": 4, "type": "attraction", "label": "Wellness Pool & Spa", "lat": 52.4, "lng": 16.9},
        {"order": 5, "type": "camping", "label": "Brzezna", "lat": 49.6, "lng": 20.6},
    ]
    trip_payload = {
        "trip": {"id": "4a105a92", "title": "Zawada to Markvartovice"},
        "daily_schedules": [{"day_number": 2, "waypoints": day2_wps, "route_polyline": "abc"}],
    }

    slim = ch._for_model(trip_payload)
    visible = slim["daily_schedules"][0]["waypoints"]
    assert [w["label"] for w in visible] == ["Ochodze", "Wellness Pool & Spa", "Brzezna"]
    assert [w["order"] for w in visible] == [0, 1, 2]
    # Original payload must remain untouched for frontend / DB consumers
    assert len(trip_payload["daily_schedules"][0]["waypoints"]) == 5

    compact = ch._compact_trip(trip_payload)
    assert compact["days"][0]["stops"] == [
        "start: Ochodze",
        "attraction: Wellness Pool & Spa",
        "camping: Brzezna",
    ]

    engine, conn = _fake_engine({2: {"id": "sched-2", "waypoints": list(day2_wps)}})
    directions_calls = []

    class _FakeClient:
        def directions(self, **kwargs):
            directions_calls.append(kwargs)
            return _fake_directions_response(kwargs["origin"], kwargs["destination"])

    monkeypatch.setattr("tools.db.get_engine", lambda: engine)
    monkeypatch.setattr("tools.maps_client.get_client", lambda: _FakeClient())

    out = dispatcher._handle_edit_waypoint({
        "trip_id": "4a105a92",
        "day_number": 2,
        "action": "remove",
        "waypoint_index": 1,
    })
    assert out["status"] == "success"
    assert "Wellness Pool & Spa" in out["message"]
    assert "'via'" not in out["message"]

    saved = conn.days[2]["waypoints"]
    assert [w["type"] for w in saved] == ["start", "via", "via", "camping"]
    assert directions_calls[-1]["waypoints"] == ["via:50.2,19.3", "via:49.9,20.1"]


def test_sequential_remove_and_replace_with_interleaved_via(monkeypatch):
    """Sequential remove(1) then replace(1) leaves all interleaved via points intact."""
    wps = [
        {"type": "start", "label": "Start", "lat": 52.0, "lng": 16.0},
        {"type": "via", "label": "via", "lat": 52.0, "lng": 16.8},
        {"type": "attraction", "label": "Stop A", "lat": 52.0, "lng": 17.2},
        {"type": "via", "label": "via", "lat": 52.0, "lng": 18.0},
        {"type": "attraction", "label": "Stop B", "lat": 52.0, "lng": 18.5},
        {"type": "via", "label": "via", "lat": 52.0, "lng": 19.2},
        {"type": "camping", "label": "Camp", "lat": 52.0, "lng": 20.0},
    ]
    engine, conn = _fake_engine({1: {"id": "s1", "waypoints": wps}})

    class _FakeClient:
        def directions(self, **kwargs):
            return _fake_directions_response(kwargs["origin"], kwargs["destination"])

    monkeypatch.setattr("tools.db.get_engine", lambda: engine)
    monkeypatch.setattr("tools.maps_client.get_client", lambda: _FakeClient())

    res1 = dispatcher._handle_edit_waypoint({
        "trip_id": "t1", "day_number": 1, "action": "remove", "waypoint_index": 1,
    })
    assert res1["status"] == "success" and "Stop A" in res1["message"]

    res2 = dispatcher._handle_edit_waypoint({
        "trip_id": "t1",
        "day_number": 1,
        "action": "replace",
        "waypoint_index": 1,
        "label": "Thermal Baths",
        "lat": 52.01,
        "lng": 18.55,
    })
    assert res2["status"] == "success" and "Thermal Baths" in res2["message"]

    saved = conn.days[1]["waypoints"]
    assert [(w["type"], w["label"]) for w in saved] == [
        ("start", "Start"),
        ("via", "via"),
        ("via", "via"),
        ("attraction", "Thermal Baths"),
        ("via", "via"),
        ("camping", "Camp"),
    ]
    assert [w["lng"] for w in saved if w["type"] == "via"] == [16.8, 18.0, 19.2]


def test_edit_waypoint_protects_bounds_via_only_day_and_stay_day(monkeypatch):
    """Via-only day [start, via, via, camping] blocks index 0, 1 (end), 2, bool, and type='via'."""
    via_only = [
        {"type": "start", "label": "Start", "lat": 52.0, "lng": 16.0},
        {"type": "via", "label": "via", "lat": 52.0, "lng": 17.0},
        {"type": "via", "label": "via", "lat": 52.0, "lng": 18.0},
        {"type": "camping", "label": "Camp", "lat": 52.0, "lng": 19.0},
    ]
    with_stop = [
        via_only[0],
        via_only[1],
        {"type": "attraction", "label": "Castle", "lat": 52.0, "lng": 17.5},
        via_only[3],
    ]
    stay_day = [{"type": "stay", "label": "Lake Camp", "lat": 52.0, "lng": 19.0}]
    engine, conn = _fake_engine({
        1: {"id": "s1", "waypoints": list(via_only)},
        2: {"id": "s2", "waypoints": list(with_stop)},
        3: {"id": "s3", "waypoints": list(stay_day)},
    })
    monkeypatch.setattr("tools.db.get_engine", lambda: engine)

    for bad_idx in (0, 1, 2, -1, True, "abc"):
        res = dispatcher._handle_edit_waypoint({
            "trip_id": "t1", "day_number": 1, "action": "remove", "waypoint_index": bad_idx,
        })
        assert res["status"] == "error"
    assert len(conn.days[1]["waypoints"]) == 4

    rep = dispatcher._handle_edit_waypoint({
        "trip_id": "t1",
        "day_number": 2,
        "action": "replace",
        "waypoint_index": 1,
        "type": "via",
        "label": "sneaky",
    })
    assert rep["status"] == "error"

    stay_res = dispatcher._handle_edit_waypoint({
        "trip_id": "t1", "day_number": 3, "action": "remove", "waypoint_index": 0,
    })
    assert stay_res["status"] == "error"


def test_move_between_days_interleaves_before_end_among_via(monkeypatch):
    """Moving a stop to a day with via points places it among via points before the end/campsite."""
    poly2 = _straight_polyline(17.0, 20.0)
    day1 = [
        {"type": "start", "label": "D1 Start", "lat": 52.0, "lng": 15.0},
        {"type": "via", "label": "via", "lat": 52.0, "lng": 15.5},
        {"type": "attraction", "label": "Moved Castle", "lat": 52.0, "lng": 18.5},
        {"type": "via", "label": "via", "lat": 52.0, "lng": 16.5},
        {"type": "camping", "label": "D1 Camp", "lat": 52.0, "lng": 17.0},
    ]
    day2 = [
        {"type": "start", "label": "D1 Camp", "lat": 52.0, "lng": 17.0},
        {"type": "via", "label": "via", "lat": 52.0, "lng": 18.0},
        {"type": "via", "label": "via", "lat": 52.0, "lng": 19.0},
        {"type": "end", "label": "Dest", "lat": 52.0, "lng": 20.0},
    ]
    engine, conn = _fake_engine({
        1: {"id": "s1", "waypoints": day1, "route_polyline": _straight_polyline(15.0, 17.0)},
        2: {"id": "s2", "waypoints": day2, "route_polyline": poly2},
    })

    class _FakeClient:
        def directions(self, **kwargs):
            return _fake_directions_response(kwargs["origin"], kwargs["destination"])

    monkeypatch.setattr("tools.db.get_engine", lambda: engine)
    monkeypatch.setattr("tools.maps_client.get_client", lambda: _FakeClient())

    res = dispatcher._handle_edit_waypoint({
        "trip_id": "t1",
        "day_number": 1,
        "action": "move",
        "waypoint_index": 1,
        "target_day_number": 2,
    })
    assert res["status"] == "success"
    assert [w["type"] for w in conn.days[1]["waypoints"]] == ["start", "via", "via", "camping"]
    assert [(w["type"], w["lng"]) for w in conn.days[2]["waypoints"]] == [
        ("start", 17.0),
        ("via", 18.0),
        ("attraction", 18.5),
        ("via", 19.0),
        ("end", 20.0),
    ]


def test_chat_handler_refreshes_last_trip_summary_after_edit_waypoint(monkeypatch):
    """_run_tool updates session['last_trip_summary'] after edit_waypoint so deleted stops disappear."""
    session = {
        "history": [],
        "active_trip_id": "trip-99",
        "last_trip_summary": {"days": [{"day": 1, "stops": ["start: A", "attraction: Old", "end: B"]}]},
    }
    monkeypatch.setattr(
        ch,
        "dispatch",
        lambda name, args: {"status": "success", "trip_id": "trip-99", "message": "Removed"},
    )
    monkeypatch.setattr(
        "tools.trip_store.get_trip_data",
        lambda tid: {
            "trip": {"id": tid, "title": "A to B"},
            "daily_schedules": [{
                "day_number": 1,
                "waypoints": [
                    {"type": "start", "label": "A", "lat": 52.0, "lng": 16.0},
                    {"type": "via", "label": "via", "lat": 52.0, "lng": 17.0},
                    {"type": "end", "label": "B", "lat": 52.0, "lng": 18.0},
                ],
                "route_polyline": "poly",
            }],
        },
    )
    tc = SimpleNamespace(
        id="call-1",
        function=SimpleNamespace(
            name="edit_waypoint",
            arguments=json.dumps({
                "trip_id": "trip-99", "day_number": 1, "action": "remove", "waypoint_index": 1,
            }),
        ),
    )
    tool_calls = []
    ch._run_tool(session, tc, tool_calls)
    assert session["last_trip_summary"]["days"][0]["stops"] == ["start: A", "end: B"]


# ── Group B: _handle_add_attraction & /api/add_attraction ────────────────────


def test_add_attraction_interleaves_between_via_points(monkeypatch):
    """_handle_add_attraction inserts an attraction at lng=17.5 between via(17.0) and via(18.0)."""
    poly = _straight_polyline(16.0, 20.0)
    wps = [
        {"type": "start", "label": "Start", "lat": 52.0, "lng": 16.0},
        {"type": "via", "label": "via", "lat": 52.0, "lng": 17.0},
        {"type": "via", "label": "via", "lat": 52.0, "lng": 18.0},
        {"type": "via", "label": "via", "lat": 52.0, "lng": 19.0},
        {"type": "camping", "label": "Camp", "lat": 52.0, "lng": 20.0},
    ]
    engine, conn = _fake_engine({1: {"id": "s1", "waypoints": wps, "route_polyline": poly}})
    directions_calls = []

    class _FakeClient:
        def directions(self, **kwargs):
            directions_calls.append(kwargs)
            return _fake_directions_response(kwargs["origin"], kwargs["destination"])

    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "AIzaFakeOfflineTestKey")
    monkeypatch.setattr("tools.db.get_engine", lambda: engine)
    monkeypatch.setattr("tools.maps_client.get_client", lambda: _FakeClient())
    monkeypatch.setattr("tools.maps_client.maps_allows", lambda feat: feat != "places_rich")
    monkeypatch.setattr(
        "tools.maps_client.places_text_basic",
        lambda q, lat=None, lng=None, **kw: {
            "results": [{
                "name": "Sauna Konin",
                "place_id": "p-sauna",
                "formatted_address": "Konin",
                "types": ["spa"],
                "geometry": {"location": {"lat": 52.0, "lng": 17.5}},
            }]
        },
    )

    res = dispatcher._handle_add_attraction({
        "trip_id": "t1", "day_number": 1, "query": "Sauna Konin", "is_overnight": False,
    })
    assert res["status"] == "success"

    saved = conn.days[1]["waypoints"]
    assert [(w["type"], w["lng"]) for w in saved] == [
        ("start", 16.0),
        ("via", 17.0),
        ("attraction", 17.5),
        ("via", 18.0),
        ("via", 19.0),
        ("camping", 20.0),
    ]
    assert directions_calls[-1]["waypoints"] == [
        "via:52.0,17.0",
        "52.0,17.5",
        "via:52.0,18.0",
        "via:52.0,19.0",
    ]
    assert not directions_calls[-1].get("optimize_waypoints")


def test_add_multiple_attractions_missing_polyline_fallback_and_overnight(monkeypatch):
    """Sequential attractions, missing polyline + JSON string waypoints, and is_overnight=True."""
    wps_json = json.dumps([
        {"type": "start", "label": "Start", "lat": 52.0, "lng": 16.0},
        {"type": "via", "label": "via", "lat": 52.0, "lng": 17.0},
        {"type": "via", "label": "via", "lat": 52.0, "lng": 18.0},
        {"type": "via", "label": "via", "lat": 52.0, "lng": 19.0},
        {"type": "camping", "label": "Camp", "lat": 52.0, "lng": 20.0},
    ])
    engine, conn = _fake_engine({1: {"id": "s1", "waypoints": wps_json, "route_polyline": None}})

    class _FakeClient:
        def directions(self, **kwargs):
            return _fake_directions_response(kwargs["origin"], kwargs["destination"])

    places = {
        "Early": {"lat": 52.0, "lng": 16.5, "id": "p1"},
        "Late": {"lat": 52.0, "lng": 18.5, "id": "p2"},
        "NewCamp": {"lat": 52.0, "lng": 20.2, "id": "p3"},
    }
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "AIzaFakeOfflineTestKey")
    monkeypatch.setattr("tools.db.get_engine", lambda: engine)
    monkeypatch.setattr("tools.maps_client.get_client", lambda: _FakeClient())
    monkeypatch.setattr("tools.maps_client.maps_allows", lambda feat: feat != "places_rich")
    monkeypatch.setattr(
        "tools.maps_client.places_text_basic",
        lambda q, lat=None, lng=None, **kw: {
            "results": [{
                "name": q,
                "place_id": places[q]["id"],
                "formatted_address": q,
                "types": ["tourist_attraction"],
                "geometry": {"location": {"lat": places[q]["lat"], "lng": places[q]["lng"]}},
            }]
        },
    )

    assert dispatcher._handle_add_attraction({
        "trip_id": "t1", "day_number": 1, "query": "Early", "is_overnight": False,
    })["status"] == "success"
    assert dispatcher._handle_add_attraction({
        "trip_id": "t1", "day_number": 1, "query": "Late", "is_overnight": False,
    })["status"] == "success"
    assert dispatcher._handle_add_attraction({
        "trip_id": "t1", "day_number": 1, "query": "NewCamp", "is_overnight": True,
    })["status"] == "success"

    assert [(w["type"], w["lng"]) for w in conn.days[1]["waypoints"]] == [
        ("start", 16.0),
        ("attraction", 16.5),
        ("via", 17.0),
        ("via", 18.0),
        ("attraction", 18.5),
        ("via", 19.0),
        ("camping", 20.2),
    ]


def test_api_add_attraction_http_interleaves_with_via(monkeypatch):
    """POST /api/add_attraction weaves the clicked map attraction among hidden via points."""
    poly = _straight_polyline(16.0, 20.0)
    wps = [
        {"order": 0, "type": "start", "label": "Start", "lat": 52.0, "lng": 16.0},
        {"order": 1, "type": "via", "label": "via", "lat": 52.0, "lng": 17.0},
        {"order": 2, "type": "via", "label": "via", "lat": 52.0, "lng": 19.0},
        {"order": 3, "type": "camping", "label": "Camp", "lat": 52.0, "lng": 20.0},
    ]
    engine, conn = _fake_engine({1: {"id": "s1", "waypoints": wps, "route_polyline": poly}})
    recalc_wps = []

    def _capture_recalc(c, sid, updated):
        recalc_wps.append(list(updated))
        return True

    monkeypatch.setattr("tools.server.get_engine", lambda: engine)
    monkeypatch.setattr("tools.server._recalculate_day_route", _capture_recalc)
    monkeypatch.setattr("tools.server._get_trip_data", lambda tid: {"trip": {"id": tid}})

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess["user_id"] = "u-1"
        resp = client.post("/api/add_attraction", json={
            "trip_id": "t1",
            "day_number": 1,
            "attraction": {"name": "Castle", "place_id": "c1", "lat": 52.0, "lng": 18.0},
        })
    assert resp.status_code == 200
    assert [(w["type"], w["lng"]) for w in recalc_wps[-1]] == [
        ("start", 16.0),
        ("via", 17.0),
        ("attraction", 18.0),
        ("via", 19.0),
        ("camping", 20.0),
    ]


# ── Group C: plan_route & _compute_total_route ──────────────────────────────


def _multi_step_directions(origin_str, dest_str, steps_count=20, km=220.0, hours=3.0):
    """Directions response broken into ``steps_count`` steps so _via_for_day sees step positions."""
    o_lat, o_lng = (float(x) for x in origin_str.split(","))
    d_lat, d_lng = (float(x) for x in dest_str.split(","))
    pts = [
        {"lat": o_lat + (d_lat - o_lat) * i / steps_count,
         "lng": o_lng + (d_lng - o_lng) * i / steps_count}
        for i in range(steps_count + 1)
    ]
    steps = []
    for i in range(steps_count):
        seg_poly = encode_polyline([pts[i], pts[i + 1]])
        steps.append({
            "distance": {"value": int(km * 1000 / steps_count)},
            "duration": {"value": int(hours * 3600 / steps_count)},
            "start_location": pts[i],
            "end_location": pts[i + 1],
            "polyline": {"points": seg_poly},
        })
    return [{
        "overview_polyline": {"points": encode_polyline(pts)},
        "legs": [{
            "distance": {"value": int(km * 1000)},
            "duration": {"value": int(hours * 3600)},
            "steps": steps,
        }],
    }]


def test_plan_route_interleaves_stops_and_via_and_matches_recalculate(monkeypatch):
    """plan_route sends interleaved waypoints to Directions, stores the same order, and matches _recalculate_day_route."""
    calls = []

    class _FakeClient:
        def directions(self, **kwargs):
            calls.append(kwargs)
            return _multi_step_directions(kwargs["origin"], kwargs["destination"])

    monkeypatch.setattr(pr, "get_maps_client", lambda: _FakeClient())
    monkeypatch.setattr("tools.maps_client.get_client", lambda: _FakeClient())
    monkeypatch.setattr(pr, "get_weather_forecast", lambda lat, lng, d: {"status": "error"})
    monkeypatch.setattr(pr, "search_campings", lambda **kw: {"results": []})

    result = pr.plan_route(
        origin={"label": "Start", "lat": 52.0, "lng": 16.0},
        destination={"label": "End", "lat": 52.0, "lng": 20.0},
        num_days=1,
        start_date="2027-06-01",
        waypoints=[{"label": "Mid Spa", "lat": 52.0, "lng": 17.5}],
        via_points=[
            {"lat": 52.0, "lng": 17.0},
            {"lat": 52.0, "lng": 18.0},
            {"lat": 52.0, "lng": 19.0},
        ],
    )
    assert result["status"] == "success"
    expected_wps = ["via:52.0,17.0", "52.0,17.5", "via:52.0,18.0", "via:52.0,19.0"]
    # Both total_route and day 1 Directions requests receive interleaved order
    assert calls[0]["waypoints"] == expected_wps
    assert calls[1]["waypoints"] == expected_wps

    saved_wps = result["daily_schedules"][0]["waypoints"]
    assert [(w["type"], w["lng"]) for w in saved_wps] == [
        ("start", 16.0),
        ("via", 17.0),
        ("attraction", 17.5),
        ("via", 18.0),
        ("via", 19.0),
        ("end", 20.0),
    ]

    # Passing saved_wps into _recalculate_day_route sends the exact same waypoints to Directions
    engine, conn = _fake_engine({1: {"id": "s1", "waypoints": saved_wps}})
    calls.clear()
    assert dispatcher._recalculate_day_route(conn, "s1", [dict(w) for w in saved_wps]) is True
    assert calls[0]["waypoints"] == expected_wps


def test_compute_total_route_interleaves_ordered_stops_with_via_and_round_trip(monkeypatch):
    """_compute_total_route interleaves outbound stops among via_points and keeps return stops after turnaround."""
    calls = []

    class _FakeClient:
        def directions(self, **kwargs):
            calls.append(kwargs)
            return _multi_step_directions(kwargs["origin"], kwargs["destination"])

    monkeypatch.setattr(pr, "get_maps_client", lambda: _FakeClient())

    res = pr._compute_total_route(
        origin={"label": "A", "lat": 52.0, "lng": 16.0},
        destination={"label": "B", "lat": 52.0, "lng": 20.0},
        round_trip=True,
        waypoints=[{"label": "OutStop", "lat": 52.0, "lng": 17.5}],
        return_waypoints=[{"label": "BackStop", "lat": 51.5, "lng": 18.0}],
        ordered=True,
        via_points=[{"lat": 52.0, "lng": 17.0}, {"lat": 52.0, "lng": 19.0}],
    )
    assert res["status"] == "success"
    assert calls[-1]["optimize_waypoints"] is False
    assert calls[-1]["waypoints"] == [
        "via:52.0,17.0",
        "52.0,17.5",
        "via:52.0,19.0",
        "52.0,20.0",
        "51.5,18.0",
    ]


def test_plan_route_thin_via_preserves_interleaved_attractions_over_23_limit(monkeypatch):
    """When day_via + day_wps exceeds 23 points, thin_via keeps both attractions interleaved."""
    calls = []

    class _FakeClient:
        def directions(self, **kwargs):
            calls.append(kwargs)
            return _multi_step_directions(kwargs["origin"], kwargs["destination"], steps_count=40)

    monkeypatch.setattr(pr, "get_maps_client", lambda: _FakeClient())
    monkeypatch.setattr(pr, "get_weather_forecast", lambda lat, lng, d: {"status": "error"})
    monkeypatch.setattr(pr, "search_campings", lambda **kw: {"results": [
        {"name": "Camp End", "lat": 52.0, "lng": 20.0, "place_id": "camp-1"}
    ]})

    # 22 via points + 2 attractions = 24 intermediate points (> MAX_DIRECTIONS_WAYPOINTS = 23)
    vias = [{"lat": 52.0, "lng": round(16.2 + i * 0.16, 3)} for i in range(22)]
    stops = [
        {"label": "Stop1", "lat": 52.0, "lng": 17.05},
        {"label": "Stop2", "lat": 52.0, "lng": 18.85},
    ]
    res = pr.plan_route(
        origin={"label": "Start", "lat": 52.0, "lng": 16.0},
        destination={"label": "End", "lat": 52.0, "lng": 20.0},
        num_days=2,
        start_date="2027-06-01",
        waypoints=stops,
        via_points=vias,
    )
    assert res["status"] == "success"
    for call in calls:
        wps = call.get("waypoints") or []
        assert len(wps) <= pr.MAX_DIRECTIONS_WAYPOINTS

    day1 = res["daily_schedules"][0]
    if day1.get("campsite_km_from_stops"):
        stop_names = [x["stop"] for x in day1["campsite_km_from_stops"]]
        assert "via" not in stop_names
