"""
Start form: Direct / Point-to-point / Turnaround (Nov 2026 tests).

Free text wasn't reliably understood for a first route, so the first plan comes from a
form. Google Maps, campsites, weather and the model are mocked.
"""

import json
import math
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import tools.plan_route as pr
import navigation.chat_handler as ch
from navigation.plan_form import form_to_plan_args, estimate_days, FormError

POZNAN = {"label": "Poznań", "lat": 52.4084, "lng": 16.9342}
PRAGUE = {"label": "Prague", "lat": 50.0755, "lng": 14.4378}
SALZBURG = {"label": "Salzburg", "lat": 47.8095, "lng": 13.0550}
DRESDEN = {"label": "Dresden", "lat": 51.0504, "lng": 13.7373}
TODAY = date(2026, 11, 24)


# ── form -> plan_route arguments ─────────────────────────────

def test_direct_ignores_stops_and_defaults_to_tomorrow():
    args, summary = form_to_plan_args(
        {"mode": "direct", "origin": POZNAN, "destination": SALZBURG, "num_days": 3,
         "stops": [PRAGUE]}, today=TODAY)
    assert args["start_date"] == "2026-11-25"
    assert args["round_trip"] is False and "route_stops" not in args
    assert summary == "Plan a trip: Poznań → Salzburg (direct), starting 2026-11-25, 3 days."


def test_point_to_point_keeps_order_and_nights():
    args, summary = form_to_plan_args(
        {"mode": "p2p", "origin": POZNAN, "destination": SALZBURG, "start_date": "2027-05-10",
         "stops": [{**PRAGUE, "nights": 2}, {"label": "Linz", "nights": 0}, {"label": ""}]},
        today=TODAY)
    assert [s["label"] for s in args["route_stops"]] == ["Prague", "Linz"]
    assert [s["nights"] for s in args["route_stops"]] == [2, 0]
    assert {s["leg"] for s in args["route_stops"]} == {"out"}
    assert "Poznań → Prague (2 nights) → Linz → Salzburg (point-to-point)" in summary


def test_turnaround_puts_back_stops_after_the_destination():
    args, summary = form_to_plan_args(
        {"mode": "turnaround", "origin": POZNAN, "destination": SALZBURG, "num_days": 7,
         "stops": [{**PRAGUE, "nights": 1}], "back_stops": [{**DRESDEN, "nights": 0}],
         "dest_days": 2}, today=TODAY)
    assert args["round_trip"] is True
    assert [(s["label"], s["leg"]) for s in args["route_stops"]] == [("Prague", "out"), ("Dresden", "back")]
    assert args["stays"] == [{"label": None, "days": 2}]
    assert "Prague (1 night) → Salzburg (2 days there) → Dresden → Poznań (turnaround)" in summary


def test_older_clients_nights_at_the_turnaround_still_work():
    args, _ = form_to_plan_args(
        {"mode": "turnaround", "origin": POZNAN, "destination": SALZBURG, "num_days": 7,
         "dest_nights": 3}, today=TODAY)
    assert args["stays"] == [{"label": None, "days": 2}]     # 3 nights = 2 full days


def test_one_night_at_the_turnaround_is_an_overnight_there():
    args, _ = form_to_plan_args(
        {"mode": "turnaround", "origin": POZNAN, "destination": SALZBURG, "num_days": 4,
         "dest_overnight": True}, today=TODAY)
    assert args["route_stops"] == [{**SALZBURG, "nights": 1, "leg": "turn"}]
    assert "stays" not in args


