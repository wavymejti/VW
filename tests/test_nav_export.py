"""
"Send a day to navigation": waypoint choice, Google Maps link, GPX files and the
/api/trip/<id>/day/<n>/nav|gpx endpoints (DB mocked).
"""

import xml.etree.ElementTree as ET
from urllib.parse import urlparse, parse_qs

import pytest
from googlemaps.convert import encode_polyline

from tools import nav_export as nx

NS = {"g": nx.GPX_NS}
TRIP_ID = "11111111-2222-3333-4444-555555555555"
OWNER = "aaaaaaaa-0000-0000-0000-000000000001"


def wp(order, typ, lat, lng, label=None):
    return {"order": order, "type": typ, "label": label or f"{typ}{order}", "lat": lat, "lng": lng}


def long_day(n_via=20):
    """start → 20 via (one every ~0.1° lng) with an attraction and a user stop between → camping."""
    pts = [wp(0, "start", 52.0, 10.0, "Start")]
    for i in range(n_via):
        pts.append(wp(len(pts), "via", 52.0, 10.1 + i * 0.1))
        if i == 5:
            pts.append(wp(len(pts), "attraction", 52.05, 10.65, "Castle"))
        if i == 14:
            pts.append(wp(len(pts), "waypoint", 52.05, 11.55, "Bakery"))
    pts.append(wp(len(pts), "camping", 52.0, 12.5, "Camp"))
    return {"day_number": 2, "waypoints": pts, "route_polyline": None}


def query(url):
    u = urlparse(url)
    assert (u.scheme, u.netloc, u.path) == ("https", "www.google.com", "/maps/dir/")
    return {k: v[0] for k, v in parse_qs(u.query).items()}


# ── day_nav_points ────────────────────────────────────────────

def test_priority_points_always_kept_and_vias_fill_the_limit():
    pts = nx.day_nav_points(long_day(), max_stops=9)
    assert pts["origin"]["label"] == "Start"
    assert pts["destination"]["label"] == "Camp"
    assert len(pts["stops"]) == 9
    labels = [s["label"] for s in pts["stops"]]
    assert "Castle" in labels and "Bakery" in labels
    assert sum(s["type"] == "via" for s in pts["stops"]) == 7
    assert len(pts["dropped"]) == 20 - 7


def test_stops_keep_route_order_and_vias_are_spread():
    pts = nx.day_nav_points(long_day(), max_stops=9)
    orders = [s["order"] for s in pts["stops"]]
    assert orders == sorted(orders)
    via_lngs = [s["lng"] for s in pts["stops"] if s["type"] == "via"]
    # Spread along the whole day, not bunched at the start
    assert min(via_lngs) < 10.6 and max(via_lngs) > 11.5


def test_no_limit_keeps_everything():
    pts = nx.day_nav_points(long_day())
    assert len(pts["stops"]) == 22 and pts["dropped"] == []


def test_priority_points_thinned_when_they_alone_exceed_limit():
    day = {"waypoints": [wp(0, "start", 50.0, 8.0)]
           + [wp(i, "attraction", 50.0, 8.0 + i * 0.1) for i in range(1, 7)]
           + [wp(7, "end", 50.0, 9.0)]}
    pts = nx.day_nav_points(day, max_stops=3)
    assert len(pts["stops"]) == 3 and len(pts["dropped"]) == 3
    assert all(s["type"] == "attraction" for s in pts["stops"])


def test_points_without_coordinates_and_duplicates_are_skipped():
    day = {"waypoints": [
        wp(0, "start", 52.0, 10.0),
        wp(1, "via", 52.0001, 10.0001),            # ~13 m from start → duplicate
        {"order": 2, "type": "attraction", "label": "No coords", "lat": None, "lng": 10.5},
        {"order": 3, "type": "waypoint", "label": "Bad", "lat": "x", "lng": "y"},
        wp(4, "attraction", 52.0, 10.5, "Real"),
        wp(5, "camping", 52.0, 11.0, "Camp"),
        wp(6, "end", 52.0002, 11.0002, "Camp again"),  # same place as the camping
    ]}
    pts = nx.day_nav_points(day, max_stops=9)
    assert pts["origin"]["order"] == 0
    assert [s["label"] for s in pts["stops"]] == ["Real"]
    # One point at the campsite, and it's the last one of the list
    assert pts["destination"]["label"] == "Camp again"


def test_duplicate_via_is_replaced_by_the_meaningful_point():
    day = {"waypoints": [wp(0, "start", 52.0, 10.0), wp(1, "via", 52.0, 10.5),
                         wp(2, "attraction", 52.0001, 10.5001, "Castle"), wp(3, "end", 52.0, 11.0)]}
    assert [s["label"] for s in nx.day_nav_points(day)["stops"]] == ["Castle"]


