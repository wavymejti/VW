# Route Planning SOP

> Standard Operating Procedure for multi-day route planning.
> **Golden Rule**: Update this SOP before updating code in `tools/plan_route.py`.

---

## Purpose

Generate a multi-day driving itinerary with waypoints, campgrounds, and
daily schedules respectful of user driving limits.

## Trigger

- User says: "Plan a 5-day trip from Munich to Croatia"
- OpenAI model extracts intent → `plan_route` function call

## Input Schema

```json
{
  "origin": {"label": "string", "lat": "number", "lng": "number"},
  "destination": {"label": "string", "lat": "number", "lng": "number"},
  "num_days": "integer",
  "max_daily_drive_hours": "number (from user preferences, default: 6)",
  "preferred_amenities": ["string"],
  "budget_per_night_eur": "number | null"
}
```

## Processing Steps

1. **Validate inputs** — origin/destination exist, num_days > 0.
2. **Calculate total route** — call Google Maps Routes API (`ComputeRoutes`)
   for origin → destination to get total distance and duration.
3. **Divide into daily segments** — split total driving by `max_daily_drive_hours`.
   Ensure each day's driving does not exceed the limit.
   A day end within `SNAP_MAX_KM` (60 km, at most a quarter of an average day) of a
   waypoint moves onto that waypoint, so the night is spent where the user visits
   (`night_near` on the day). Overnight stops, stays and the turnaround never move;
   each waypoint takes at most one night.
4. **Find overnight campings** — for each day's endpoint, call `search_campings`
   to find a suitable campground near the stopping point.
5. **Compute daily routes** — for each day, call Routes API with that day's
   waypoints (start → attractions → camping).
6. **Build DailySchedule objects** — assemble waypoints, driving stats, polylines.
7. **Persist to database** — create Trip and DailySchedule records.
8. **Return** — full trip plan with all days.

## Drawn routes (`via_points`)

A line drawn with a finger on the map (touch screens) arrives as `via_points`: pass-through
points sent to Directions as `via:lat,lng` (no stop, no extra leg), in drawing order, with
no waypoint optimisation. Each day gets the via points between its start and end; they are
stored on the day as waypoints of type `via` (never shown) so a recalculation of the day
(`_recalculate_day_route`) still follows the drawing. Whenever a trip or day mixes intermediate
stops (`attraction`, `waypoint`) with `via` points — in `plan_route`, `_compute_total_route`,
`_handle_add_attraction`, `api_add_attraction`, `edit_waypoint(action="move")`, or
`add_route_stop` — stops are interleaved among the `via` points by their position along the
route polyline (keeping the `via` points in drawing order) in both the Directions request and
`daily_schedules.waypoints`.

**A line from the start form or "Extend the trip" is a corridor, not points to hit**
(`fit_drawn_line=True` → `fit_line_to_roads`, Dec 2026). Passing every point (~10 km apart)
pulled Google off the motorways onto the small roads beside the line, with out-and-back spurs
to points next to the road (tablet test 3 Dec: Poznań → Berlin 403 km / 8.7 h). Now:
only the line's bends are kept (Ramer–Douglas–Peucker, tolerance = corridor half-width:
4% of the line's length, 20–40 km); where Google's route leaves the corridor, the line's
farthest-off points are added (≤ 3 per round); a point reached by an out-and-back spur
(≥ 4 km) is dropped and not used again; of the routes asked for, the one with the fewest spur
km, then the least straying, is kept. At most 4 requests and 12 Directions calls per line
(off-road repairs included), plus the long-detour check (one call, only when it finds points).
A straight line costs one call. The points used replace `via_points` for the days and
`plan_params`. Same drawings on real Google, 3 Dec: Poznań → Berlin 403 → 347 km, Złotniki →
Venice 1533 → 1091 km, Braniewo → Uvarovo 537 → 268 km, Toruń loop 416 km (zigzags) → 451 km
around the whole drawn loop (a 382 km route cut its northern lobe by up to 45 km and is not
taken), Gdańsk → Lithuania across the sea: error → 728 km; no spurs left. Chat changes
(`modify_route`), trips with stops and round trips still pass every via point (default
`fit_drawn_line=False`).

**Spurs on a single day** (`directions_without_spurs`, Dec 2026). Each day is asked for on its own
(from the night before), and a recalculated day (Change this part, another campsite) too, so
Google can reach a drawn point by an out-and-back spur there even when the whole route did not
(Bylin → Venezia, 3 Dec: day 3 went up the Zoldo valley past the point to turn round in Forno di
Zoldo, 369 km / 5.3 h; without the point 290 km / 3.2 h). After a day's directions in
`plan_route` and in `_recalculate_day_route`, `spur_points` looks for spurs (no call): stretches
where the way in and out run within 1 km of each other (checked at ¼, ½, ¾ and the whole arm)
and the turn lies far from the arm's ends (mountain hairpins don't count); the spur's real
extent is walked out to the junction. A point counts when the route's nearest point to it lies
on a spur, more than 2 km past its base (a point at the junction on the main road does not).
Such points are left out and the day is asked for once more; the new route is kept only if
shorter. Cost: none without a spur, one call with spurs.

## Re-planning keeps the trip's shape (`modify_route`)