def test_days_at_destination_in_every_mode():
    args, summary = form_to_plan_args(
        {"mode": "direct", "origin": POZNAN, "destination": PRAGUE, "num_days": 6, "dest_days": 3},
        today=TODAY)
    assert args["stays"] == [{"label": None, "days": 3}] and args["round_trip"] is False
    assert "Poznań → Prague (3 days there) (direct)" in summary

    args, summary = form_to_plan_args(
        {"mode": "p2p", "origin": POZNAN, "destination": SALZBURG, "num_days": 6,
         "stops": [{**PRAGUE, "nights": 1}], "dest_days": 2}, today=TODAY)
    assert args["stays"] == [{"label": None, "days": 2}]
    assert summary.startswith("Plan a trip: Poznań → Prague (1 night) → Salzburg (2 days there)")

    args, summary = form_to_plan_args(
        {"mode": "turnaround", "origin": POZNAN, "destination": SALZBURG, "num_days": 5,
         "dest_overnight": True}, today=TODAY)
    assert args["route_stops"] == [{**SALZBURG, "nights": 1, "leg": "turn"}] and "stays" not in args
    assert "Salzburg (1 night)" in summary


def test_estimate_counts_days_at_destination():
    args, _ = form_to_plan_args(
        {"mode": "direct", "origin": POZNAN, "destination": PRAGUE, "dest_days": 3}, today=TODAY)
    assert args["num_days"] == 1 + 3      # ~330 km of driving + 3 days in Prague


def test_one_way_stay_at_destination_is_planned(maps):
    args, _ = form_to_plan_args(
        {"mode": "direct", "origin": POZNAN, "destination": PRAGUE, "num_days": 4, "dest_days": 2},
        today=TODAY)
    result = pr.plan_route(**args)
    assert result["status"] == "success", result
    days = result["daily_schedules"]
    assert len(days) == 4
    assert [all(w["type"] == "stay" for w in d["waypoints"]) for d in days][-2:] == [True, True]


@pytest.mark.parametrize("form, message", [
    ({"mode": "direct", "origin": POZNAN}, "destination"),
    ({"mode": "direct", "destination": SALZBURG}, "starting point"),
    ({"mode": "loop", "origin": POZNAN, "destination": SALZBURG}, "Choose"),
    ({"mode": "direct", "origin": POZNAN, "destination": SALZBURG, "start_date": "2020-01-01"}, "past"),
    ({"mode": "direct", "origin": POZNAN, "destination": SALZBURG, "num_days": 99}, "1 to 60"),
])
def test_bad_forms_say_what_is_missing(form, message):
    with pytest.raises(FormError, match=message):
        form_to_plan_args(form, today=TODAY)


def test_days_are_estimated_when_left_empty():
    args, summary = form_to_plan_args(
        {"mode": "turnaround", "origin": POZNAN, "destination": SALZBURG,
         "stops": [{**PRAGUE, "nights": 1}], "back_stops": [DRESDEN], "dest_days": 2}, today=TODAY)
    assert args["num_days"] == 6          # 4 driving days (~1390 km) + 2 days in Salzburg
    assert "(estimated)" in summary
    assert estimate_days(POZNAN, SALZBURG, [], False) == 2   # ~670 km one way


# ── planner keeps the user's order ───────────────────────────

