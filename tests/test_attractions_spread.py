"""POIs must be spread along the whole route, not only near the day's start/end."""
from unittest.mock import MagicMock, patch

from tools.suggest_attractions import _fetch_candidates, _spread_along_route


def _place(pid, seg, reviews):
    return {"place_id": pid, "name": pid, "lat": 52.0, "lng": 16.0 + seg,
            "user_ratings_total": reviews, "rating": 4.5, "_seg": seg}


def test_every_segment_gets_a_place_before_big_cities_get_more():
    # Segment 0 (start city) and 4 (end city) have famous places; 1-3 small ones.
    cands = [_place(f"start{i}", 0, 50000 - i) for i in range(10)]
    cands += [_place(f"end{i}", 4, 40000 - i) for i in range(10)]
    cands += [_place("mid1", 1, 120), _place("mid2", 2, 80), _place("mid3", 3, 30)]
    picks = _spread_along_route(cands, set(), 5)
    ids = {p["place_id"] for p in picks}
    assert {"mid1", "mid2", "mid3"} <= ids
    assert "start0" in ids and "end0" in ids
    assert all("_seg" not in p for p in picks)


def test_extra_slots_go_to_strongest_segments():
    cands = [_place(f"a{i}", 0, 1000 - i) for i in range(5)] + [_place("b0", 1, 10)]
    picks = _spread_along_route(cands, set(), 4)
    assert [p["place_id"] for p in picks][:2] == ["a0", "b0"]
    assert len(picks) == 4


def test_global_dedup_skips_places_used_on_another_day():
    seen = {"start0"}
    picks = _spread_along_route([_place("start0", 0, 9), _place("x", 0, 1)], seen, 2)
    assert [p["place_id"] for p in picks] == ["x"]
    assert "x" in seen


def test_fetch_candidates_queries_every_sample_point():
    # Old code stopped after 100 candidates, i.e. a few samples from the day's start.
    gm = MagicMock()
    gm.places_nearby.side_effect = lambda **kw: {"results": [
        {"place_id": f"{kw['location']}-{i}", "name": "p",
         "geometry": {"location": {"lat": kw["location"][0], "lng": kw["location"][1]}}}
        for i in range(20)]}
    samples = [(52.0, 16.0 - i) for i in range(12)]
    with patch("tools.suggest_attractions.get_cached_attractions_near", return_value=[]), \
         patch("tools.suggest_attractions.save_cached_attractions"), \
         patch("tools.suggest_attractions.maps_allows", return_value=True):
        cands = _fetch_candidates(gm, samples, ["tourist_attraction"], 25000, "k")
    assert gm.places_nearby.call_count == 12
    assert {c["_seg"] for c in cands} == set(range(12))