`plan_route` returns how the route was shaped in `trip.plan_params`
(`{"route_stops": [...], "via_points": [...]}`, stops resolved to coordinates). Saved trips
keep it in `trips.plan_params` (JSONB, migration 009, also added on first use); the chat
session keeps it in `last_plan` for unsaved trips. `modify_route` / `add_waypoint` pass it to
`plan_route` again, so a change asked in the chat (daily limit, more days, an extra place)
keeps the form's stop order and the drawn line. To avoid doubling: drive-through stops are
dropped from the waypoints read back from the days, multi-night stops from the read-back
stays; an excluded place is removed from `route_stops`; the drawn line is dropped when the
start or the end changes.

## Changing part of a saved route (`POST /api/reshape_route`)

A drawn line whose two ends lie within 20 km of the saved route changes only that stretch
(`navigation/route_reshape.py`): the drawn points get a place along the trip in proportion
to how far along the line they are, become `via` waypoints of the days that stretch runs
through (older `via` points of the stretch are dropped, stops are kept), and only those
days are recalculated. Campsites and the other days stay; a day over 8 h gets a warning.
Saved (logged-in) trips only; the chat gets a system note about the change.

## Extending a saved trip (`POST /api/extend_route`)

A drawn line that starts within 20 km of the trip's end and ends away from the route adds
days (`navigation/route_extend.py`): if the last day ended without a night, a campsite near
the end is put on it first; then `plan_route` plans the new part from there (start = the day
after the last day, the line's points as `via_points`, optional days at the new destination)
and its days are appended. The trip's destination, end date and title follow the new end.

## Fuel, EV charging and food stops (`/api/route_stops`, `find_route_stops`)

`tools/route_stops.py` gives every driving day a clock (departure, default 09:00; driving at
the day's average speed; a 15 min break every 2 h) and picks target points: fuel when ~75%
of the tank range is used (the tank carries over days; T6.1 diesel 800 km, eHybrid 750 km),
charging when the battery reaches 20% (full each morning, fast charge to 80%; ID. Buzz
380 km). Food is not tied to a lunchtime (Dec 2026): every driving day is searched along its
length (from 1/4, 1/2 and 3/4 of the day; only the middle when several days are asked at once,
at most 6 days per call), and each place gets its own time; `at` ("15:30") picks the point where
the clock shows that time, or the day's end if the day is over by then. A stay day is searched
around the campsite (places told, not added); `near` ("Leipzig") searches around that town and
the route's closest point to it, with its distance from the route (> 30 km: `far_from_route`,
the route is not changed). Places come from Google Places API (New),
Nearby Search with basic "Pro" fields only (`tools/google_stops.py`, one call per stop point,
cached 24 h; no hours, ratings, EV/fuel options, which are billed as Enterprise/Atmosphere). A chosen
stop can be asked for by name, brand or cuisine (`query`, e.g. "McDonald's", "Shell"): then
Text Search (New) with the same Pro fields runs instead of Nearby Search (5, 15, then 30 km
around the stop point); a name found in some results keeps only those, a cuisine keeps all. A
place can show a street-level photo from Mapillary (`tools/mapillary_client.py`,
`POST /api/place_photo`; free, CC BY-SA credit shown; only with `MAPILLARY_TOKEN`): a panorama or
an image facing the place, nearer and newer first, within 60 m, then 150 m. Attractions
without a photo get one the same way (`kind: "attraction"`, `tools/place_photos.py`): first a
Wikimedia Commons photo with coordinates within 300 m (a file naming the place wins; unnamed
ones only within 120 m; maps, logos, SVGs skipped), then Mapillary. The frontend marks
placeholder images with `data-photo-lat/lng/name` and fills them once they are on screen. A chosen
place is added as a `waypoint` with `service`, emoji and `planned_time` at its position on
the day (`navigation/route_stop_add.py`); only that day is recalculated. Attractions are
re-fetched only when the trip's shape changes (day ends, 10 km steps of day length), not
when such a stop is added.

## Output Schema

```json
{
  "trip": "Trip object",
  "daily_schedules": ["DailySchedule objects"],
  "total_driving_hours": "number",
  "total_driving_km": "number"
}
```

## Constraints

- Daily driving MUST NOT exceed `max_daily_drive_hours`.
- Each overnight stop MUST have a campground (auto-selected or user-chosen).
- A day with places to visit lists `campsite_km_from_stops`; replies call a campsite
  "near X" only when it is within ~15 km of X.
- Route waypoints must be geographically logical (no backtracking).
- **Never a ferry** (product decision, Dec 2026). Every Directions request goes through
  `tools/maps_client.get_client()`, whose client adds `avoid=ferries` and drops any route that
  still uses one (a `ferry` / `ferry-train` step, a ferry in the instructions or in Google's
  warnings): `avoid` is only a preference, and with no road route Google still answers with a
  ferry (Gdańsk → Visby). A place reachable only by sea gets no route ("…by road (trips never
  use a ferry…)"); a drawn point on an island is left out as off roads. Why: Ostrowite →
  Stockholm (tablet, 3 Dec) went over the Gdynia – Karlskrona ferry (10 h 27 min counted as
  driving) and day 1 ended in the middle of the Baltic; by road it is 1779 km / 18.7 h. A drawn
  line far from any road gets a warning saying how far the route keeps from it.
- The Navigate button's Google Maps link (`tools/nav_export.py`) can't forbid ferries (Maps
  URLs have no avoid option); it passes the day's points, and the GPX file follows the planned
  ferry-free route.

## Error Handling

| Error | Action |
|---|---|
| Route impossible | Suggest increasing days or relaxing constraints |
| No camping at midpoint | Widen search radius up to 100km |
| Routes API failure | Return error, suggest manual planning |
| Trip exceeds budget | Warn user, suggest cheaper alternatives |
