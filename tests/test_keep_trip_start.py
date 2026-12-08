"""
"New route" drawn from a point on a saved trip keeps the trip's start (Dec 2026 tests).

2 Dec tablet test, logs/chat.jsonl 176-178: Kraków -> Venice lagoon, 10 days, along a drawn
arc (176). A shortcut drawn from Croatia skipped the nights (177: skips_nights); "New route"
then planned Brezovica -> lagoon (178) and the stretch from Kraków was gone. Coordinates below
are the logged ones (176: origin, 20 via, destination; 178: the line). Google is not called.
"""

import math
from datetime import date

import pytest
from googlemaps.convert import encode_polyline

from navigation.plan_form import (keep_trip_start, form_to_plan_args, FormError, MAX_VIA_POINTS,
                                  _split_via_budget)
from navigation.route_reshape import _route_points, _project

TRIP176 = [[50.0841, 20.1443], [48.9406, 20.1933], [47.9055, 19.6392], [47.0634, 18.4979],
           [46.253, 17.3193], [45.8797, 15.8546], [46.9516, 15.6526], [48.0904, 15.4912],
           [49.1407, 14.8656], [49.9561, 13.6636], [50.2952, 11.9709], [50.3603, 10.185],
           [50.064, 8.4728], [49.4059, 7.0401], [48.5665, 5.8664], [47.4862, 5.356],
           [46.3574, 5.3714], [45.4432, 6.3015], [45.0309, 7.7949], [44.8721, 9.3809],
           [45.1005, 10.9565], [45.3056, 12.548]]
LINE178 = [[45.7313, 15.9116], [45.8556, 15.794], [45.98, 15.6765], [46.0861, 15.535],
           [46.1553, 15.3448], [46.2245, 15.1545], [46.2745, 14.9528], [46.3158, 14.7458],
           [46.3571, 14.5388], [46.35, 14.324], [46.3409, 14.1088], [46.3269, 13.8953],
           [46.2689, 13.6973], [46.2109, 13.4993], [46.153, 13.3013], [46.095, 13.1033],
           [46.0247, 12.9234], [45.8868, 12.8431], [45.749, 12.7627], [45.6112, 12.6823],
           [45.4733, 12.6019], [45.3355, 12.5215]]
TODAY = date(2026, 12, 2)


def _dense(a, b, n=12):
    return [{"lat": a[0] + (b[0] - a[0]) * i / n, "lng": a[1] + (b[1] - a[1]) * i / n} for i in range(n + 1)]


def _trip(points=TRIP176, n_days=10, start="2026-12-03"):
    """A saved trip whose days follow `points` (the 176 drawn arc as an approximate road)."""
    per = math.ceil((len(points) - 1) / n_days)
    days = []
    for d in range(n_days):
        seg = points[d * per:min(len(points), (d + 1) * per + 1)]
        if len(seg) < 2:
            break
        poly = [p for a, b in zip(seg, seg[1:]) for p in _dense(a, b)]
        days.append({"day_number": d + 1, "route_polyline": encode_polyline(poly),
                     "waypoints": [{"type": "start", "lat": seg[0][0], "lng": seg[0][1]},
                                   {"type": "camping", "lat": seg[-1][0], "lng": seg[-1][1]}]})
    return {"trip": {"id": "t176", "title": "Kraków to Venice", "start_date": start,
                     "origin": {"label": "Kraków", "lat": points[0][0], "lng": points[0][1]},
                     "destination": {"label": "Venice", "lat": points[-1][0], "lng": points[-1][1]}},
            "daily_schedules": days}


def _form(line=LINE178, start_label="Brezovica", end_label="Venice", **extra):
    return {"mode": "drawn",
            "origin": {"label": start_label, "lat": line[0][0], "lng": line[0][1]},
            "destination": {"label": end_label, "lat": line[-1][0], "lng": line[-1][1]},
            "via_points": [{"lat": p[0], "lng": p[1]} for p in line[1:-1]],
            "dest_days": 1, **extra}


