"""
Changing part of a saved route with a drawn line (Nov 2026 tests).

Only the stretch between the line's ends changes: its days get the drawn points as hidden
"via" waypoints, campsites and other days stay.
"""

import pytest
from googlemaps.convert import encode_polyline

from navigation.route_reshape import plan_reshape, ReshapeError, SNAP_KM

POZNAN = (52.41, 16.93)
NUREMBERG = (49.45, 11.08)
PRAGUE = (50.08, 14.44)


def _line(a, b, n=40):
    return [{"lat": a[0] + (b[0] - a[0]) * i / n, "lng": a[1] + (b[1] - a[1]) * i / n} for i in range(n + 1)]


def _day(a, b, inner=()):
    return {"route_polyline": encode_polyline(_line(a, b)),
            "waypoints": [{"type": "start", "lat": a[0], "lng": a[1]}, *inner,
                          {"type": "camping", "label": "Camp", "lat": b[0], "lng": b[1]}]}


def _trip():
    stay = {"route_polyline": None, "waypoints": [{"type": "stay", "lat": PRAGUE[0], "lng": PRAGUE[1]}]}
    return [_day(POZNAN, NUREMBERG), _day(NUREMBERG, PRAGUE), stay]


# A detour south (via Regensburg-ish) on day 2, from just after Nuremberg to just before Prague.
DETOUR = [{"lat": 49.50, "lng": 11.30}, {"lat": 49.02, "lng": 12.10}, {"lat": 49.20, "lng": 13.40},
          {"lat": 50.02, "lng": 14.25}]


def test_only_the_drawn_stretch_changes():
    plan = plan_reshape(_trip(), DETOUR)
    assert set(plan["days"]) == {1}                        # day 2 only; day 1 and the stay stay
    wps = plan["days"][1]
    assert wps[0]["type"] == "start" and wps[-1]["type"] == "camping"   # campsite kept
    vias = [w for w in wps if w["type"] == "via"]
    assert [(v["lat"], v["lng"]) for v in vias] == [(p["lat"], p["lng"]) for p in DETOUR]


def test_line_drawn_backwards_is_turned_round():
    plan = plan_reshape(_trip(), DETOUR[::-1])
    vias = [w for w in plan["days"][1] if w["type"] == "via"]
    assert vias[0]["lng"] == DETOUR[0]["lng"] and vias[-1]["lng"] == DETOUR[-1]["lng"]


def test_a_stretch_over_a_night_splits_between_the_days():
    # From day 1 (Poznań–Nuremberg, ~3/4 of the way) to day 2; the line passes the night in
    # Nuremberg (~10 km away), so that campsite stays where it is.
    line = [{"lat": 50.2, "lng": 12.56}, {"lat": 49.9, "lng": 11.6}, {"lat": 49.55, "lng": 11.2},
            {"lat": 49.6, "lng": 12.2}, {"lat": 49.8, "lng": 13.4}]
    plan = plan_reshape(_trip(), line)
    assert set(plan["days"]) == {0, 1}
    assert any(w["type"] == "via" for w in plan["days"][0])
    assert any(w["type"] == "via" for w in plan["days"][1])
    assert plan["days"][0][-1]["label"] == "Camp"             # the night in between stays


def test_older_drawing_of_the_stretch_is_replaced_and_stops_are_kept():
    old_via = {"type": "via", "label": "via", "lat": 49.9, "lng": 13.0}
    castle = {"type": "attraction", "label": "Castle", "lat": 49.77, "lng": 12.76}
    trip = _trip()
    trip[1] = _day(NUREMBERG, PRAGUE, inner=[castle, old_via])
    wps = plan_reshape(trip, DETOUR)["days"][1]
    assert old_via not in wps
    assert castle in wps


@pytest.mark.parametrize("line, code", [
    ([{"lat": 45.0, "lng": 5.0}, {"lat": 50.0, "lng": 14.3}], "off_route"),
    ([{"lat": 49.6, "lng": 11.8}, {"lat": 49.61, "lng": 11.81}], "too_short"),
    ([{"lat": 49.6, "lng": 11.8}], "too_short"),
])
def test_lines_that_cannot_change_the_route(line, code):
    with pytest.raises(ReshapeError) as e:
        plan_reshape(_trip(), line)
    assert e.value.code == code