def test_list_position_not_order_decides_origin_and_destination():
    # "order" is stale / missing after edits; the list position is what the app maintains
    day = {"waypoints": [wp(5, "start", 52.0, 10.0, "Start"), wp(1, "attraction", 52.0, 10.5, "Mid"),
                         {**wp(0, "camping", 52.0, 11.0, "Camp"), "order": None}]}
    pts = nx.day_nav_points(day)
    assert (pts["origin"]["label"], pts["stops"][0]["label"], pts["destination"]["label"]) == ("Start", "Mid", "Camp")


# ── Driving order regressions (review of feature/day-navigation-export) ──

STRAIGHT = [(52.0, 16.0 + i * 0.05) for i in range(101)]  # lng 16.0 → 21.0


def lngs_in_url(url):
    q = query(url)
    pts = [q["origin"], *(q["waypoints"].split("|") if "waypoints" in q else []), q["destination"]]
    return [round(float(p.split(",")[1]), 2) for p in pts]


def gpx_lngs(xml, path):
    return [round(float(e.get("lon")), 2) for e in ET.fromstring(xml).findall(path, NS)]


def test_route_stop_added_mid_route_is_not_the_destination():
    from navigation.route_stop_add import insert_in_order, stop_waypoint
    poly = encode_polyline(STRAIGHT)
    wps = [{"order": 1, "type": "start", "label": "Poznań", "lat": 52.0, "lng": 16.0},
           {"order": 2, "type": "camping", "label": "Camp", "lat": 52.0, "lng": 21.0}]
    fuel = stop_waypoint({"name": "Orlen", "lat": 52.01, "lng": 18.0, "place_id": "orlen1"}, "fuel")
    assert "order" not in fuel
    day = {"day_number": 1, "waypoints": insert_in_order(wps, fuel, poly), "route_polyline": poly}

    assert lngs_in_url(nx.google_maps_url(day)) == [16.0, 18.0, 21.0]
    pts = nx.day_nav_points(day)
    assert pts["destination"]["label"] == "Camp" and pts["stops"][0]["label"] == "Orlen"
    assert gpx_lngs(nx.day_gpx({}, day), "g:wpt") == [16.0, 18.0, 21.0]
    # Without a polyline the list order is used
    day["route_polyline"] = None
    assert lngs_in_url(nx.google_maps_url(day)) == [16.0, 18.0, 21.0]
    assert gpx_lngs(nx.day_gpx({}, day), "g:rte/g:rtept") == [16.0, 18.0, 21.0]


def test_plan_route_layout_attractions_before_via_follows_the_route():
    # plan_route stores start, attractions, via, camping — but the route drives via first
    poly = encode_polyline(STRAIGHT)
    wps = [wp(1, "start", 52.0, 16.0, "Start"), wp(2, "attraction", 52.02, 20.5, "Castle")]
    wps += [wp(3 + i, "via", 52.0, lng) for i, lng in enumerate((16.5, 17.5, 18.5, 19.5))]
    wps.append(wp(7, "camping", 52.0, 21.0, "Camp"))
    day = {"day_number": 1, "waypoints": wps, "route_polyline": poly}

    expected = [16.0, 16.5, 17.5, 18.5, 19.5, 20.5, 21.0]
    assert lngs_in_url(nx.google_maps_url(day)) == expected
    # Thinned to 2 stops: the attraction stays, one via, still in driving order
    lngs = lngs_in_url(nx.google_maps_url(day, max_waypoints=2))
    assert lngs == sorted(lngs) and 20.5 in lngs and len(lngs) == 4
    assert gpx_lngs(nx.day_gpx({}, day), "g:wpt") == [16.0, 20.5, 21.0]


def test_points_at_the_same_route_position_keep_list_order():
    poly = encode_polyline(STRAIGHT)
    day = {"waypoints": [wp(0, "start", 52.0, 16.0), wp(1, "attraction", 52.1, 18.0, "North"),
                         wp(2, "attraction", 51.9, 18.0, "South"), wp(3, "end", 52.0, 21.0)],
           "route_polyline": poly}
    assert [s["label"] for s in nx.day_nav_points(day)["stops"]] == ["North", "South"]


def test_single_point_day_has_destination_only():
    pts = nx.day_nav_points({"waypoints": [wp(0, "camping", 45.0, 6.0, "Camp")]})
    assert pts["origin"] is None and pts["stops"] == []
    assert pts["destination"]["label"] == "Camp"