def test_new_route_keeps_the_trip_start():
    trip = _trip()
    out = keep_trip_start(_form(), trip, {"max_daily_drive_hours": 6.5}, today=TODAY)
    assert out["origin"]["label"] == "Kraków"
    assert out["destination"]["label"] == "Venice"                      # the line's end, by name
    assert (out["destination"]["lat"], out["destination"]["lng"]) == tuple(LINE178[-1])
    via = out["via_points"]
    assert 0 < len(via) <= MAX_VIA_POINTS

    # first the old route from Kraków to where the line begins (near Zagreb), in order...
    pts = _route_points(trip["daily_schedules"])
    junction = _project(pts, *LINE178[0])[1]
    line_set = {tuple(p) for p in LINE178}
    old = [p for p in via if (p["lat"], p["lng"]) not in line_set]
    drawn = [p for p in via if (p["lat"], p["lng"]) in line_set]
    kms = [_project(pts, p["lat"], p["lng"])[1] for p in old]
    assert old and kms == sorted(kms) and kms[-1] <= junction + 1
    assert all(_project(pts, p["lat"], p["lng"])[0] < 1 for p in old)     # on the old road
    # ...then the line, in drawing order; nothing of the old Austria-Germany-France arc
    assert via[len(old):] == drawn and len(drawn) >= len(old)
    assert [LINE178.index([p["lat"], p["lng"]]) for p in drawn] == sorted(
        LINE178.index([p["lat"], p["lng"]]) for p in drawn)

    assert out["num_days"] is None and out["dest_days"] == 1           # Auto, days there kept
    assert out["start_date"] == "2026-12-03"                            # the trip's start
    assert (out["drive_limit"], out["drive_unit"]) == (6.5, "h")        # the trip's limit


def test_kept_form_plans_kraków_to_venice():
    out = keep_trip_start(_form(), _trip(), {}, today=TODAY)
    args, summary = form_to_plan_args(out, today=TODAY)
    assert args["origin"]["label"] == "Kraków" and args["destination"]["label"] == "Venice"
    assert summary.startswith("Plan a trip: Kraków → Venice")
    assert "Brezovica" not in summary
    assert len(args["via_points"]) <= MAX_VIA_POINTS and args["more_days_if_needed"] is True
    assert args["start_date"] == "2026-12-03"


def test_only_the_line_is_the_old_behaviour():
    # no keep_trip_id: form_to_plan_args as before, Brezovica -> Venice
    args, summary = form_to_plan_args(_form(), today=TODAY)
    assert args["origin"]["label"] == "Brezovica" and summary.startswith("Plan a trip: Brezovica → Venice")


def test_line_back_on_the_route_continues_to_the_trips_destination():
    # A detour drawn from the Hungary stretch (day 3-4) back onto the route near Graz (day 5-6).
    line = [[47.43, 19.04], [47.2, 17.5], [47.05, 16.3], [46.95, 15.66]]
    out = keep_trip_start(_form(line, "Budapest", "Graz"), _trip(), {}, today=TODAY)
    assert out["origin"]["label"] == "Kraków" and out["destination"]["label"] == "Venice"
    assert (out["destination"]["lat"], out["destination"]["lng"]) == tuple(TRIP176[-1])
    pts = _route_points(_trip()["daily_schedules"])
    back = _project(pts, *line[-1])[1]
    after = [p for p in out["via_points"] if _project(pts, p["lat"], p["lng"])[1] > back - 1
             and [p["lat"], p["lng"]] not in line]
    assert after, "the old route after the line is followed again"


def test_line_drawn_backwards_is_turned_round():
    out = keep_trip_start(_form(LINE178[::-1], "Venice", "Brezovica"), _trip(), {}, today=TODAY)
    assert out["origin"]["label"] == "Kraków"
    assert (out["destination"]["lat"], out["destination"]["lng"]) == tuple(LINE178[-1])