def test_endpoint_tells_the_chat(monkeypatch):
    import navigation.route_reshape as rr
    import tools.server as server
    monkeypatch.setattr(rr, "reshape_route", lambda trip_id, stroke: {
        "status": "success", "message": "The route now follows your line on day 2.",
        "warnings": ["Day 2 is now about 8.4 h of driving."], "days_changed": [2], "trip_data": {}})
    monkeypatch.setattr(server, "create_chat_session", lambda **k: {"history": [], "lang": "en"})
    server._CHAT_SESSIONS.clear()
    server.app.config["TESTING"] = True
    with server.app.test_client() as c:
        r = c.post("/api/reshape_route", json={"trip_id": "t1", "stroke": DETOUR})
        assert r.status_code == 401                              # not logged in
        with c.session_transaction() as s:
            s["user_id"] = "u1"
        r = c.post("/api/reshape_route", json={"trip_id": "t1", "stroke": DETOUR, "conversation_id": "p1"})
        assert r.status_code == 200 and r.get_json()["days_changed"] == [2]
        note = server._CHAT_SESSIONS["u1:p1"]["history"][-1]["content"]
        assert "redrew part of the route" in note and "8.4 h" in note
    server._CHAT_SESSIONS.clear()


# ── Dec 2026: shortcuts over several nights, day boundaries, errors instead of 500 ──

# The 2 Dec 2026 tablet trip (vw-tabletss/Screenshot_20261202_093759 / 093818 / 093834): 7 days
# Wola Batorska → Venice in an arc through Hungary, Czechia, Germany, France and Italy.
ARC = [(50.06, 20.26), (47.86, 19.10), (48.93, 16.49), (49.59, 12.41), (48.41, 7.77),
       (46.13, 5.54), (45.01, 8.64), (45.288, 12.510)]


def _arc_trip():
    days = [_day(a, b) for a, b in zip(ARC, ARC[1:])]
    for i, d in enumerate(days):
        d["day_number"] = i + 1
    return days


def _on(a, b, f):
    return {"lat": a[0] + (b[0] - a[0]) * f, "lng": a[1] + (b[1] - a[1]) * f}


# Drawn on 093818: from day 2 near Budapest straight to Venice via Graz, Ljubljana and Udine.
SHORTCUT = [_on(ARC[1], ARC[2], 0.1), {"lat": 47.07, "lng": 15.44}, {"lat": 46.05, "lng": 14.51},
            {"lat": 46.06, "lng": 13.24}, _on(ARC[6], ARC[7], 0.85)]


def test_reshape_shortcut_across_intermediate_campsites():
    with pytest.raises(ReshapeError) as e:
        plan_reshape(_arc_trip(), SHORTCUT)
    assert e.value.code == "skips_nights"
    assert "days 2–6" in str(e.value) and "New route" in str(e.value)


def test_reshape_projection_does_not_leak_across_day_boundary():
    w, mid, e = (50.0, 10.0), (50.0, 12.0), (50.0, 14.0)
    trip = [_day(w, mid), _day(mid, e)]
    # 11.5 on day 1, 12.2 just after the night, then a loop that makes the line long, then 13.5.
    line = [{"lat": 50.0, "lng": 11.5}, {"lat": 50.0, "lng": 12.2}, {"lat": 50.25, "lng": 12.8},
            {"lat": 50.35, "lng": 12.3}, {"lat": 50.2, "lng": 12.1}, {"lat": 50.0, "lng": 13.5}]
    plan = plan_reshape(trip, line)
    day1 = [w["lng"] for w in plan["days"][0] if w["type"] == "via"]
    day2 = [w["lng"] for w in plan["days"][1] if w["type"] == "via"]
    assert 12.2 not in day1 and 12.2 in day2
    assert day1 == [11.5]                                   # nothing of the loop goes back to day 1
    assert day2 == [12.2, 12.8, 12.3, 12.1, 13.5]           # drawing order kept


