"""Tests for single-station clock-calibration QC: exact math + API integration."""

from __future__ import annotations

import random
from fractions import Fraction
from itertools import combinations

import pytest

from app.timing import (
    A_HI_BOUND,
    A_LO_BOUND,
    DRIFT_PPM,
    CalibrationModel,
)

SESSION = "QC-20261203"

# ST-A coverage used by the API tests: [0,1000) and [1200,2300) local ms.
ST_A_EXPOSURES = [
    {"start_ms": 0, "duration_ms": 1000},
    {"start_ms": 1200, "duration_ms": 1100},
]

# Demo calibration points (shared by tests and examples/):
#   P1: local 0     -> UTC [1_000_000, 1_000_004]
#   P2: local 10000 -> UTC [1_010_000, 1_010_004]
P1 = {"point_id": "P1", "local_ms": 0, "utc_lo_ms": 1_000_000, "utc_hi_ms": 1_000_004}
P2 = {"point_id": "P2", "local_ms": 10_000, "utc_lo_ms": 1_010_000, "utc_hi_ms": 1_010_004}


def seed_station_a(client, session_id: str = SESSION) -> None:
    r = client.put(
        f"/api/v1/sessions/{session_id}/stations/ST-A/exposures",
        json={"exposures": ST_A_EXPOSURES},
    )
    assert r.status_code == 200, r.text


def submit_points(client, upsert=None, withdraw=None, session_id: str = SESSION,
                  station: str = "ST-A", expect: int = 200):
    body: dict = {}
    if upsert is not None:
        body["upsert"] = upsert
    if withdraw is not None:
        body["withdraw"] = withdraw
    r = client.post(
        f"/api/v1/sessions/{session_id}/stations/{station}/clock-calibration/batches",
        json=body,
    )
    assert r.status_code == expect, r.text
    return r


def qc_get(client, start_limit, dur_limit, session_id: str = SESSION,
           station: str = "ST-A", version=None, expect: int = 200):
    params = {
        "max_start_width_ms": start_limit,
        "max_duration_width_ms": dur_limit,
    }
    if version is not None:
        params["version"] = version
    r = client.get(
        f"/api/v1/sessions/{session_id}/stations/{station}/timing-qc",
        params=params,
    )
    assert r.status_code == expect, r.text
    return r.json() if expect == 200 else r


# ---------------------------------------------------------------------------
# Exact math (hand-computed values)
# ---------------------------------------------------------------------------

def test_single_point_ranges_are_drift_bound_plus_interval():
    m = CalibrationModel([(1000, 5000, 5002)])
    assert m.feasible
    assert m.a_range() == (A_LO_BOUND, A_HI_BOUND)
    # At the point's own local reading the map equals its UTC interval.
    assert m.map_range(1000) == (Fraction(5000), Fraction(5002))
    # 1000 ms away: uncertainty grows by 2*500ppm*1000 = 1 ms around it.
    assert m.map_range(2000) == (Fraction(11999, 2), Fraction(12005, 2))
    # Duration of a 1000 ms span: a*1000 with a in [1-500ppm, 1+500ppm].
    assert m.duration_range(1000) == (Fraction(1999, 2), Fraction(2001, 2))


def test_two_exact_points_pin_parameters():
    m = CalibrationModel([(0, 7, 7), (1000, 1007, 1007)])
    assert m.feasible
    assert m.a_range() == (Fraction(1), Fraction(1))
    assert m.map_range(500) == (Fraction(507), Fraction(507))
    assert m.duration_range(250) == (Fraction(250), Fraction(250))


def test_contradictory_points_are_infeasible():
    # b >= 0 and 10000a + b <= 1 imply a <= 1/10000, violating a >= 1-500ppm.
    assert not CalibrationModel([(0, 0, 4), (10000, 0, 1)]).feasible


def test_drift_bound_500ppm_enforced():
    # Implied a = 1.01 exceeds 1+500ppm -> infeasible.
    assert not CalibrationModel([(0, 0, 0), (1000, 1010, 1010)]).feasible
    # Implied a in [1, 1.001] is clipped by the drift bound to [1, 1.0005].
    m = CalibrationModel([(0, 0, 0), (1000, 1000, 1001)])
    assert m.feasible
    assert m.a_range() == (Fraction(1), A_HI_BOUND)


def test_empty_set_is_not_feasible():
    m = CalibrationModel([])
    assert not m.feasible
    with pytest.raises(ValueError):
        m.a_range()
    with pytest.raises(ValueError):
        m.map_range(0)


