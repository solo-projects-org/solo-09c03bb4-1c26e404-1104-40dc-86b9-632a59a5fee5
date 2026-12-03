#!/usr/bin/env python3
"""Runnable end-to-end trial for the multi-station dimming opportunity API.

Uses ONLY the Python standard library, so it can run against a server started
with Docker Compose or uvicorn without installing anything extra:

    # Terminal 1: start the API
    docker compose up --build        # or: uvicorn app.main:app --port 8000

    # Terminal 2: run this trial
    python3 examples/demo_stdlib.py
    python3 examples/demo_stdlib.py http://127.0.0.1:8000

It seeds a three-station scenario, checks the hand-derived qualifying runs,
proves that a rejected correction keeps the old data, and demonstrates version
pinning for repeated checks with different parameters.  It then exercises the
single-station clock-calibration QC: submitting points, per-segment
corrected-start/duration bounds, multi-threshold re-checks, a rejected
infeasible batch, and the verdict flip caused by withdrawing a point.
Exit code is non-zero if any assertion fails.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

BASE_URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
SESSION = f"DEMO-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"

# --- Canonical scenario (integer milliseconds; intervals are half-open) -----
EXPOSURES = {
    "ST-A": [
        {"start_ms": 0, "duration_ms": 1000},     # [0, 1000)
        {"start_ms": 500, "duration_ms": 400},    # [500, 900) contained overlap
        {"start_ms": 1200, "duration_ms": 1000},  # [1200, 2200)
        {"start_ms": 2200, "duration_ms": 100},   # [2200, 2300) adjacent touch
    ],
    "ST-B": [
        {"start_ms": 200, "duration_ms": 1000},   # [200, 1200)
        {"start_ms": 1500, "duration_ms": 1000},    # [1500, 2500)
        {"start_ms": 2500, "duration_ms": 100},  # [2500, 2600) adjacent
    ],
    "ST-C": [
        {"start_ms": 0, "duration_ms": 600},       # [0, 600)
        {"start_ms": 900, "duration_ms": 800},     # [900, 1700)
    ],
}

CHECKS = 0


def call(method: str, path: str, payload: dict | None = None, expect: int = 200):
    url = f"{BASE_URL}{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    print(f"\n$ {method} {path}")
    if payload is not None:
        print(f"  body: {json.dumps(payload, ensure_ascii=False)[:400]}")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            status = resp.status
            body = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        status = exc.code
        body = json.loads(exc.read().decode())
    print(f"  -> HTTP {status}")
    print(f"  resp: {json.dumps(body, ensure_ascii=False)[:900]}")
    assert status == expect, f"expected HTTP {expect}, got {status}: {body}"
    global CHECKS
    CHECKS += 1
    return body


def wait_for_health(retries: int = 40) -> None:
    for i in range(retries):
        try:
            with urllib.request.urlopen(f"{BASE_URL}/healthz", timeout=2) as r:
                if r.status == 200:
                    print(f"server healthy at {BASE_URL}")
                    return
        except OSError:
            pass
        time.sleep(0.5)
    raise SystemExit(f"server not reachable at {BASE_URL}/healthz after waiting")


def runs(body: dict) -> list[tuple[int, int]]:
    return [(iv["start_ms"], iv["end_ms"]) for iv in body["intervals"]]


def main() -> int:
    wait_for_health()
    call("GET", "/")

    # 1) Report the three stations (each PUT is a full station submission).
    for station, exps in EXPOSURES.items():
        out = call(
            "PUT",
            f"/api/v1/sessions/{SESSION}/stations/{station}/exposures",
            {"exposures": exps},
        )
        assert [ (s["start_ms"], s["end_ms"]) for s in out["coverage_segments"] ] == {
            "ST-A": [(0, 1000), (1200, 2300)],
            "ST-B": [(200, 1200), (1500, 2600)],
            "ST-C": [(0, 600), (900, 1700)],
        }[station]

    # 2) Main query: D=200ms, >=2 stations, closed start range [0, 3000].
    q = {"start_from_ms": 0, "start_to_ms": 3000,
         "duration_ms": 200, "min_stations": 2}
    out = call("GET",
               f"/api/v1/sessions/{SESSION}/opportunities?"
               "start_from_ms=0&start_to_ms=3000&duration_ms=200&min_stations=2")
    assert runs(out) == [(0, 800), (900, 1000), (1200, 2100)], runs(out)
    assert out["total_ms"] == 1803, out["total_ms"]
    assert out["served_version"] == 3

    # 3) Tighten to >=3 stations: boundary point x=1500 fits ST-C exactly.
    out = call("POST", f"/api/v1/sessions/{SESSION}/opportunities",
               {**q, "min_stations": 3})
    assert runs(out) == [(200, 400), (1500, 1500)], runs(out)
    assert out["total_ms"] == 202

    # 4) Start range clipped at 500; the dimming starting at 500 ends at 700,
    #    outside the query range but still checked against full coverage.
    out = call("GET",
               f"/api/v1/sessions/{SESSION}/opportunities?"
               "start_from_ms=0&start_to_ms=500&duration_ms=200&min_stations=2")
    assert runs(out) == [(0, 500)] and out["total_ms"] == 501

    # 5) Invalid full correction (duration 0) is rejected; old data survives.
    call("PUT", f"/api/v1/sessions/{SESSION}/stations/ST-B/exposures",
         {"exposures": [{"start_ms": 200, "duration_ms": 0}]}, expect=422)
    out = call("GET",
               f"/api/v1/sessions/{SESSION}/opportunities?"
               "start_from_ms=0&start_to_ms=3000&duration_ms=200&min_stations=2")
    assert runs(out) == [(0, 800), (900, 1000), (1200, 2100)]
    assert out["total_ms"] == 1803 and out["served_version"] == 3

    # 6) Valid whole-station correction of ST-C -> one long coverage segment.
    out = call("PUT", f"/api/v1/sessions/{SESSION}/stations/ST-C/exposures",
               {"exposures": [{"start_ms": 0, "end_ms": 3000}]})
    assert out["data_version"] == 4
    out = call("GET",
               f"/api/v1/sessions/{SESSION}/opportunities?"
               "start_from_ms=0&start_to_ms=3000&duration_ms=200&min_stations=2")
    assert runs(out) == [(0, 1000), (1200, 2400)], runs(out)
    assert out["total_ms"] == 2202

    # 7) Pin the pre-correction version 3: same submitted dataset as step 2.
    out = call("GET",
               f"/api/v1/sessions/{SESSION}/opportunities?"
               "start_from_ms=0&start_to_ms=3000&duration_ms=200&min_stations=2"
               "&version=3")
    assert out["pinned"] is True and out["served_version"] == 3
    assert runs(out) == [(0, 800), (900, 1000), (1200, 2100)]
    assert out["total_ms"] == 1803

    # 8) Batch re-check of several parameter combos from one snapshot read.
    out = call("POST", f"/api/v1/sessions/{SESSION}/analyses/batch", {
        "items": [
            {"start_from_ms": 0, "start_to_ms": 3000,
             "duration_ms": 200, "min_stations": 2},
            {"start_from_ms": 0, "start_to_ms": 3000,
             "duration_ms": 200, "min_stations": 3},
        ],
        "version": 3,
    })
    assert [r["total_ms"] for r in out["results"]] == [1803, 202]

    # ------------------------------------------------------------------
    # Clock-calibration QC (single station: ST-A, coverage [0,1000),[1200,2300))
    # ------------------------------------------------------------------

    # 9) QC submits two calibration points for ST-A:
    #    local 0 -> UTC [1000000,1000004]; local 10000 -> UTC [1010000,1010004].
    out = call(
        "POST",
        f"/api/v1/sessions/{SESSION}/stations/ST-A/clock-calibration/batches",
        {"upsert": [
            {"point_id": "P1", "local_ms": 0,
             "utc_lo_ms": 1_000_000, "utc_hi_ms": 1_000_004},
            {"point_id": "P2", "local_ms": 10_000,
             "utc_lo_ms": 1_010_000, "utc_hi_ms": 1_010_004},
        ]},
    )
    assert out["status"] == "calibrated" and out["active_point_count"] == 2
    assert out["a_range"] == {"lo": 0.9996, "hi": 1.0004}
    cal_version = out["data_version"]

    # 10) Timing QC with limits start<=5ms, duration<=2ms: both segments usable.
    out = call(
        "GET",
        f"/api/v1/sessions/{SESSION}/stations/ST-A/timing-qc"
        "?max_start_width_ms=5&max_duration_width_ms=2",
    )
    assert out["status"] == "calibrated"
    assert [s["usable"] for s in out["segments"]] == [[True], [True]]
    assert out["segments"][1]["corrected_start_ms"]["width_ms"] == 4.0
    assert abs(out["segments"][1]["duration_ms"]["width_ms"] - 0.88) < 1e-9

    # 11) Re-check with several thresholds in ONE call (one committed read).
    out = call(
        "POST",
        f"/api/v1/sessions/{SESSION}/stations/ST-A/timing-qc",
        {"checks": [
            {"max_start_width_ms": 5, "max_duration_width_ms": 2},
            {"max_start_width_ms": 4, "max_duration_width_ms": 2},
            {"max_start_width_ms": 3.9, "max_duration_width_ms": 2},
        ]},
    )
    assert [s["usable"] for s in out["segments"]] == [
        [True, True, False], [True, True, False],
    ]

    # 12) Infeasible batch (contradicts P1) -> HTTP 422, committed set kept.
    out = call(
        "POST",
        f"/api/v1/sessions/{SESSION}/stations/ST-A/clock-calibration/batches",
        {"upsert": [{"point_id": "PX", "local_ms": 10_000,
                     "utc_lo_ms": 1_000_000, "utc_hi_ms": 1_000_001}]},
        expect=422,
    )
    assert out["error"]["code"] == "CALIBRATION_INFEASIBLE"
    out = call(
        "GET",
        f"/api/v1/sessions/{SESSION}/stations/ST-A/clock-calibration",
    )
    assert [p["point_id"] for p in out["points"]] == ["P1", "P2"]

    # 13) Withdraw P2: the far segment's start uncertainty grows to 5.2 ms.
    out = call(
        "POST",
        f"/api/v1/sessions/{SESSION}/stations/ST-A/clock-calibration/batches",
        {"withdraw": ["P2"]},
    )
    assert out["applied"] == {"upserted": 0, "withdrawn": 1}

    # 14) Same QC limits: segment [1200,2300) now FAILS (5.2 ms > 5 ms).
    out = call(
        "GET",
        f"/api/v1/sessions/{SESSION}/stations/ST-A/timing-qc"
        "?max_start_width_ms=5&max_duration_width_ms=2",
    )
    seg0, seg1 = out["segments"]
    assert seg0["usable"] == [True]
    assert seg1["usable"] == [False]
    assert abs(seg1["corrected_start_ms"]["width_ms"] - 5.2) < 1e-9

    # 15) Pin the pre-withdrawal version: old verdicts are reproducible.
    out = call(
        "GET",
        f"/api/v1/sessions/{SESSION}/stations/ST-A/timing-qc"
        f"?max_start_width_ms=5&max_duration_width_ms=2&version={cal_version}",
    )
    assert out["pinned"] is True
    assert [s["usable"] for s in out["segments"]] == [[True], [True]]

    # 16) Withdraw the last point: station becomes uncalibrated.
    call(
        "POST",
        f"/api/v1/sessions/{SESSION}/stations/ST-A/clock-calibration/batches",
        {"withdraw": ["P1"]},
    )
    out = call(
        "GET",
        f"/api/v1/sessions/{SESSION}/stations/ST-A/timing-qc"
        "?max_start_width_ms=5&max_duration_width_ms=2",
    )
    assert out["status"] == "uncalibrated"
    assert all(s["corrected_start_ms"] is None for s in out["segments"])
    assert all(s["usable"] == [False] for s in out["segments"])

    print(f"\n✅ ALL {CHECKS} HTTP CHECKS PASSED for session {SESSION}")
    print("   Qualifying runs (D=200ms, K=2, v3): "
          "[0,800] [900,1000] [1200,2100] (closed start ranges), total 1803 ms")
    print("   Timing QC: both ST-A segments usable with P1+P2; after withdrawing "
          "P2 the [1200,2300) segment fails (start width 5.2 ms > 5 ms limit)")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as exc:
        print(f"\n❌ TRIAL FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)