def _path_directions(*args, **kwargs):
    """Steps along origin -> waypoints -> destination (straight lines), 1 h per 100 km."""
    def pt(v):
        if isinstance(v, str):
            lat, lng = v.split(",")
            return float(lat), float(lng)
        return v["lat"], v["lng"]
    pts = [pt(kwargs["origin"]), *[pt(w) for w in kwargs.get("waypoints") or []],
           pt(kwargs["destination"])]
    steps, total = [], 0
    for (a_lat, a_lng), (b_lat, b_lng) in zip(pts, pts[1:]):
        d = pr._haversine_distance(a_lat, a_lng, b_lat, b_lng)
        n = max(1, int(d // 25))
        for i in range(1, n + 1):
            f = i / n
            steps.append({"duration": {"value": int(d / n * 36)}, "distance": {"value": int(d / n * 1000)},
                          "end_location": {"lat": a_lat + (b_lat - a_lat) * f, "lng": a_lng + (b_lng - a_lng) * f}})
        total += d
    return [{"legs": [{"distance": {"value": int(total * 1000)}, "duration": {"value": int(total * 36)},
                       "steps": steps}],
             "overview_polyline": {"points": "abc"},
             "waypoint_order": list(range(len(kwargs.get("waypoints") or [])))}]


@pytest.fixture
def maps(monkeypatch):
    client = MagicMock()
    client.directions.side_effect = _path_directions
    client.geocode.return_value = []
    monkeypatch.setattr(pr, "get_maps_client", lambda: client)
    monkeypatch.setattr(pr, "get_weather_forecast", lambda *a, **k: {"status": "error"})
    monkeypatch.setattr(pr, "search_campings", lambda lat, lng, **k: {"status": "success", "results": [
        {"name": f"Camp {lat:.2f},{lng:.2f}", "lat": lat, "lng": lng, "place_id": "c"}]})
    return client


def _day_ends(result):
    return [(d["waypoints"][-1]["lat"], d["waypoints"][-1]["lng"]) for d in result["daily_schedules"]]


def _near(p, place, km=15):
    return pr._haversine_distance(p[0], p[1], place["lat"], place["lng"]) < km


def test_turnaround_route_goes_there_and_back_in_the_given_order(maps):
    args, _ = form_to_plan_args(
        {"mode": "turnaround", "origin": POZNAN, "destination": SALZBURG, "num_days": 6,
         "stops": [{**PRAGUE, "nights": 1}], "back_stops": [{**DRESDEN, "nights": 1}],
         "dest_days": 1}, today=TODAY)
    result = pr.plan_route(**args)
    assert result["status"] == "success", result
    total_call = maps.directions.call_args_list[0].kwargs
    assert total_call["optimize_waypoints"] is False
    assert total_call["waypoints"] == [
        f"{PRAGUE['lat']},{PRAGUE['lng']}", f"{SALZBURG['lat']},{SALZBURG['lng']}",
        f"{DRESDEN['lat']},{DRESDEN['lng']}"]
    ends = _day_ends(result)
    order = [e for e, d in zip(ends, result["daily_schedules"])
             if d["waypoints"][-1]["type"] in ("camping", "stay")]
    i_prague = next(i for i, e in enumerate(order) if _near(e, PRAGUE))
    i_salz = next(i for i, e in enumerate(order) if _near(e, SALZBURG))
    i_dresden = next(i for i, e in enumerate(order) if _near(e, DRESDEN))
    assert i_prague < i_salz < i_dresden
    assert _near(ends[-1], POZNAN)


def test_point_to_point_is_not_reordered(maps):
    # Dresden is listed after Prague although it is closer to Poznań: the user's order wins.
    args, _ = form_to_plan_args(
        {"mode": "p2p", "origin": POZNAN, "destination": SALZBURG, "num_days": 4,
         "stops": [{**PRAGUE, "nights": 1}, {**DRESDEN, "nights": 1}]}, today=TODAY)
    result = pr.plan_route(**args)
    assert result["status"] == "success", result
    ends = _day_ends(result)
    i_prague = next(i for i, e in enumerate(ends) if _near(e, PRAGUE))
    i_dresden = next(i for i, e in enumerate(ends) if _near(e, DRESDEN))
    assert i_prague < i_dresden and _near(ends[-1], SALZBURG)
    total_call = maps.directions.call_args_list[0].kwargs
    assert total_call["optimize_waypoints"] is False
    assert total_call["waypoints"][0].startswith(str(PRAGUE["lat"]))


# ── send_form: tool call without the model, then the model describes it ──

def test_send_form_plans_without_asking_the_model_first(monkeypatch):
    dispatched = []

    def fake_dispatch(name, args):
        dispatched.append((name, args))
        return {"status": "success", "trip": {"id": "trip-9", "origin": POZNAN, "destination": SALZBURG},
                "daily_schedules": [{"day_number": 1, "waypoints": []}], "num_days": 3}

    monkeypatch.setattr(ch, "dispatch", fake_dispatch)
    monkeypatch.setattr(ch, "_store_message", lambda *a, **k: None)
    monkeypatch.setattr(ch, "_stored_trip", lambda *a, **k: False)
    monkeypatch.setattr(ch, "log_chat_turn", lambda *a, **k: None)
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content="Three days to Salzburg, nights in Prague and Linz.", tool_calls=None))])

    session = {"client": SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))),
               "tools": [], "history": [{"role": "system", "content": "P"}], "lang": "en",
               "user_id": "anon", "active_trip_id": "old-trip"}
    result = ch.send_form(session, {"mode": "direct", "origin": POZNAN, "destination": SALZBURG,
                                    "num_days": 3})
    assert [d[0] for d in dispatched] == ["plan_route"]
    assert len(calls) == 1                                   # only the description
    roles = [m["role"] for m in calls[0]["messages"]]
    assert roles[-4:] == ["user", "assistant", "tool", "system"]   # + "describe the route" note
    assert session["active_trip_id"] == "trip-9"
    assert result["text"].startswith("Three days") and result["summary"].startswith("Plan a trip")