def test_stay_day_and_empty_day_raise():
    with pytest.raises(nx.NavExportError):
        nx.day_nav_points({"waypoints": [wp(0, "stay", 45.0, 6.0)]})
    with pytest.raises(nx.NavExportError):
        nx.day_nav_points({"waypoints": [{"type": "start", "lat": None, "lng": None}]})
    with pytest.raises(nx.NavExportError):
        nx.day_nav_points({"waypoints": []})


# ── google_maps_url ───────────────────────────────────────────

def test_google_maps_url_format():
    url = nx.google_maps_url(long_day())
    q = query(url)
    assert q["api"] == "1" and q["travelmode"] == "driving"
    assert q["origin"] == "52.000000,10.000000"
    assert q["destination"] == "52.000000,12.500000"
    wps = q["waypoints"].split("|")
    assert len(wps) == 9
    assert "52.050000,10.650000" in wps  # the attraction, by coordinates
    # Encoded as the docs ask: "|" → %7C, "," → %2C, no raw separators left
    assert "%7C" in url and "%2C" in url and "|" not in url
    assert len(url) < 2048


def test_google_maps_url_mobile_limit():
    q = query(nx.google_maps_url(long_day(), max_waypoints=3))
    assert len(q["waypoints"].split("|")) == 3


def test_google_maps_url_never_exceeds_nine():
    q = query(nx.google_maps_url(long_day(), max_waypoints=50))
    assert len(q["waypoints"].split("|")) == 9


def test_google_maps_url_two_points_and_single_point():
    q = query(nx.google_maps_url({"waypoints": [wp(0, "start", 1.5, 2.5), wp(1, "end", 3, 4)]}))
    assert "waypoints" not in q and q["origin"] == "1.500000,2.500000"
    q = query(nx.google_maps_url({"waypoints": [wp(0, "camping", 45.0, 6.0)]}))
    assert "origin" not in q and q["destination"] == "45.000000,6.000000"


def test_google_maps_url_stay_day_raises():
    with pytest.raises(nx.NavExportError):
        nx.google_maps_url({"waypoints": [wp(0, "stay", 45.0, 6.0)]})


# ── GPX ───────────────────────────────────────────────────────

def test_day_gpx_waypoints_and_track():
    day = long_day()
    track = [(52.0, 10.0 + i * 0.05) for i in range(51)]
    day["route_polyline"] = encode_polyline(track)
    root = ET.fromstring(nx.day_gpx({"title": "Alps"}, day))
    assert root.tag == f"{{{nx.GPX_NS}}}gpx" and root.get("version") == "1.1"
    names = [w.findtext("g:name", namespaces=NS) for w in root.findall("g:wpt", NS)]
    assert names == ["Start", "Castle", "Bakery", "Camp"]  # no via points
    trkpts = root.findall("g:trk/g:trkseg/g:trkpt", NS)
    assert len(trkpts) == 51
    assert float(trkpts[-1].get("lon")) == pytest.approx(12.5)
    assert root.find("g:rte", NS) is None
    assert root.findtext("g:metadata/g:name", namespaces=NS) == "Alps — Day 2"


def test_day_gpx_escapes_special_characters():
    label = 'Camping <Lac> & Co "Bellevue"'
    day = {"day_number": 1, "waypoints": [wp(0, "start", 46.0, 6.0, "A"), wp(1, "camping", 46.2, 6.1, label)],
           "route_polyline": None}
    xml = nx.day_gpx({"title": "Trip & <fun>"}, day)
    assert "<Lac>" not in xml and "&amp; Co" in xml
    root = ET.fromstring(xml)
    assert root.findall("g:wpt", NS)[1].findtext("g:name", namespaces=NS) == label
    assert root.findtext("g:metadata/g:name", namespaces=NS) == "Trip & <fun> — Day 1"


def test_day_gpx_without_polyline_uses_a_route():
    root = ET.fromstring(nx.day_gpx({}, long_day()))
    assert root.find("g:trk", NS) is None
    assert len(root.findall("g:rte/g:rtept", NS)) == 24  # every point incl. via


def test_day_gpx_broken_polyline_falls_back_to_route():
    day = long_day()
    day["route_polyline"] = "\x00not-a-polyline"
    root = ET.fromstring(nx.day_gpx({}, day))
    assert root.find("g:rte", NS) is not None


def test_day_gpx_single_point_and_stay_day():
    root = ET.fromstring(nx.day_gpx({}, {"waypoints": [wp(0, "camping", 45.0, 6.0, "Camp")]}))
    assert len(root.findall("g:wpt", NS)) == 1
    with pytest.raises(nx.NavExportError):
        nx.day_gpx({}, {"waypoints": [wp(0, "stay", 45.0, 6.0)]})