def test_line_ends_off_the_road_or_at_the_campsite_are_not_driven_to():
    # Start 8 km beside day 2's road, end 3 km from the Prague campsite: neither becomes a via.
    start = {"lat": 49.50 + 0.072, "lng": 11.30}
    end = {"lat": 50.06, "lng": 14.40}
    middle = [{"lat": 49.02, "lng": 12.10}, {"lat": 49.20, "lng": 13.40}]
    plan = plan_reshape(_trip(), [start, *middle, end])
    vias = [(w["lat"], w["lng"]) for w in plan["days"][1] if w["type"] == "via"]
    assert vias == [(p["lat"], p["lng"]) for p in middle]


# reshape_route with a fake database: what gets saved, what gets rolled back.

class _Conn:
    def __init__(self, db):
        self.db = db

    def execute(self, sql, params=None):
        q = str(sql)
        conn = self

        class R:
            def fetchall(self_inner):
                return [(d["id"], d["day_number"], d["waypoints"], d["route_polyline"])
                        for d in conn.db.days]

            def scalar(self_inner):
                return conn.db.hours.get(params["sid"])
        assert q.startswith("SELECT"), q
        return R()


class _Engine:
    def __init__(self, days, hours=None):
        self.days = [dict(d, id=f"d{i + 1}", day_number=d.get("day_number") or i + 1)
                     for i, d in enumerate(days)]
        self.hours = hours or {}
        self.committed = self.rolled_back = False

    def begin(self):
        engine = self

        class Tx:
            def __enter__(self):
                return _Conn(engine)

            def __exit__(self, exc_type, exc, tb):
                if exc_type:
                    engine.rolled_back = True
                else:
                    engine.committed = True
                return False
        return Tx()


def _fake_db(monkeypatch, days, hours=None, recalc=lambda conn, sid, wps: True, trip_data=None):
    import tools.db
    import tools.trip_store
    import navigation.dispatcher
    engine = _Engine(days, hours)
    calls = []

    import inspect
    takes_report = len(inspect.signature(recalc).parameters) >= 4

    def _recalc(conn, sid, wps, report=None):
        calls.append(sid)
        return recalc(conn, sid, wps, report) if takes_report else recalc(conn, sid, wps)
    monkeypatch.setattr(tools.db, "get_engine", lambda: engine)
    monkeypatch.setattr(tools.trip_store, "get_trip_data", lambda tid: trip_data or {"daily_schedules": []})
    monkeypatch.setattr(navigation.dispatcher, "_recalculate_day_route", _recalc)
    return engine, calls


def test_shortcut_over_nights_saves_nothing(monkeypatch):
    from navigation.route_reshape import reshape_route
    engine, calls = _fake_db(monkeypatch, _arc_trip())
    out = reshape_route("t1", SHORTCUT)
    assert out["status"] == "error" and out["code"] == "skips_nights"
    assert calls == [] and engine.rolled_back and not engine.committed


def test_no_road_along_the_line_is_an_error_not_a_500(monkeypatch):
    from navigation.route_reshape import reshape_route
    engine, calls = _fake_db(monkeypatch, _trip(), recalc=lambda conn, sid, wps: False)  # ZERO_RESULTS
    out = reshape_route("t1", DETOUR)
    assert out["status"] == "error" and out["code"] == "no_route"
    assert "no road" in out["message"] and engine.rolled_back and not engine.committed


def test_change_with_a_too_long_day_is_rolled_back(monkeypatch):
    from navigation.route_reshape import reshape_route, MAX_DAY_HOURS
    assert MAX_DAY_HOURS == 12.0
    engine, calls = _fake_db(monkeypatch, _trip(), hours={"d2": 13.4})
    out = reshape_route("t1", DETOUR)
    assert out["status"] == "error" and out["code"] == "long_day"
    assert "13.4 h" in out["message"] and "not changed" in out["message"]
    assert calls == ["d2"] and engine.rolled_back and not engine.committed


def test_a_long_but_possible_day_is_saved_with_a_warning(monkeypatch):
    from navigation.route_reshape import reshape_route
    data = {"daily_schedules": [{"day_number": 2, "driving_hours": 9.1}]}
    engine, calls = _fake_db(monkeypatch, _trip(), hours={"d2": 9.1}, trip_data=data)
    out = reshape_route("t1", DETOUR)
    assert out["status"] == "success" and engine.committed
    assert out["warnings"] == ["Day 2 is now about 9.1 h of driving."]


