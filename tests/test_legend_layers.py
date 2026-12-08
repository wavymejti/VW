"""
Map legend toggles (Dec 2026): suggested highlights show only after a click on "⭐ Highlight";
Campsite, Place on the route and Photo can be hidden; the user's saved places never go away
together with the suggestions.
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


# ── Highlights hidden by default, loaded on request ─────────────────

def test_highlights_layer_starts_hidden():
    js = _read("frontend", "app.js")
    assert re.search(r"attractionsVisible:\s*false", js)
    assert re.search(r"mapLayers:\s*\{\s*highlight:\s*false,\s*campsite:\s*true,\s*place:\s*true,\s*photo:\s*true\s*\}", js)
    # nothing switches the layer on behind the user's back
    assert not re.search(r"state\.attractionsVisible\s*=\s*true", js)


def test_showing_a_trip_does_not_fetch_suggestions():
    js = _read("frontend", "app.js")
    fn = _fn(js, "displayTripOnMap", "async function toggleCampingsOnMap(")
    assert "loadAttractionsOnMap(" not in fn
    # only re-fetched for a redrawn route when the user has highlights switched on
    assert "state.mapLayers.highlight" in fn and "ensureHighlightsLoaded()" in fn


def test_suggestions_fetched_once_per_trip():
    js = _read("frontend", "app.js")
    fn = _fn(js, "ensureHighlightsLoaded", "async function setHighlightsVisible(")
    assert "state.highlightsLoadedFor === tripId" in fn
    assert "state.highlightsLoading" in fn  # double clicks share one request
    load = _fn(js, "loadAttractionsOnMap", "window.loadAttractionsOnMap")
    assert "state.highlightsLoadedFor = tripId" in load
    # a load that finishes after another trip was opened draws nothing
    assert "if (shownTripId !== tripId) return;" in load


def test_highlights_button_and_top8_share_the_layer_state():
    js = _read("frontend", "app.js")
    toggle = _fn(js, "toggleAttractionsOnMap", "window.toggleAttractionsOnMap")
    assert "setHighlightsVisible(" in toggle and "openTop5AttractionsModal()" in toggle
    top = _fn(js, "openTopHighlights", "window.openTopHighlights")
    assert "ensureHighlightsLoaded()" in top and "openTop5AttractionsModal()" in top
    assert "addEventListener('click', openTopHighlights)" in js
    sync = _fn(js, "syncMapLayerControls", "async function ensureHighlightsLoaded(")
    assert "btn-toggle-attractions" in sync and "aria-pressed" in sync


def test_legend_click_does_not_open_top8():
    js = _read("frontend", "app.js")
    fn = _fn(js, "toggleMapLegendLayer", "window.toggleMapLegendLayer")
    assert "setHighlightsVisible(" in fn
    assert "openTop5AttractionsModal" not in fn


# ── Saved places are their own layer ─────────────────────────────────

def test_saved_places_are_not_suggestion_markers():
    js = _read("frontend", "app.js")
    fn = _fn(js, "displayTripOnMap", "async function toggleCampingsOnMap(")
    assert "state.routePlaceMarkers.push(marker)" in fn
    assert "state.attractionMarkers.push" not in fn
    assert "_createAttractionMarker(attrObj, (attrObj.day_number || 1) - 1, i, 'place')" in fn


def test_clearing_suggestions_keeps_saved_places():
    js = _read("frontend", "app.js")
    fn = _fn(js, "clearAttractionMarkers", "function clearRoutePlaceMarkers(")
    assert "routePlaceMarkers" not in fn
    overlays = _fn(js, "clearMapOverlays", "function clearCampingMarkers(")
    assert "clearRoutePlaceMarkers()" in overlays  # a full redraw does clear both


def test_loaded_suggestions_skip_saved_places():
    js = _read("frontend", "app.js")
    load = _fn(js, "loadAttractionsOnMap", "window.loadAttractionsOnMap")
    assert "if (_isSavedRoutePlace(attrObj)) return;" in load
    assert "'highlight')" in load
    saved = _fn(js, "_isSavedRoutePlace", "window._attractionsCache")
    assert "'attraction'" in saved and "'waypoint'" in saved


# ── Every toggleable marker knows its layer ──────────────────────────

def test_markers_are_tagged_with_their_layer():
    js = _read("frontend", "app.js")
    attr = _fn(js, "_createAttractionMarker", "const isAdded")
    assert "map: _mapForLayer(layer)" in attr and "marker._layer = layer" in attr
    photo = _fn(js, "_createPhotoMarker", "state.markers.push(marker)")
    assert "_mapForLayer('photo')" in photo and "marker._layer = 'photo'" in photo
    camps = _fn(js, "loadCampingsOnMap", "window.loadCampingsOnMap")
    assert "_mapForLayer('campsite')" in camps and "marker._layer = 'campsite'" in camps
    add = _fn(js, "addMarker", "let displayPhotoUrl")
    assert "label === '🏕️' ? 'campsite' : null" in add


def test_set_layer_visible_walks_all_marker_lists():
    js = _read("frontend", "app.js")
    fn = _fn(js, "_layeredMarkers", "function setMapLayerVisible(")
    for lst in ("state.markers", "state.attractionMarkers", "state.routePlaceMarkers", "state.campingMarkers"):
        assert lst in fn


# ── Legend markup, a11y, i18n ────────────────────────────────────────

def test_legend_items_are_toggle_buttons():
    html = _read("frontend", "index.html")
    legend = html[html.index('id="map-legend"'):]
    legend = legend[:legend.index('id="stops-panel"')]  # the legend block only
    toggles = re.findall(r'<button type="button" class="legend-item legend-toggle" data-layer="(\w+)" aria-pressed="(\w+)"', legend)
    assert dict(toggles) == {"campsite": "true", "highlight": "false", "place": "true", "photo": "true"}
    # Start/End, route lines and D1 stay plain items
    for key in ("legend_start_end", "legend_outbound_route", "legend_return_route", "legend_day_stages"):
        assert re.search(rf'<div class="legend-item">[^\n]*data-i18n="{key}"', legend)


def test_place_on_the_route_has_i18n_next_to_the_legend_keys():
    i18n = _read("frontend", "i18n.js")
    assert i18n.count('"legend_route_place"') == 3
    for photo in ('"legend_photo": "Zdjęcie",', '"legend_photo": "Foto",', '"legend_photo": "Photo",'):
        after = i18n[i18n.index(photo) + len(photo):].lstrip()
        assert after.startswith('"legend_route_place"')
    html = _read("frontend", "index.html")
    assert 'data-i18n="legend_route_place"' in html


def test_switched_off_item_is_greyed_and_clickable():
    css = _read("frontend", "styles.css")
    assert re.search(r"\.legend-toggle\s*\{[^}]*cursor:\s*pointer", css)
    assert re.search(r'\.legend-toggle\[aria-pressed="false"\]\s*\{[^}]*opacity', css)
    assert "line-through" in css
