"""
Manual smoke test: food stops (any time of day), a named one and one near a town, against the
REAL Google APIs. Not run by pytest. Costs about 3 Nearby + 3-6 Text Search Pro calls per case
and 1 Geocoding call.

    .venv/bin/python tests/manual_short_day_stops_smoke.py [no-query|query|at|near ...]

Day 2 of a real 3.2 h trip day (tests/fixtures/short_days_route_stops.json, cf708af5): it ends
before 12:30, so until Dec 2026 it got no lunch stop and "McDonald's" was not searched at all.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools import google_stops, route_stops as rs

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "short_days_route_stops.json")
DAYS = [d for d in json.load(open(FIXTURE)) if d["trip"] == "cf708af5"]

n_calls = 0
_orig = google_stops.find_places


def counting(kind, points, radius_m=5000, query=None):
    global n_calls
    n_calls += len(points)
    print(f"   [google] {len(points)} point(s), {radius_m // 1000} km, query={query!r}")
    return _orig(kind, points, radius_m, query=query)


google_stops.find_places = counting

CASES = {
    "no-query": ("food, day 2, no name", {"day_number": 2}),
    "query": ("McDonald's, day 2", {"day_number": 2, "query": "McDonald's"}),
    "at": ("food at 11:00, day 2", {"day_number": 2, "at": "11:00"}),
    "near": ("McDonald's near Leipzig", {"query": "McDonald's", "near": "Leipzig"}),
}
for label, kw in [CASES[k] for k in (sys.argv[1:] or ["query", "near"])]:
    google_stops._cache.clear()
    n_calls, t0 = 0, time.time()
    res = rs.plan_route_stops(DAYS, "restaurant", "diesel", "09:00", **kw)
    print(f"\n== {label}: {res.get('status')} {time.time() - t0:.1f}s, {n_calls} Places call(s) "
          f"{res.get('message', '')}")
    for t in res.get("targets", []):
        print(f"  day {t['day_number']}  km {t['km']}  ~{t['eta']}  {t['reason']}"
              + (f"  near: {t['near']}" if t.get("near") else ""))
        for c in t.get("candidates", []):
            print(f"     - {c['name']} | {c.get('address')} | {c['off_route_km']} km off route"
                  f" | ~{c.get('eta')} | detour ~{c.get('detour_km')} km")
        if t.get("note"):
            print("     note:", t["note"])
