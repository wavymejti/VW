"""
Drawn routes, planner side (Dec 2026; .tmp/HANDOFF_draw_route_vw58.md P2/P3).

- A drawn point Google can't route through (a forest, a field) made the whole Directions request
  ZERO_RESULTS: "No route found" (logs/chat.jsonl index 120, 121, 125, 157, 174). Such points
  are now found and left out, with a warning.
- After a failed drawn plan the model planned again without the drawing (index 158).
- Extending with "Extra days = Auto" could still fail on the day count.
Google and the model are mocked; the fixture holds the logged requests.
"""

import json
import math
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import tools.plan_route as pr
import navigation.chat_handler as ch
from navigation.plan_form import form_to_plan_args, estimate_days
from tests.test_draw_route import _directions, _pt
from tests.test_route_extend import env  # noqa: F401  (fixture)
import navigation.route_extend as re_

FIXTURE = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "drawn_routes_offroad.json")))


def _key(p):
    return round(p[0], 6), round(p[1], 6)


class OffRoadMaps:
    """Directions mock: ZERO_RESULTS ([]) whenever a request passes through one of `bad`."""

    def __init__(self, bad=(), no_route_at_all=False):
        self.bad = {_key((p["lat"], p["lng"])) for p in bad}
        self.no_route_at_all = no_route_at_all
        self.calls = []

    def directions(self, **kwargs):
        self.calls.append(kwargs)
        if self.no_route_at_all:
            return []
        if any(_key(_pt(w)) in self.bad for w in kwargs.get("waypoints") or []):
            return []
        return _directions(**kwargs)


@pytest.fixture
def planner(monkeypatch):
    def use(maps):
        monkeypatch.setattr(pr, "get_maps_client", lambda: maps)
        monkeypatch.setattr(pr, "get_weather_forecast", lambda *a, **k: {"status": "error"})
        monkeypatch.setattr(pr, "search_campings", lambda lat, lng, **k: {"status": "success", "results": [
            {"name": "Camp", "lat": lat, "lng": lng, "place_id": "c"}]})
        return maps
    return use


def _logged(index):
    entry = FIXTURE[f"log_index_{index}"]
    args = dict(entry["plan_route"])
    bad = [args["via_points"][i] for i in entry["bad_via_indices"] or []]
    return args, bad


# ── P2: off-road points of a drawn line ───────────────────────

@pytest.mark.parametrize("index,expected", [(120, "Skipped 1 point "), (125, "Skipped 2 points ")])
def test_unroutable_via_points_are_dropped_with_warning(planner, index, expected):
    """Poznań -> Taufkirchen (Bayerischer Wald point) and Hatzfeld -> Magdeburg (two points)."""
    args, bad = _logged(index)
    maps = planner(OffRoadMaps(bad))
    result = pr.plan_route(**{**args, "start_date": "2027-05-10", "more_days_if_needed": True})
    assert result["status"] == "success", result
    assert any(w.startswith(expected) and "off roads" in w for w in result["warnings"])
    bad_keys = {_key((p["lat"], p["lng"])) for p in bad}
    kept = result["trip"]["plan_params"]["via_points"]
    assert len(kept) == 20 - len(bad) and not bad_keys & {_key((p["lat"], p["lng"])) for p in kept}
    day_calls = maps.calls[-len(result["daily_schedules"]):]
    assert not any(_key(_pt(w)) in bad_keys for c in day_calls for w in c.get("waypoints") or [])
    for d in result["daily_schedules"]:
        assert not any(w["type"] == "via" and _key((w["lat"], w["lng"])) in bad_keys for w in d["waypoints"])


def test_line_far_off_roads_is_an_error_not_a_silent_route(planner):
    args, _ = _logged(125)
    planner(OffRoadMaps(args["via_points"]))           # every point off roads
    result = pr.plan_route(**{**args, "start_date": "2027-05-10"})
    assert result["status"] == "error" and "too many of its points are off roads" in result["message"]


def _kwargs(via, stops=()):
    return {"origin": "52.4,16.9", "destination": "48.1,11.6", "mode": "driving",
            "waypoints": [f"via:{p['lat']},{p['lng']}" for p in via] + list(stops)}


VIA20 = [{"lat": 52.0 - i * 0.2, "lng": 16.5 - i * 0.25} for i in range(20)]


def test_helper_costs_nothing_extra_when_the_route_works():
    maps = OffRoadMaps()
    directions, dropped = pr.directions_skipping_bad_via(maps, _kwargs(VIA20))
    assert directions and dropped == [] and len(maps.calls) == 1


@pytest.mark.parametrize("bad_idx,max_calls", [([13], 8), ([3, 10], 14), ([0], 8), ([19], 8),
                                               ([1, 7, 12, 18], 1 + pr.MAX_VIA_REPAIR_CALLS)])
def test_helper_finds_bad_points_within_the_call_limit(bad_idx, max_calls):
    bad = [VIA20[i] for i in bad_idx]
    maps = OffRoadMaps(bad)
    directions, dropped = pr.directions_skipping_bad_via(maps, _kwargs(VIA20, stops=["50.0,14.4"]))
    assert directions and dropped == bad
    assert len(maps.calls) <= max_calls                       # incl. the first, failed call
    assert all("50.0,14.4" in c["waypoints"] for c in maps.calls[1:])   # the stop always stays


def test_helper_gives_up_within_its_limits():
    maps = OffRoadMaps(VIA20)                                   # nothing on the line is routable
    directions, dropped = pr.directions_skipping_bad_via(maps, _kwargs(VIA20))
    assert directions == [] and len(dropped) <= pr.MAX_DROPPED_VIA
    assert len(maps.calls) <= 1 + pr.MAX_VIA_REPAIR_CALLS