def test_send_form_reports_a_bad_form():
    result = ch.send_form({"history": [], "lang": "en"}, {"mode": "direct", "origin": POZNAN})
    assert result["status"] == "error" and "destination" in result["text"]


# ── /api/plan_form ───────────────────────────────────────────

def test_endpoint_uses_the_page_conversation(monkeypatch):
    import tools.server as server
    seen = []

    def fake_send_form(chat, form, user_location=None):
        seen.append((chat.get("conversation_id"), form))
        chat["active_trip_id"] = "trip-form"
        return {"status": "success", "text": "Planned.", "tool_calls": [], "summary": "Plan a trip: A → B"}

    monkeypatch.setattr(server, "send_form", fake_send_form)
    monkeypatch.setattr(server, "make_sniffer_line", lambda *a, **k: {"spoken": "Planned."})
    monkeypatch.setattr(server, "create_chat_session", lambda **k: {"history": [], "lang": "en"})
    server._CHAT_SESSIONS.clear()
    server.app.config["TESTING"] = True
    with server.app.test_client() as c:
        r = c.post("/api/plan_form", json={"form": {"mode": "direct"}, "conversation_id": "page-7"})
        assert r.status_code == 200 and r.get_json()["sniffer"] == {"spoken": "Planned."}
        assert seen[0][0] == "page-7"
        # the chat on the same page continues with this trip
        assert server._CHAT_SESSIONS["anon:page-7"]["active_trip_id"] == "trip-form"

        monkeypatch.setattr(server, "send_form", lambda *a, **k: {
            "status": "error", "text": "Please enter the destination.", "tool_calls": []})
        r = c.post("/api/plan_form", json={"form": {}, "conversation_id": "page-7"})
        assert r.status_code == 400 and "destination" in r.get_json()["text"]
    server._CHAT_SESSIONS.clear()


# ── Driving per day (Dec 2026) ───────────────────────────────

BARCELONA = {"label": "Barcelona", "lat": 41.3874, "lng": 2.1686}
BRNO = {"label": "Brno", "lat": 49.1951, "lng": 16.6068}


def _form(**kw):
    return {"mode": "direct", "origin": POZNAN, "destination": SALZBURG, "num_days": 4, **kw}


@pytest.mark.parametrize("value,unit,hours,km", [
    ("4", "h", 4.0, None), (4, None, 4.0, None), ("4,5", "h", 4.5, None), ("3.3", "h", 3.5, None),
    ("300", "km", None, 300), (" 250 ", "KM", None, 250)])
def test_drive_limit_is_parsed(value, unit, hours, km):
    args, _ = form_to_plan_args(_form(drive_limit=value, drive_unit=unit), today=TODAY)
    assert args.get("max_daily_drive_hours") == hours and args.get("max_daily_km") == km