def test_line_that_does_not_start_on_the_trip():
    line = [[44.0, 15.3], [44.5, 14.0], [45.3355, 12.5215]]   # from Zadar, 200 km off the route
    with pytest.raises(FormError) as e:
        keep_trip_start(_form(line, "Zadar"), _trip(), {}, today=TODAY)
    assert "Only the line" in str(e.value)


def test_past_trip_dates_and_form_limit():
    out = keep_trip_start(_form(drive_limit="400", drive_unit="km"), _trip(start="2026-11-20"),
                          {"max_daily_drive_hours": 6.5}, today=TODAY)
    assert "start_date" not in out                                   # past: the form's default
    assert (out["drive_limit"], out["drive_unit"]) == ("400", "km")  # the panel's own limit wins


def test_via_budget_split():
    # old route (Kraków -> Zagreb, ~650 km) is weighted 1/3 against the 346 km line
    assert _split_via_budget(650, 346, 0, 20) == (8, 12, 0)
    assert _split_via_budget(0, 300, 0, 20) == (0, 20, 0)
    assert _split_via_budget(650, 346, 0, 5) == (15, 5, 0)       # the line has only 5 points
    assert sum(_split_via_budget(3000, 600, 2000, 20)) == 20
    assert all(n >= 1 for n in _split_via_budget(3000, 600, 2000, 20))


# ── /api/plan_form ──────────────────────────────────────────────────

@pytest.fixture
def client(monkeypatch):
    import tools.server as server
    import navigation.plan_form as pf
    sent = []
    monkeypatch.setattr(server, "send_form", lambda chat, form, **k: sent.append(form) or {
        "status": "success", "text": "ok", "tool_calls": []})
    monkeypatch.setattr(server, "create_chat_session", lambda **k: {"history": [], "lang": "en"})
    monkeypatch.setattr(server, "_get_trip_data", lambda tid: _trip())
    import tools.plan_route as pr
    monkeypatch.setattr(pr, "load_plan_params", lambda tid: {"max_daily_drive_hours": 6.5})
    server.app.config["TESTING"] = True
    with server.app.test_client() as c:
        yield c, sent, server, monkeypatch
    server._CHAT_SESSIONS.clear()


def test_endpoint_keeps_the_start_of_the_users_own_trip(client):
    c, sent, server, monkeypatch = client
    monkeypatch.setattr(server, "_owned_trip", lambda tid, uid: {"id": tid, "title": "x"} if uid == "u1" else None)
    with c.session_transaction() as s:
        s["user_id"] = "u1"
    r = c.post("/api/plan_form", json={"form": _form(keep_trip_id="t176"), "conversation_id": "p1"})
    assert r.status_code == 200 and sent[-1]["origin"]["label"] == "Kraków"
    # "Only the line": no keep_trip_id, the form goes on unchanged
    r = c.post("/api/plan_form", json={"form": _form(), "conversation_id": "p1"})
    assert r.status_code == 200 and sent[-1]["origin"]["label"] == "Brezovica"


def test_endpoint_someone_elses_trip_is_404(client):
    c, sent, server, monkeypatch = client
    monkeypatch.setattr(server, "_owned_trip", lambda tid, uid: None)
    with c.session_transaction() as s:
        s["user_id"] = "u2"
    r = c.post("/api/plan_form", json={"form": _form(keep_trip_id="t176")})
    assert r.status_code == 404 and not sent
    with c.session_transaction() as s:
        s.clear()                                            # not logged in either
    assert c.post("/api/plan_form", json={"form": _form(keep_trip_id="t176")}).status_code == 404


def test_endpoint_line_off_the_trip_is_400(client):
    c, sent, server, monkeypatch = client
    monkeypatch.setattr(server, "_owned_trip", lambda tid, uid: {"id": tid, "title": "x"})
    with c.session_transaction() as s:
        s["user_id"] = "u1"
    line = [[44.0, 15.3], [44.5, 14.0], [45.3355, 12.5215]]
    r = c.post("/api/plan_form", json={"form": _form(line, "Zadar", keep_trip_id="t176")})
    assert r.status_code == 400 and "Only the line" in r.get_json()["message"] and not sent