def test_trip_gpx_one_segment_per_driving_day():
    d1 = long_day()
    d1["day_number"] = 1
    d1["route_polyline"] = encode_polyline([(52.0, 10.0), (52.0, 12.5)])
    stay = {"day_number": 2, "waypoints": [wp(0, "stay", 52.0, 12.5)]}
    d3 = {"day_number": 3, "waypoints": [wp(0, "start", 52.0, 12.5), wp(1, "end", 53.0, 13.0)]}
    root = ET.fromstring(nx.trip_gpx({"title": "T", "daily_schedules": [d1, stay, d3]}))
    segs = root.findall("g:trk/g:trkseg", NS)
    assert len(segs) == 2
    assert [len(s.findall("g:trkpt", NS)) for s in segs] == [2, 2]
    # Day 1's campsite and day 3's start are the same place → one <wpt>
    names = [w.findtext("g:name", namespaces=NS) for w in root.findall("g:wpt", NS)]
    assert names == ["Start", "Castle", "Bakery", "Camp", "end1"]
    with pytest.raises(nx.NavExportError):
        nx.trip_gpx({"daily_schedules": [stay]})


def test_load_trip_for_nav_rejects_non_uuid_without_db():
    assert nx.load_trip_for_nav("not-a-uuid") is None


# ── Endpoints ─────────────────────────────────────────────────

def stored_trip():
    d1 = long_day()
    d1["day_number"] = 1
    return {"id": TRIP_ID, "user_id": OWNER, "title": "Alps",
            "daily_schedules": [d1, {"day_number": 2, "waypoints": [wp(0, "stay", 52.0, 12.5)]}]}


@pytest.fixture
def client(monkeypatch):
    from tools import server
    monkeypatch.setattr(server, "load_trip_for_nav", lambda tid: stored_trip() if tid == TRIP_ID else None)
    with server.app.test_client() as c:
        yield c


def login(c, user_id=OWNER):
    with c.session_transaction() as s:
        s["user_id"] = user_id


ENDPOINTS = [f"/api/trip/{TRIP_ID}/day/1/nav", f"/api/trip/{TRIP_ID}/day/1/gpx", f"/api/trip/{TRIP_ID}/gpx"]


@pytest.mark.parametrize("path", ENDPOINTS)
def test_endpoints_require_login(client, path):
    assert client.get(path).status_code == 401


@pytest.mark.parametrize("path", ENDPOINTS)
def test_someone_elses_trip_is_not_found(client, path):
    login(client, "bbbbbbbb-0000-0000-0000-000000000002")
    assert client.get(path).status_code == 404


def test_missing_trip_and_missing_day_are_not_found(client):
    login(client)
    assert client.get("/api/trip/00000000-0000-0000-0000-000000000000/day/1/nav").status_code == 404
    assert client.get(f"/api/trip/{TRIP_ID}/day/9/nav").status_code == 404
    assert client.get(f"/api/trip/{TRIP_ID}/day/9/gpx").status_code == 404


def test_stay_day_is_a_bad_request(client):
    login(client)
    for kind in ("nav", "gpx"):
        r = client.get(f"/api/trip/{TRIP_ID}/day/2/{kind}")
        assert r.status_code == 400
        assert "stay" in r.get_json()["message"]


def test_nav_endpoint_returns_link_and_counts(client):
    login(client)
    r = client.get(f"/api/trip/{TRIP_ID}/day/1/nav")
    assert r.status_code == 200
    data = r.get_json()
    assert data["waypoints_used"] == 9 and data["waypoints_dropped"] == 13
    assert len(query(data["google_maps_url"])["waypoints"].split("|")) == 9
    r = client.get(f"/api/trip/{TRIP_ID}/day/1/nav?max_waypoints=3")
    assert r.get_json()["waypoints_used"] == 3


def test_gpx_endpoints_return_attachment(client):
    login(client)
    r = client.get(f"/api/trip/{TRIP_ID}/day/1/gpx")
    assert r.status_code == 200
    assert r.mimetype == "application/gpx+xml"
    assert r.headers["Content-Disposition"] == 'attachment; filename="vw-trip-day-1.gpx"'
    ET.fromstring(r.data)
    r = client.get(f"/api/trip/{TRIP_ID}/gpx")
    assert r.status_code == 200 and r.mimetype == "application/gpx+xml"
    assert "vw-trip.gpx" in r.headers["Content-Disposition"]