@pytest.mark.parametrize("value", [None, "", "   "])
def test_empty_drive_limit_is_todays_behaviour(value):
    args, summary = form_to_plan_args(_form(drive_limit=value, drive_unit="h"), today=TODAY)
    assert "max_daily_drive_hours" not in args and "max_daily_km" not in args
    assert summary == "Plan a trip: Poznań → Salzburg (direct), starting 2026-11-25, 4 days."


@pytest.mark.parametrize("value,unit,message", [
    ("0.5", "h", "1 to 12 hours"), ("13", "h", "1 to 12 hours"), ("abc", "h", "1 to 12 hours"),
    ("40", "km", "50 to 1000 km"), ("1200", "km", "50 to 1000 km"), ("4", "mi", "hours (h) or kilometres")])
def test_drive_limit_out_of_range_says_so(value, unit, message):
    with pytest.raises(FormError, match=message.replace("(", r"\(").replace(")", r"\)")):
        form_to_plan_args(_form(drive_limit=value, drive_unit=unit), today=TODAY)


def test_drive_limit_in_the_summary():
    _, summary = form_to_plan_args(_form(drive_limit="4", drive_unit="h"), today=TODAY)
    assert summary.endswith("4 days, max 4 h driving a day.")
    _, summary = form_to_plan_args(_form(drive_limit="4.5", drive_unit="h", num_days=None), today=TODAY)
    assert "(estimated), max 4.5 h driving a day." in summary
    _, summary = form_to_plan_args(_form(drive_limit="300", drive_unit="km"), today=TODAY)
    assert summary.endswith("max 300 km driving a day.")


def test_long_km_days_also_lift_the_hours():
    """900 km a day would fail the planner's 6 h a day: the hours follow the km."""
    args, _ = form_to_plan_args(_form(drive_limit="900", drive_unit="km"), today=TODAY)
    assert args["max_daily_km"] == 900 and args["max_daily_drive_hours"] == 12.0
    args, _ = form_to_plan_args(_form(drive_limit="400", drive_unit="km"), today=TODAY)
    assert "max_daily_drive_hours" not in args


def test_estimated_days_follow_the_limit():
    # Poznań - Barcelona: ~1520 km straight, ~1900 km by road
    at4 = estimate_days(POZNAN, BARCELONA, [], False, max_hours=4)
    at8 = estimate_days(POZNAN, BARCELONA, [], False, max_hours=8)
    assert at4 > estimate_days(POZNAN, BARCELONA, [], False) > at8
    assert estimate_days(POZNAN, BARCELONA, [], False, max_hours=6) == estimate_days(POZNAN, BARCELONA, [], False)
    assert (at4, at8) == (7, 4)
    assert estimate_days(POZNAN, BARCELONA, [], False, max_km=300) == 7
    args, _ = form_to_plan_args({"mode": "direct", "origin": POZNAN, "destination": BARCELONA,
                                 "drive_limit": "4", "drive_unit": "h"}, today=TODAY)
    assert args["num_days"] == at4


def _max_driving(result):
    return max(d["driving_hours"] for d in result["daily_schedules"] if d["driving_km"])


def test_form_limit_holds_in_the_plan_and_is_kept_with_the_trip(maps):
    args, _ = form_to_plan_args(_form(num_days=None, drive_limit="3", drive_unit="h"), today=TODAY)
    result = pr.plan_route(**args)
    assert result["status"] == "success", result
    assert _max_driving(result) <= 3.05
    assert result["trip"]["plan_params"]["max_daily_drive_hours"] == 3.0


def test_default_limit_is_not_stored(maps):
    args, _ = form_to_plan_args(_form(), today=TODAY)
    assert "plan_params" not in pr.plan_route(**args)["trip"]