def test_demo_scenario_exact_bounds():
    m = CalibrationModel([(0, 1_000_000, 1_000_004), (10_000, 1_010_000, 1_010_004)])
    assert m.a_range() == (Fraction(9996, 10000), Fraction(10004, 10000))
    # Segment [0,1000): corrected start is b itself.
    assert m.map_range(0) == (Fraction(1_000_000), Fraction(1_000_004))
    # Segment [1200,2300): parallelogram corners give [1001200, 1001204].
    assert m.map_range(1200) == (Fraction(1001200), Fraction(1001204))
    # Duration bounds use ONE (a, b) per end: a*1100 exactly.
    assert m.duration_range(1100) == (Fraction(109956, 100), Fraction(110044, 100))


def test_duration_never_mixes_parameter_sets():
    # The naive "end_hi - start_lo" mixes different (a, b) pairs and would
    # overstate the duration upper bound; the honest bound is a_hi * L.
    m = CalibrationModel([(0, 1_000_000, 1_000_004), (10_000, 1_010_000, 1_010_004)])
    _d_lo, d_hi = m.duration_range(1100)
    _s_lo, _s_hi = m.map_range(1200)
    _e_lo, e_hi = m.map_range(2300)
    mixed_hi = e_hi - m.map_range(1200)[0]
    assert mixed_hi == Fraction(1104)  # loose, mixes pairs
    assert d_hi == Fraction(110044, 100)  # 1100.44 < 1104
    assert d_hi < mixed_hi


def test_fractional_bounds_after_withdrawal():
    # Only P1 remains: a in [1-500ppm, 1+500ppm], b in [1e6, 1e6+4].
    m = CalibrationModel([(0, 1_000_000, 1_000_004)])
    s_lo, s_hi = m.map_range(1200)
    assert s_lo == Fraction(5005997, 5)  # 1001199.4
    assert s_hi == Fraction(5006023, 5)  # 1001204.6
    assert s_hi - s_lo == Fraction(26, 5)  # 5.2 ms, fractional
    d_lo, d_hi = m.duration_range(1100)
    assert d_hi - d_lo == Fraction(11, 10)  # 1.1 ms


def _brute_vertices(points):
    """Reference feasible-vertex enumeration for cross-checking."""
    lines = [(Fraction(1), Fraction(0), A_LO_BOUND), (Fraction(1), Fraction(0), A_HI_BOUND)]
    for t, lo, hi in points:
        lines.append((Fraction(t), Fraction(1), Fraction(lo)))
        lines.append((Fraction(t), Fraction(1), Fraction(hi)))
    verts = []
    for (a1, b1, c1), (a2, b2, c2) in combinations(lines, 2):
        det = a1 * b2 - a2 * b1
        if det == 0:
            continue
        va = (c1 * b2 - c2 * b1) / det
        vb = (a1 * c2 - a2 * c1) / det
        if not (A_LO_BOUND <= va <= A_HI_BOUND):
            continue
        if all(Fraction(lo) <= va * t + vb <= Fraction(hi) for t, lo, hi in points):
            verts.append((va, vb))
    return verts


def test_envelope_matches_brute_force_vertex_enumeration():
    rng = random.Random(20261203)
    feasible_checked = 0
    for _ in range(1500):
        points = []
        for _ in range(rng.randint(1, 6)):
            t = rng.randint(-50, 50)
            lo = rng.randint(-100, 100)
            points.append((t, lo, lo + rng.randint(0, 20)))
        model = CalibrationModel(points)
        verts = _brute_vertices(points)
        assert model.feasible == bool(verts), points
        if not verts:
            continue
        feasible_checked += 1
        assert model.a_range() == (
            min(a for a, _ in verts),
            max(a for a, _ in verts),
        )
        for c in (rng.randint(-60, 60), rng.randint(-60, 60), 0):
            assert model.map_range(c) == (
                min(a * c + b for a, b in verts),
                max(a * c + b for a, b in verts),
            )
    assert feasible_checked > 100  # the random mix exercises both branches


# ---------------------------------------------------------------------------
# API: submit / read-back / QC query / withdraw / versioning
# ---------------------------------------------------------------------------