def test_helper_no_route_even_without_via_is_two_calls():
    maps = OffRoadMaps(no_route_at_all=True)
    assert pr.directions_skipping_bad_via(maps, _kwargs(VIA20)) == ([], [])
    assert len(maps.calls) == 2 and "waypoints" not in maps.calls[1]


def test_warning_says_when_much_of_the_line_is_off_roads():
    assert pr.off_road_warning([], 20) is None
    assert "redraw" not in pr.off_road_warning(VIA20[:2], 20)
    assert "7 of 20 points" in pr.off_road_warning(VIA20[:7], 20)


def test_recalculating_a_day_leaves_out_an_off_road_point(monkeypatch):
    from navigation import dispatcher
    bad = {"type": "via", "lat": 49.48983, "lng": 14.05078}     # Čimelice, index 121
    maps = OffRoadMaps([bad])
    monkeypatch.setattr("tools.maps_client.get_client", lambda: maps)
    conn = MagicMock()
    wps = [{"type": "start", "lat": 52.4, "lng": 16.9}, {"type": "via", "lat": 50.07, "lng": 14.43}, bad,
           {"type": "camping", "lat": 48.3, "lng": 14.28}]
    report = {}
    assert dispatcher._recalculate_day_route(conn, "sid", wps, report=report)
    saved = json.loads(conn.execute.call_args.args[1]["wps"])
    assert [w["type"] for w in saved] == ["start", "via", "camping"]
    assert report["dropped_via"] == [{"lat": 49.48983, "lng": 14.05078}] and "Skipped 1 point" in report["warning"]
    assert dispatcher._recalculate_day_route(MagicMock(), "sid", wps)      # report is optional


# ── P3: a failed drawn plan is explained, not replaced ────────

def _model(seen):
    """The model tries plan_route again without the drawing unless tools are switched off."""
    def create(**kwargs):
        seen.append(kwargs)
        if kwargs.get("tool_choice") == "none":
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                content="The drawn route could not be planned: it needs about 41 hours of driving.",
                tool_calls=None))])
        call = SimpleNamespace(id="c2", type="function", function=SimpleNamespace(
            name="plan_route", arguments=json.dumps({"origin": "Środa", "destination": "Cornellà", "num_days": 7})))
        msg = SimpleNamespace(content=None, tool_calls=[call],
                              model_dump=lambda **k: {"role": "assistant", "content": None, "tool_calls": []})
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])
    return create


def _send(monkeypatch, form):
    entry = FIXTURE["log_index_158"]
    dispatched, seen = [], []
    monkeypatch.setattr(ch, "dispatch", lambda name, args: dispatched.append((name, args)) or {
        "status": "error", "message": entry["tool_calls"][0]["message"]})
    monkeypatch.setattr(ch, "_store_message", lambda *a, **k: None)
    monkeypatch.setattr(ch, "_stored_trip", lambda *a, **k: False)
    monkeypatch.setattr(ch, "log_chat_turn", lambda *a, **k: None)
    session = {"client": SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_model(seen)))),
               "tools": [{"type": "function", "function": {"name": "plan_route"}}],
               "history": [{"role": "system", "content": "P"}], "lang": "en", "user_id": "anon"}
    return ch.send_form(session, form), dispatched, seen


def test_send_form_drawn_does_not_drop_drawing_on_error(monkeypatch):
    """Index 158: Środa Wlkp. -> Cornellà with 20 drawn points; plan_route failed (41.2 h > 36 h)
    and the model planned again with 0 points and 7 days."""
    args = FIXTURE["log_index_158"]["plan_route"]
    form = {"mode": "drawn", "origin": args["origin"], "destination": args["destination"],
            "via_points": args["via_points"], "num_days": 6}
    result, dispatched, seen = _send(monkeypatch, form)
    assert [name for name, _ in dispatched] == ["plan_route"]          # no second plan without the line
    assert len(dispatched[0][1]["via_points"]) == 20
    assert len(seen) == 1 and seen[0]["tool_choice"] == "none"
    assert "could not be planned" in result["text"]


def test_other_forms_may_still_try_again(monkeypatch):
    args = FIXTURE["log_index_158"]["plan_route"]
    form = {"mode": "direct", "origin": args["origin"], "destination": args["destination"], "num_days": 6}
    _, dispatched, seen = _send(monkeypatch, form)
    assert "tool_choice" not in seen[0] and len(dispatched) >= 2


def test_drawn_auto_days_use_a_slower_pace():
    """Index 158 by the old estimate: 6 days; 41.2 h of driving needs 7 at 6 h."""
    args = FIXTURE["log_index_158"]["plan_route"]
    form = {"mode": "drawn", "origin": args["origin"], "destination": args["destination"],
            "via_points": args["via_points"]}
    plan_args, _ = form_to_plan_args(form)
    assert plan_args["num_days"] == math.ceil(41.2 / 6) == 7
    straight = estimate_days(args["origin"], args["destination"], [], False)
    assert straight < plan_args["num_days"]                          # no line: motorway pace as before


# ── extend with Auto days ─────────────────────────────────────

LINE = [{"lat": 49.2, "lng": 16.65}, {"lat": 48.95, "lng": 19.0}, {"lat": 48.7, "lng": 21.25},
        {"lat": 48.92, "lng": 24.71}]


def test_extend_route_auto_days_sets_more_days_if_needed(env):  # noqa: F811
    state, _ = env
    re_.extend_route("t1", LINE)
    assert state["planned"]["more_days_if_needed"] is True
    re_.extend_route("t1", LINE, extra_days=3)
    assert state["planned"]["more_days_if_needed"] is False and state["planned"]["num_days"] == 3