def test_saved_trip_keeps_the_limit_after_modify_route(maps, monkeypatch):
    """Plan from the form with 4 h, then add a town in the chat: days stay at most 4 h."""
    from navigation import dispatcher as dp
    import tools.db
    args, _ = form_to_plan_args(_form(num_days=None, drive_limit="4", drive_unit="h"), today=TODAY)
    first = pr.plan_route(**args)
    assert _max_driving(first) <= 4.05
    saved = first["trip"]["plan_params"]
    monkeypatch.setattr(pr, "load_plan_params", lambda tid: saved)
    monkeypatch.setattr(tools.db, "get_engine", lambda: (_ for _ in ()).throw(RuntimeError("no db")))
    res = dp._handle_modify_route({"trip_id": "t1", "origin": POZNAN, "destination": SALZBURG,
                                   "num_days": first["num_days"], "start_date": "2099-05-10",
                                   "waypoints": [BRNO]})
    assert res["status"] == "success", res
    assert _max_driving(res) <= 4.05
    assert res["trip"]["plan_params"]["max_daily_drive_hours"] == 4.0


def test_a_new_limit_in_the_chat_wins(maps, monkeypatch):
    from navigation import dispatcher as dp
    seen = {}
    monkeypatch.setattr(pr, "load_plan_params", lambda tid: {"max_daily_drive_hours": 4.0})
    monkeypatch.setattr(dp, "plan_route", lambda **kw: seen.update(kw) or {"status": "error", "message": "x"})
    dp._handle_modify_route({"trip_id": "t1", "origin": POZNAN, "destination": SALZBURG, "num_days": 5,
                             "start_date": "2099-05-10", "max_daily_drive_hours": 7})
    assert seen["max_daily_drive_hours"] == 7
    seen.clear()
    dp._handle_modify_route({"trip_id": "t1", "origin": POZNAN, "destination": SALZBURG, "num_days": 5,
                             "start_date": "2099-05-10", "max_daily_km": 300})
    assert seen["max_daily_km"] == 300 and "max_daily_drive_hours" not in seen   # km now, not the old 4 h


def test_unsaved_trip_keeps_the_limit_through_the_chat(maps, monkeypatch):
    """Anonymous: the chat session (last_plan) carries the form's limit to modify_route."""
    args, _ = form_to_plan_args(_form(num_days=None, drive_limit="4", drive_unit="h"), today=TODAY)
    session = {"history": [], "lang": "en"}
    call = lambda name, a: SimpleNamespace(id="c", function=SimpleNamespace(name=name, arguments=json.dumps(a)))
    out = []
    ch._run_tool(session, call("plan_route", args), out)
    assert out[-1]["result"]["status"] == "success"
    assert session["last_plan"]["max_daily_drive_hours"] == 4.0
    ch._run_tool(session, call("modify_route", {"waypoints": [BRNO]}), out)
    res = out[-1]["result"]
    assert res["status"] == "success", res
    assert _max_driving(res) <= 4.05


def test_auto_days_without_coordinates_get_more_days_not_an_error(maps):
    """Typed names (not picked from the list): the estimate is 1 day; the planner adds days."""
    maps.geocode.side_effect = lambda label, *a, **k: [{
        "geometry": {"location": {"lat": p["lat"], "lng": p["lng"]}}, "place_id": label,
        "formatted_address": label}] if (p := {"Poznań": POZNAN, "Salzburg": SALZBURG}.get(label)) else []
    form = {"mode": "direct", "origin": "Poznań", "destination": "Salzburg",
            "drive_limit": "3", "drive_unit": "h"}
    args, _ = form_to_plan_args(form, today=TODAY)
    assert args["num_days"] == 1 and args["more_days_if_needed"] is True
    result = pr.plan_route(**args)
    assert result["status"] == "success", result
    assert result["num_days"] == 2 and _max_driving(result) <= 3.05     # 5.8 h of driving in the mock
    assert any("raised" in w for w in result.get("warnings") or [])

    fixed, _ = form_to_plan_args({**form, "num_days": 1}, today=TODAY)   # the user's own day count
    assert "more_days_if_needed" not in fixed
    assert pr.plan_route(**fixed)["status"] == "error"