def test_off_road_points_of_the_line_are_skipped_with_a_warning(monkeypatch):
    """_recalculate_day_route leaves out via points Google can't route through (vw-b1's
    helper); the reshape result tells the user which day lost some of the line."""
    from navigation.route_reshape import reshape_route

    def recalc(conn, sid, wps, report):
        if report is not None:
            report["dropped_via"] = [{"lat": 49.0, "lng": 13.4}]
            report["warning"] = "Skipped 1 point of the drawn line that is off roads (Google finds no road there)."
        return True
    engine, calls = _fake_db(monkeypatch, _trip(), hours={"d2": 6.0}, recalc=recalc)
    out = reshape_route("t1", DETOUR)
    assert out["status"] == "success" and engine.committed
    assert out["warnings"] == ["Day 2: Skipped 1 point of the drawn line that is off roads "
                               "(Google finds no road there)."]


def test_endpoint_answers_400_for_a_reshape_error(monkeypatch):
    import navigation.route_reshape as rr
    import tools.server as server
    monkeypatch.setattr(rr, "reshape_route", lambda trip_id, stroke: {
        "status": "error", "code": "skips_nights", "message": "The line skips the nights on days 2–6."})
    server.app.config["TESTING"] = True
    with server.app.test_client() as c:
        with c.session_transaction() as s:
            s["user_id"] = "u1"
        r = c.post("/api/reshape_route", json={"trip_id": "t1", "stroke": DETOUR})
        assert r.status_code == 400 and r.get_json()["code"] == "skips_nights"


def _last_log_line():
    import json as _json
    from tools import chat_log
    for h in chat_log._get_logger().handlers:
        h.flush()
    with open(chat_log.LOG_PATH, encoding="utf-8") as f:
        return _json.loads(f.read().strip().splitlines()[-1])


def test_map_edits_are_logged_next_to_the_chat(monkeypatch):
    import navigation.route_reshape as rr
    import navigation.route_extend as re_
    import tools.server as server
    before = {"daily_schedules": [{"driving_km": 400}, {"driving_km": 380.5}]}
    after = {"daily_schedules": [{"driving_km": 400}, {"driving_km": 420}, {"driving_km": 300}]}
    monkeypatch.setattr(server, "_get_trip_data", lambda tid: before)
    monkeypatch.setattr(server, "create_chat_session", lambda **k: {"history": [], "lang": "en"})
    server.app.config["TESTING"] = True
    with server.app.test_client() as c:
        with c.session_transaction() as s:
            s["user_id"] = "u1"

        monkeypatch.setattr(rr, "reshape_route", lambda trip_id, stroke: {
            "status": "error", "code": "skips_nights", "message": "The line skips the nights on days 2–6."})
        assert c.post("/api/reshape_route", json={"trip_id": "t1", "stroke": DETOUR}).status_code == 400
        line = _last_log_line()
        assert line["kind"] == "route_edit" and line["event"] == "reshape"
        assert line["status"] == "error" and line["code"] == "skips_nights" and line["http_status"] == 400
        assert line["days_before"] == 2 and line["km_before"] == 780.5
        assert line["stroke_points"] == 4 and line["stroke_km"] > 200

        def boom(trip_id, stroke):
            raise RuntimeError("db down")
        monkeypatch.setattr(rr, "reshape_route", boom)
        assert c.post("/api/reshape_route", json={"trip_id": "t1", "stroke": DETOUR}).status_code == 500
        line = _last_log_line()
        assert line["http_status"] == 500 and "db down" in line["error"]

        monkeypatch.setattr(re_, "extend_route", lambda trip_id, stroke, **k: {
            "status": "success", "message": "Added 1 day.", "warnings": ["Day 3 is long."],
            "trip_data": after})
        assert c.post("/api/extend_route", json={"trip_id": "t1", "stroke": DETOUR}).status_code == 200
        line = _last_log_line()
        assert line["event"] == "extend" and line["status"] == "success"
        assert (line["days_before"], line["days_after"], line["km_after"]) == (2, 3, 1120.0)
        assert line["warnings"] == ["Day 3 is long."]
    server._CHAT_SESSIONS.clear()
