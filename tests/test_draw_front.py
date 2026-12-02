"""
Drawing on the map, the browser side (Dec 2026 tests): a failed plan keeps the line, a line that
skips nights switches to "New route", warnings show over the map, zooming works until the
first touch.
"""

import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def _fn(js, name, end):
    start = js.index(f"function {name}(")
    return js[start:js.index(end, start)]


def test_failed_plan_keeps_the_drawing():
    js = _read("frontend", "app.js")
    fn = _fn(js, "planDrawnRoute", "function _drawnRoutePlanned(")
    keep = fn[fn.index("if (!planned) {"):fn.index("stopDrawing();")]
    assert "return;" in keep and "draw-error" in keep and "stopDrawing" not in keep
    ok = _fn(js, "_drawnRoutePlanned", "function _drawnPlanError(")
    assert "tc.function_name === 'plan_route'" in ok and "tc.result.status === 'success'" in ok


def test_line_that_skips_nights_switches_to_new_route_and_keeps_the_line():
    js = _read("frontend", "app.js")
    fn = _fn(js, "changeTripWithLine", "// \"Driving per day\"")
    branch = fn[fn.index("if (result.status !== 'success'"):fn.index("stopDrawing();")]
    assert "'skips_nights'" in branch and "setDrawMode('new')" in branch
    assert "_clearDrawnLine" not in branch and "stopDrawing" not in branch


def test_edit_warnings_show_over_the_map():
    js = _read("frontend", "app.js")
    change = _fn(js, "changeTripWithLine", "// \"Driving per day\"")
    assert "showRouteWarnings(result.warnings)" in change
    plan = _fn(js, "planDrawnRoute", "function _drawnRoutePlanned(")
    assert "showRouteWarnings(planned.warnings)" in plan
    html = _read("frontend", "index.html")
    assert re.search(r'id="route-warning-bar"[^>]*hidden', html)
    assert 'id="route-warning-text"' in html and 'id="btn-dismiss-route-warning"' in html
    css = _read("frontend", "styles.css")
    assert ".route-warning-bar[hidden] { display: none; }" in css


def test_zoom_until_the_first_touch_and_a_hint_on_a_wide_map():
    js = _read("frontend", "app.js")
    assert "const DRAW_ZOOM_HINT_KM = 600;" in js
    hint = _fn(js, "_showDrawStartHint", "function _drawZoom(")
    assert "_mapWidthKm()" in hint and "Zoom in for a more precise route." in hint
    down = _fn(js, "_onDrawDown", "function _onDrawMove(")
    assert "zoom.hidden = true" in down
    html = _read("frontend", "index.html")
    assert 'id="draw-zoom"' in html and 'data-zoom="1"' in html and 'data-zoom="-1"' in html