def test_submit_batch_and_read_back(client):
    seed_station_a(client)
    r = submit_points(client, upsert=[P2, P1])  # order normalized by point_id
    body = r.json()
    assert body["data_version"] == 2
    assert body["applied"] == {"upserted": 2, "withdrawn": 0}
    assert body["active_point_count"] == 2
    assert body["status"] == "calibrated"
    assert body["drift_ppm"] == 500
    assert body["a_range"] == {"lo": 0.9996, "hi": 1.0004}
    assert [p["point_id"] for p in body["points"]] == ["P1", "P2"]

    rb = client.get(
        f"/api/v1/sessions/{SESSION}/stations/ST-A/clock-calibration"
    )
    assert rb.status_code == 200
    assert [p["point_id"] for p in rb.json()["points"]] == ["P1", "P2"]
    assert rb.json()["points"][0] == P1


def test_timing_qc_calibrated_bounds_and_verdicts(client):
    seed_station_a(client)
    submit_points(client, upsert=[P1, P2])

    body = qc_get(client, 5, 2)
    assert body["status"] == "calibrated"
    assert body["calibration_point_count"] == 2
    assert body["served_version"] == 2 and body["pinned"] is False
    assert body["a_range"] == {"lo": 0.9996, "hi": 1.0004}
    assert body["checks"] == [
        {"max_start_width_ms": 5.0, "max_duration_width_ms": 2.0}
    ]

    seg0, seg1 = body["segments"]
    assert (seg0["local_start_ms"], seg0["local_end_ms"]) == (0, 1000)
    assert seg0["corrected_start_ms"] == {
        "lo": 1_000_000.0, "hi": 1_000_004.0, "width_ms": 4.0
    }
    assert seg0["duration_ms"] == {
        "lo": 999.6, "hi": 1000.4, "width_ms": 0.8
    }
    assert seg0["usable"] == [True]

    assert (seg1["local_start_ms"], seg1["local_end_ms"]) == (1200, 2300)
    assert seg1["corrected_start_ms"] == {
        "lo": 1001200.0, "hi": 1001204.0, "width_ms": 4.0
    }
    assert seg1["duration_ms"]["width_ms"] == pytest.approx(0.88)
    assert seg1["usable"] == [True]


def test_timing_qc_multiple_checks_from_one_read(client):
    seed_station_a(client)
    submit_points(client, upsert=[P1, P2])
    r = client.post(
        f"/api/v1/sessions/{SESSION}/stations/ST-A/timing-qc",
        json={
            "checks": [
                {"max_start_width_ms": 5, "max_duration_width_ms": 2},
                {"max_start_width_ms": 4, "max_duration_width_ms": 2},
                {"max_start_width_ms": 3.9, "max_duration_width_ms": 0.7},
            ]
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["checks"]) == 3
    # Same bounds for every check; only the verdicts differ (start width 4.0,
    # duration width 0.8 / 0.88).
    seg0, seg1 = body["segments"]
    assert seg0["usable"] == [True, True, False]
    assert seg1["usable"] == [True, True, False]
    # Fractional threshold respected: 4.0 <= 4 passes, 4.0 <= 3.9 fails.


def test_withdraw_point_flips_verdict(client):
    seed_station_a(client)
    submit_points(client, upsert=[P1, P2])
    before = qc_get(client, 5, 2)
    assert [s["usable"] for s in before["segments"]] == [[True], [True]]

    r = submit_points(client, withdraw=["P2"])
    assert r.json()["applied"] == {"upserted": 0, "withdrawn": 1}
    assert r.json()["active_point_count"] == 1
    assert r.json()["data_version"] == 3

    after = qc_get(client, 5, 2)
    assert after["status"] == "calibrated"
    seg0, seg1 = after["segments"]
    # Near the remaining point the segment is still usable...
    assert seg0["usable"] == [True]
    assert seg0["corrected_start_ms"]["width_ms"] == 4.0
    # ...but 1200 ms away the start uncertainty widened to 5.2 ms > 5 ms.
    assert seg1["corrected_start_ms"]["width_ms"] == pytest.approx(5.2)
    assert seg1["corrected_start_ms"]["lo"] == pytest.approx(1001199.4)
    assert seg1["corrected_start_ms"]["hi"] == pytest.approx(1001204.6)
    assert seg1["duration_ms"]["width_ms"] == pytest.approx(1.1)
    assert seg1["usable"] == [False]

    # Pinning the pre-withdrawal version reproduces the old verdicts.
    pinned = qc_get(client, 5, 2, version=2)
    assert pinned["pinned"] is True and pinned["served_version"] == 2
    assert [s["usable"] for s in pinned["segments"]] == [[True], [True]]

    # The POST multi-check path honors the same version pin.
    r = client.post(
        f"/api/v1/sessions/{SESSION}/stations/ST-A/timing-qc",
        json={"version": 2, "checks": [
            {"max_start_width_ms": 5, "max_duration_width_ms": 2},
            {"max_start_width_ms": 3, "max_duration_width_ms": 2},
        ]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["served_version"] == 2
    assert [s["usable"] for s in r.json()["segments"]] == [
        [True, False], [True, False],
    ]


def test_withdraw_all_points_marks_uncalibrated(client):
    seed_station_a(client)
    submit_points(client, upsert=[P1, P2])
    submit_points(client, withdraw=["P1", "P2"])
    body = qc_get(client, 5, 2)
    assert body["status"] == "uncalibrated"
    assert body["calibration_point_count"] == 0
    assert body["a_range"] is None
    assert all(s["corrected_start_ms"] is None for s in body["segments"])
    assert all(s["duration_ms"] is None for s in body["segments"])
    assert all(s["usable"] == [False] for s in body["segments"])


def test_withdraw_unknown_point_is_404_and_keeps_state(client):
    seed_station_a(client)
    submit_points(client, upsert=[P1, P2])
    r = submit_points(client, withdraw=["NOPE"], expect=404)
    assert r.json()["error"]["code"] == "NOT_FOUND"
    # State untouched: still 2 points, version still 2, verdicts unchanged.
    rb = client.get(
        f"/api/v1/sessions/{SESSION}/stations/ST-A/clock-calibration"
    ).json()
    assert len(rb["points"]) == 2
    assert qc_get(client, 5, 2)["served_version"] == 2


def test_infeasible_batch_rejected_and_original_kept(client):
    seed_station_a(client)
    submit_points(client, upsert=[P1, P2])
    # PX contradicts P1: 10000a + b <= 1000001 with b >= 1000000 -> a <= 1e-4.
    px = {"point_id": "PX", "local_ms": 10_000,
          "utc_lo_ms": 1_000_000, "utc_hi_ms": 1_000_001}
    r = submit_points(client, upsert=[px], expect=422)
    assert r.json()["error"]["code"] == "CALIBRATION_INFEASIBLE"

    rb = client.get(
        f"/api/v1/sessions/{SESSION}/stations/ST-A/clock-calibration"
    ).json()
    assert [p["point_id"] for p in rb["points"]] == ["P1", "P2"]
    body = qc_get(client, 5, 2)
    assert body["served_version"] == 2  # no new version was committed
    assert [s["usable"] for s in body["segments"]] == [[True], [True]]


def test_infeasible_first_batch_creates_nothing(client):
    seed_station_a(client)
    bad1 = {"point_id": "B1", "local_ms": 0, "utc_lo_ms": 0, "utc_hi_ms": 4}
    bad2 = {"point_id": "B2", "local_ms": 10_000, "utc_lo_ms": 0, "utc_hi_ms": 1}
    r = submit_points(client, upsert=[bad1, bad2], station="ST-B", expect=422)
    assert r.json()["error"]["code"] == "CALIBRATION_INFEASIBLE"
    # The whole batch rolled back: ST-B does not exist at all.
    r = client.get(f"/api/v1/sessions/{SESSION}/stations/ST-B/timing-qc",
                   params={"max_start_width_ms": 1, "max_duration_width_ms": 1})
    assert r.status_code == 404


def test_batch_validation_errors(client):
    seed_station_a(client)
    # Empty batch.
    submit_points(client, upsert=[], withdraw=[], expect=422)
    # utc_lo > utc_hi.
    submit_points(
        client,
        upsert=[{"point_id": "P", "local_ms": 0, "utc_lo_ms": 5, "utc_hi_ms": 4}],
        expect=422,
    )
    # Duplicate ids inside upsert.
    submit_points(client, upsert=[P1, P1], expect=422)
    # Same id in upsert and withdraw.
    submit_points(client, upsert=[P1], withdraw=["P1"], expect=422)
    # Blank point id.
    submit_points(
        client,
        upsert=[{"point_id": " ", "local_ms": 0, "utc_lo_ms": 0, "utc_hi_ms": 1}],
        expect=422,
    )
    # Nothing was committed along the way.
    rb = client.get(
        f"/api/v1/sessions/{SESSION}/stations/ST-A/clock-calibration"
    ).json()
    assert rb["points"] == []


def test_uncalibrated_station_with_coverage(client):
    seed_station_a(client)
    body = qc_get(client, 5, 2)
    assert body["status"] == "uncalibrated"
    assert body["calibration_point_count"] == 0
    assert len(body["segments"]) == 2  # coverage still listed
    assert all(s["usable"] == [False] for s in body["segments"])


def test_timing_qc_unknown_session_or_station(client):
    r = client.get(
        "/api/v1/sessions/NOPE/stations/ST-A/timing-qc",
        params={"max_start_width_ms": 1, "max_duration_ms": 1,
                "max_duration_width_ms": 1},
    )
    assert r.status_code == 404
    seed_station_a(client)
    r = client.get(
        f"/api/v1/sessions/{SESSION}/stations/ST-Z/timing-qc",
        params={"max_start_width_ms": 1, "max_duration_width_ms": 1},
    )
    assert r.status_code == 404
    # Unknown pinned version -> 404.
    r = client.get(
        f"/api/v1/sessions/{SESSION}/stations/ST-A/timing-qc",
        params={"max_start_width_ms": 1, "max_duration_width_ms": 1, "version": 9},
    )
    assert r.status_code == 404


def test_timing_qc_limit_validation(client):
    seed_station_a(client)
    base = f"/api/v1/sessions/{SESSION}/stations/ST-A/timing-qc"
    assert client.get(base, params={
        "max_start_width_ms": -1, "max_duration_width_ms": 1}).status_code == 422
    assert client.get(base, params={
        "max_start_width_ms": "nan", "max_duration_width_ms": 1}).status_code == 422
    assert client.get(base, params={
        "max_start_width_ms": 1, "max_duration_width_ms": "abc"}).status_code == 422
    r = client.post(base, json={"checks": []})
    assert r.status_code == 422


def test_exposure_correction_changes_qc_segments(client):
    seed_station_a(client)
    submit_points(client, upsert=[P1, P2])
    # Correct exposures: one long segment [0, 2300).
    r = client.put(
        f"/api/v1/sessions/{SESSION}/stations/ST-A/exposures",
        json={"exposures": [{"start_ms": 0, "end_ms": 2300}]},
    )
    assert r.status_code == 200
    body = qc_get(client, 5, 2)
    assert body["served_version"] == 3
    assert len(body["segments"]) == 1
    seg = body["segments"][0]
    assert (seg["local_start_ms"], seg["local_end_ms"]) == (0, 2300)
    # Calibration survived the exposure correction (same committed state).
    assert body["status"] == "calibrated"
    assert seg["duration_ms"]["width_ms"] == pytest.approx(0.0008 * 2300)


def test_versions_ledger_and_session_detail(client):
    seed_station_a(client)
    submit_points(client, upsert=[P1, P2])
    submit_points(client, withdraw=["P2"])

    versions = client.get(f"/api/v1/sessions/{SESSION}/versions").json()["versions"]
    assert [(v["version"], v["kind"]) for v in versions] == [
        (1, "exposures"), (2, "calibration"), (3, "calibration"),
    ]
    assert versions[1]["calibration_point_count"] == 2
    assert versions[2]["calibration_point_count"] == 1

    detail = client.get(f"/api/v1/sessions/{SESSION}").json()
    assert detail["data_version"] == 3
    assert detail["calibration_point_count"] == 1
    st_a = detail["stations"][0]
    assert st_a["calibration_point_count"] == 1

    sessions = client.get("/api/v1/sessions").json()["sessions"]
    assert sessions[0]["calibration_point_count"] == 1


def test_calibration_does_not_change_analysis_results(client):
    """Original analysis API behaves exactly as before calibration commits."""
    seed_station_a(client)
    params = {"start_from_ms": 0, "start_to_ms": 3000,
              "duration_ms": 200, "min_stations": 1}
    before = client.get(
        f"/api/v1/sessions/{SESSION}/opportunities", params=params
    ).json()
    assert before["served_version"] == 1

    submit_points(client, upsert=[P1, P2])  # bumps version to 2
    after = client.get(
        f"/api/v1/sessions/{SESSION}/opportunities", params=params
    ).json()
    # Same coverage -> same intervals/total; only the served version moved.
    assert after["served_version"] == 2
    assert after["intervals"] == before["intervals"]
    assert after["total_ms"] == before["total_ms"]

    pinned = client.get(
        f"/api/v1/sessions/{SESSION}/opportunities",
        params={**params, "version": 1},
    ).json()
    assert pinned["intervals"] == before["intervals"]


def test_calibration_batch_on_fresh_station_auto_creates(client):
    r = submit_points(client, upsert=[P1], session_id="QC-NEW", station="ST-N")
    assert r.json()["data_version"] == 1
    body = qc_get(client, 5, 2, session_id="QC-NEW", station="ST-N")
    assert body["status"] == "calibrated"
    assert body["segments"] == []  # no coverage reported yet
