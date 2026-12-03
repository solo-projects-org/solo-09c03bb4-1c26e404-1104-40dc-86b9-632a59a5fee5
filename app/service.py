"""Application use cases: reporting/correction, clock calibration and analysis."""

from __future__ import annotations

import sqlite3
import time
from fractions import Fraction
from typing import Any

from .coverage import qualifying_start_runs, run_to_interval_dict
from .schemas import AnalysisSpec, CalibrationPointIn, ExposureIn, TimingCheckIn
from .timing import DRIFT_PPM, CalibrationModel


class NotFoundError(Exception):
    """Requested session/station/version/point does not exist."""


class CalibrationInfeasibleError(Exception):
    """Calibration batch rejected: no (a, b) within the drift bound fits all points."""


def now_ms() -> int:
    return int(time.time() * 1000)


def replace_station_exposures(
    conn: sqlite3.Connection,
    session_id: str,
    station_id: str,
    exposures: list[ExposureIn],
) -> tuple[int, list[tuple[int, int]]]:
    """Fully replace one station's exposures and recompute ONLY its coverage.

    Raw rows, merged coverage, version ledger and the frozen snapshot are all
    written in one ``BEGIN IMMEDIATE`` transaction.  Any failure rolls the
    station (and the whole commit) back, leaving the previous committed data
    observable.  Returns ``(new_data_version, merged_segments)``.
    """
    normalized: list[tuple[int, int, int]] = [
        (e.start_ms, e.duration_resolved, e.end_resolved) for e in exposures
    ]
    # Merge is computed from the validated payload; the same segments are what
    # gets persisted, so stored coverage always matches submitted exposures.
    merged = _merge(normalized)
    ts = now_ms()

    try:
        conn.execute("BEGIN IMMEDIATE")

        conn.execute(
            "INSERT INTO sessions (session_id, created_at_ms, data_version) "
            "VALUES (?, ?, 0) ON CONFLICT(session_id) DO NOTHING",
            (session_id, ts),
        )
        conn.execute(
            "INSERT INTO stations (session_id, station_id, created_at_ms) "
            "VALUES (?, ?, ?) ON CONFLICT(session_id, station_id) DO NOTHING",
            (session_id, station_id, ts),
        )

        # Full correction: drop this station's old raw rows and coverage only.
        conn.execute(
            "DELETE FROM exposures WHERE session_id = ? AND station_id = ?",
            (session_id, station_id),
        )
        conn.executemany(
            "INSERT INTO exposures "
            "(session_id, station_id, start_ms, duration_ms, end_ms, seq) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (session_id, station_id, start, duration, end, seq)
                for seq, (start, duration, end) in enumerate(normalized)
            ],
        )

        conn.execute(
            "DELETE FROM coverage WHERE session_id = ? AND station_id = ?",
            (session_id, station_id),
        )
        conn.executemany(
            "INSERT INTO coverage "
            "(session_id, station_id, seg_index, start_ms, end_ms) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (session_id, station_id, seg_index, start, end)
                for seg_index, (start, end) in enumerate(merged)
            ],
        )

        row = conn.execute(
            "SELECT data_version FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        new_version = int(row["data_version"]) + 1

        cal_count = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM calibration_points "
                "WHERE session_id = ? AND station_id = ?",
                (session_id, station_id),
            ).fetchone()["n"]
        )

        conn.execute(
            "UPDATE sessions SET data_version = ? WHERE session_id = ?",
            (new_version, session_id),
        )
        conn.execute(
            "INSERT INTO data_versions "
            "(session_id, version, station_id, committed_at_ms, "
            " exposure_count, coverage_segment_count, kind, "
            " calibration_point_count) "
            "VALUES (?, ?, ?, ?, ?, ?, 'exposures', ?)",
            (
                session_id,
                new_version,
                station_id,
                ts,
                len(normalized),
                len(merged),
                cal_count,
            ),
        )

        # Freeze the ENTIRE session state (coverage + calibration) at this
        # version so later re-checks can pin exactly one committed dataset.
        _snapshot_session_state(conn, session_id, new_version)

        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return new_version, merged


def _snapshot_session_state(
    conn: sqlite3.Connection, session_id: str, new_version: int
) -> None:
    """Copy the whole session's coverage and calibration into the snapshots."""
    conn.execute(
        "DELETE FROM coverage_snapshot WHERE session_id = ? AND version = ?",
        (session_id, new_version),
    )
    conn.execute(
        "INSERT INTO coverage_snapshot "
        "(session_id, version, station_id, seg_index, start_ms, end_ms) "
        "SELECT session_id, ?, station_id, seg_index, start_ms, end_ms "
        "FROM coverage WHERE session_id = ?",
        (new_version, session_id),
    )
    conn.execute(
        "DELETE FROM calibration_snapshot WHERE session_id = ? AND version = ?",
        (session_id, new_version),
    )
    conn.execute(
        "INSERT INTO calibration_snapshot "
        "(session_id, version, station_id, point_id, local_ms, "
        " utc_lo_ms, utc_hi_ms) "
        "SELECT session_id, ?, station_id, point_id, local_ms, "
        "utc_lo_ms, utc_hi_ms "
        "FROM calibration_points WHERE session_id = ?",
        (new_version, session_id),
    )


def _merge(normalized: list[tuple[int, int, int]]) -> list[tuple[int, int]]:
    # Local import keeps the algorithm module the single source of truth.
    from .coverage import merge_half_open

    return merge_half_open([(start, end) for start, _duration, end in normalized])


def _load_coverage(
    conn: sqlite3.Connection, session_id: str, version: int | None
) -> tuple[int, int, bool, dict[str, list[tuple[int, int]]], int]:
    """Load the coverage substrate for one committed version.

    Returns ``(head_version, served_version, pinned, groups, segment_count)``.
    All rows are fetched in a single SELECT, so one analysis (or a whole batch)
    reads one consistent committed dataset and never reads raw exposure detail.
    """
    sess = conn.execute(
        "SELECT data_version FROM sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    if sess is None:
        raise NotFoundError(
            f"session {session_id!r} does not exist; report exposures first"
        )
    head_version = int(sess["data_version"])

    if version is not None:
        vrow = conn.execute(
            "SELECT 1 FROM data_versions WHERE session_id = ? AND version = ?",
            (session_id, version),
        ).fetchone()
        if vrow is None:
            raise NotFoundError(
                f"version {version} of session {session_id!r} does not exist"
            )
        rows = conn.execute(
            "SELECT station_id, start_ms, end_ms FROM coverage_snapshot "
            "WHERE session_id = ? AND version = ? "
            "ORDER BY station_id, seg_index",
            (session_id, version),
        ).fetchall()
        served_version = version
        pinned = True
    else:
        rows = conn.execute(
            "SELECT station_id, start_ms, end_ms FROM coverage "
            "WHERE session_id = ? ORDER BY station_id, seg_index",
            (session_id,),
        ).fetchall()
        served_version = head_version
        pinned = False

    groups: dict[str, list[tuple[int, int]]] = {}
    for r in rows:
        groups.setdefault(r["station_id"], []).append(
            (int(r["start_ms"]), int(r["end_ms"]))
        )
    return head_version, served_version, pinned, groups, len(rows)


def run_analysis(
    conn: sqlite3.Connection,
    session_id: str,
    spec: AnalysisSpec,
    version: int | None = None,
) -> dict[str, Any]:
    """Compute qualifying runs for one parameter set from committed coverage."""
    head, served, pinned, groups, segment_count = _load_coverage(
        conn, session_id, version
    )
    runs = qualifying_start_runs(
        list(groups.values()),
        spec.start_from_ms,
        spec.start_to_ms,
        spec.duration_ms,
        spec.min_stations,
    )
    intervals = [run_to_interval_dict(run) for run in runs]
    total_ms = sum(item["length_ms"] for item in intervals)
    return {
        "session_id": session_id,
        "head_version": head,
        "served_version": served,
        "pinned": pinned,
        "params": spec.model_dump(),
        "station_count": len(groups),
        "coverage_segment_count": segment_count,
        "candidate_start_count": spec.start_to_ms - spec.start_from_ms + 1,
        "intervals": intervals,
        "total_ms": total_ms,
        "qualified_start_count": total_ms,
    }


def run_analysis_batch(
    conn: sqlite3.Connection,
    session_id: str,
    specs: list[AnalysisSpec],
    version: int | None = None,
) -> dict[str, Any]:
    """Run many parameter re-checks against a single coverage read/snapshot."""
    head, served, pinned, groups, segment_count = _load_coverage(
        conn, session_id, version
    )
    results: list[dict[str, Any]] = []
    for spec in specs:
        runs = qualifying_start_runs(
            list(groups.values()),
            spec.start_from_ms,
            spec.start_to_ms,
            spec.duration_ms,
            spec.min_stations,
        )
        intervals = [run_to_interval_dict(run) for run in runs]
        total_ms = sum(item["length_ms"] for item in intervals)
        results.append(
            {
                "session_id": session_id,
                "head_version": head,
                "served_version": served,
                "pinned": pinned,
                "params": spec.model_dump(),
                "station_count": len(groups),
                "coverage_segment_count": segment_count,
                "candidate_start_count": spec.start_to_ms - spec.start_from_ms + 1,
                "intervals": intervals,
                "total_ms": total_ms,
                "qualified_start_count": total_ms,
            }
        )
    return {
        "session_id": session_id,
        "head_version": head,
        "served_version": served,
        "pinned": pinned,
        "results": results,
    }


# ---------------------------------------------------------------------------
# Clock calibration (single-station timing QC)
# ---------------------------------------------------------------------------

def apply_calibration_batch(
    conn: sqlite3.Connection,
    session_id: str,
    station_id: str,
    upserts: list[CalibrationPointIn],
    withdraws: list[str],
) -> dict[str, Any]:
    """Apply one QC batch (add/correct/withdraw points) atomically.

    The batch is applied to the station's CURRENT effective set; the
    resulting set must admit at least one (a, b) with |a-1| <= 500 ppm that
    satisfies every point.  If not, the WHOLE batch is rejected
    (:class:`CalibrationInfeasibleError`) and the committed set is kept.
    Withdrawing an unknown point_id raises :class:`NotFoundError` and also
    leaves the committed set untouched.
    """
    ts = now_ms()
    try:
        conn.execute("BEGIN IMMEDIATE")

        conn.execute(
            "INSERT INTO sessions (session_id, created_at_ms, data_version) "
            "VALUES (?, ?, 0) ON CONFLICT(session_id) DO NOTHING",
            (session_id, ts),
        )
        conn.execute(
            "INSERT INTO stations (session_id, station_id, created_at_ms) "
            "VALUES (?, ?, ?) ON CONFLICT(session_id, station_id) DO NOTHING",
            (session_id, station_id, ts),
        )

        current = {
            r["point_id"]: r
            for r in conn.execute(
                "SELECT point_id, local_ms, utc_lo_ms, utc_hi_ms "
                "FROM calibration_points "
                "WHERE session_id = ? AND station_id = ?",
                (session_id, station_id),
            ).fetchall()
        }
        for pid in withdraws:
            if pid not in current:
                raise NotFoundError(
                    f"calibration point {pid!r} does not exist on "
                    f"station {station_id!r} of session {session_id!r}"
                )

        resulting: dict[str, tuple[int, int, int]] = {
            pid: (int(r["local_ms"]), int(r["utc_lo_ms"]), int(r["utc_hi_ms"]))
            for pid, r in current.items()
        }
        for pid in withdraws:
            del resulting[pid]
        for p in upserts:
            resulting[p.point_id] = (p.local_ms, p.utc_lo_ms, p.utc_hi_ms)

        ordered_ids = sorted(resulting)
        points = [resulting[pid] for pid in ordered_ids]
        model = CalibrationModel(points)
        if points and not model.feasible:
            raise CalibrationInfeasibleError(
                f"no (a, b) with |a-1| <= {DRIFT_PPM} ppm satisfies all "
                f"{len(points)} calibration point(s) of station "
                f"{station_id!r} in session {session_id!r}; "
                "the whole batch was rejected and the previous "
                "calibration set is kept"
            )

        # Persist the resulting effective set for THIS station only.
        conn.execute(
            "DELETE FROM calibration_points "
            "WHERE session_id = ? AND station_id = ?",
            (session_id, station_id),
        )
        conn.executemany(
            "INSERT INTO calibration_points "
            "(session_id, station_id, point_id, local_ms, utc_lo_ms, "
            " utc_hi_ms, updated_at_ms) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (session_id, station_id, pid, *resulting[pid], ts)
                for pid in ordered_ids
            ],
        )

        row = conn.execute(
            "SELECT data_version FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        new_version = int(row["data_version"]) + 1

        exposure_count = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM exposures "
                "WHERE session_id = ? AND station_id = ?",
                (session_id, station_id),
            ).fetchone()["n"]
        )
        coverage_count = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM coverage "
                "WHERE session_id = ? AND station_id = ?",
                (session_id, station_id),
            ).fetchone()["n"]
        )

        conn.execute(
            "UPDATE sessions SET data_version = ? WHERE session_id = ?",
            (new_version, session_id),
        )
        conn.execute(
            "INSERT INTO data_versions "
            "(session_id, version, station_id, committed_at_ms, "
            " exposure_count, coverage_segment_count, kind, "
            " calibration_point_count) "
            "VALUES (?, ?, ?, ?, ?, ?, 'calibration', ?)",
            (
                session_id,
                new_version,
                station_id,
                ts,
                exposure_count,
                coverage_count,
                len(points),
            ),
        )

        _snapshot_session_state(conn, session_id, new_version)

        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    a_range = None
    if points:
        a_lo, a_hi = model.a_range()
        a_range = {"lo": float(a_lo), "hi": float(a_hi)}
    return {
        "session_id": session_id,
        "station_id": station_id,
        "data_version": new_version,
        "applied": {"upserted": len(upserts), "withdrawn": len(withdraws)},
        "active_point_count": len(points),
        "status": "calibrated" if points else "uncalibrated",
        "drift_ppm": DRIFT_PPM,
        "a_range": a_range,
        "points": [
            {
                "point_id": pid,
                "local_ms": resulting[pid][0],
                "utc_lo_ms": resulting[pid][1],
                "utc_hi_ms": resulting[pid][2],
            }
            for pid in ordered_ids
        ],
    }


def _load_timing_state(
    conn: sqlite3.Connection,
    session_id: str,
    station_id: str,
    version: int | None,
) -> tuple[int, int, bool, list[tuple[int, int, int]], list[tuple[int, int]]]:
    """Load calibration points AND coverage from ONE committed state.

    Both SELECTs run inside a single read transaction, so a timing-QC query
    always sees one consistent committed snapshot even if a correction or a
    calibration batch commits concurrently.  Raw exposure detail is never
    read here -- only the materialized coverage and calibration tables.
    Returns ``(head_version, served_version, pinned, points, segments)``.
    """
    conn.execute("BEGIN")
    try:
        sess = conn.execute(
            "SELECT data_version FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if sess is None:
            raise NotFoundError(f"session {session_id!r} does not exist")
        head_version = int(sess["data_version"])

        st = conn.execute(
            "SELECT 1 FROM stations WHERE session_id = ? AND station_id = ?",
            (session_id, station_id),
        ).fetchone()
        if st is None:
            raise NotFoundError(
                f"station {station_id!r} does not exist in session {session_id!r}"
            )

        if version is not None:
            vrow = conn.execute(
                "SELECT 1 FROM data_versions WHERE session_id = ? AND version = ?",
                (session_id, version),
            ).fetchone()
            if vrow is None:
                raise NotFoundError(
                    f"version {version} of session {session_id!r} does not exist"
                )
            point_rows = conn.execute(
                "SELECT local_ms, utc_lo_ms, utc_hi_ms FROM calibration_snapshot "
                "WHERE session_id = ? AND version = ? AND station_id = ? "
                "ORDER BY point_id",
                (session_id, version, station_id),
            ).fetchall()
            seg_rows = conn.execute(
                "SELECT start_ms, end_ms FROM coverage_snapshot "
                "WHERE session_id = ? AND version = ? AND station_id = ? "
                "ORDER BY seg_index",
                (session_id, version, station_id),
            ).fetchall()
            served_version, pinned = version, True
        else:
            point_rows = conn.execute(
                "SELECT local_ms, utc_lo_ms, utc_hi_ms FROM calibration_points "
                "WHERE session_id = ? AND station_id = ? ORDER BY point_id",
                (session_id, station_id),
            ).fetchall()
            seg_rows = conn.execute(
                "SELECT start_ms, end_ms FROM coverage "
                "WHERE session_id = ? AND station_id = ? ORDER BY seg_index",
                (session_id, station_id),
            ).fetchall()
            served_version, pinned = head_version, False
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")

    points = [
        (int(r["local_ms"]), int(r["utc_lo_ms"]), int(r["utc_hi_ms"]))
        for r in point_rows
    ]
    segments = [(int(r["start_ms"]), int(r["end_ms"])) for r in seg_rows]
    return head_version, served_version, pinned, points, segments


def timing_qc(
    conn: sqlite3.Connection,
    session_id: str,
    station_id: str,
    checks: list[TimingCheckIn],
    version: int | None = None,
) -> dict[str, Any]:
    """Per-segment corrected-start / duration bounds plus usability verdicts.

    Calibration and coverage are loaded once from one committed state; every
    requested threshold pair is then evaluated against the in-memory bounds,
    so re-checking with different limits never re-reads calibration points
    or exposure detail.
    """
    head, served, pinned, points, segments = _load_timing_state(
        conn, session_id, station_id, version
    )

    model: CalibrationModel | None = None
    a_lo = a_hi = None
    if points:
        candidate = CalibrationModel(points)
        # Committed sets are feasible by construction; stay defensive.
        if candidate.feasible:
            model = candidate
            a_lo, a_hi = model.a_range()

    limits = [
        (Fraction(str(chk.max_start_width_ms)), Fraction(str(chk.max_duration_width_ms)))
        for chk in checks
    ]

    segments_out: list[dict[str, Any]] = []
    for seg_index, (c, e) in enumerate(segments):
        local_length = e - c
        if model is not None:
            assert a_lo is not None and a_hi is not None
            s_lo, s_hi = model.map_range(c)
            d_lo, d_hi = a_lo * local_length, a_hi * local_length
            s_width = s_hi - s_lo
            d_width = d_hi - d_lo
            usable = [
                s_width <= start_lim and d_width <= dur_lim
                for start_lim, dur_lim in limits
            ]
            start_out = {
                "lo": float(s_lo),
                "hi": float(s_hi),
                "width_ms": float(s_width),
            }
            duration_out = {
                "lo": float(d_lo),
                "hi": float(d_hi),
                "width_ms": float(d_width),
            }
        else:
            usable = [False] * len(checks)
            start_out = None
            duration_out = None
        segments_out.append(
            {
                "seg_index": seg_index,
                "local_start_ms": c,
                "local_end_ms": e,
                "local_length_ms": local_length,
                "corrected_start_ms": start_out,
                "duration_ms": duration_out,
                "usable": usable,
            }
        )

    return {
        "session_id": session_id,
        "station_id": station_id,
        "head_version": head,
        "served_version": served,
        "pinned": pinned,
        "status": "calibrated" if model is not None else "uncalibrated",
        "drift_ppm": DRIFT_PPM,
        "calibration_point_count": len(points),
        "a_range": (
            {"lo": float(a_lo), "hi": float(a_hi)} if model is not None else None
        ),
        "checks": [chk.model_dump() for chk in checks],
        "segments": segments_out,
    }


def list_calibration_points(
    conn: sqlite3.Connection, session_id: str, station_id: str
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT point_id, local_ms, utc_lo_ms, utc_hi_ms FROM calibration_points "
        "WHERE session_id = ? AND station_id = ? ORDER BY point_id",
        (session_id, station_id),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Read-model helpers for inspection / listing
# ---------------------------------------------------------------------------

def list_sessions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT s.session_id, s.created_at_ms, s.data_version,
               COALESCE(v.updated_at_ms, s.created_at_ms) AS updated_at_ms,
               (SELECT COUNT(*) FROM stations st WHERE st.session_id = s.session_id)
                   AS station_count,
               (SELECT COUNT(*) FROM exposures e WHERE e.session_id = s.session_id)
                   AS exposure_count,
               (SELECT COUNT(*) FROM coverage c WHERE c.session_id = s.session_id)
                   AS coverage_segment_count,
               (SELECT COUNT(*) FROM calibration_points cp
                 WHERE cp.session_id = s.session_id)
                   AS calibration_point_count
        FROM sessions s
        LEFT JOIN (
            SELECT session_id, MAX(committed_at_ms) AS updated_at_ms
            FROM data_versions GROUP BY session_id
        ) v ON v.session_id = s.session_id
        ORDER BY s.created_at_ms, s.session_id
        """
    ).fetchall()
    return [dict(r) for r in rows]


def get_session_detail(conn: sqlite3.Connection, session_id: str) -> dict[str, Any] | None:
    summary = conn.execute(
        """
        SELECT s.session_id, s.created_at_ms, s.data_version,
               COALESCE(v.updated_at_ms, s.created_at_ms) AS updated_at_ms,
               (SELECT COUNT(*) FROM stations st WHERE st.session_id = s.session_id)
                   AS station_count,
               (SELECT COUNT(*) FROM exposures e WHERE e.session_id = s.session_id)
                   AS exposure_count,
               (SELECT COUNT(*) FROM coverage c WHERE c.session_id = s.session_id)
                   AS coverage_segment_count,
               (SELECT COUNT(*) FROM calibration_points cp
                 WHERE cp.session_id = s.session_id)
                   AS calibration_point_count
        FROM sessions s
        LEFT JOIN (
            SELECT session_id, MAX(committed_at_ms) AS updated_at_ms
            FROM data_versions GROUP BY session_id
        ) v ON v.session_id = s.session_id
        WHERE s.session_id = ?
        """,
        (session_id,),
    ).fetchone()
    if summary is None:
        return None

    stations = conn.execute(
        """
        SELECT st.station_id,
               (SELECT COUNT(*) FROM exposures e
                 WHERE e.session_id = st.session_id AND e.station_id = st.station_id)
                   AS exposure_count,
               (SELECT COUNT(*) FROM coverage c
                 WHERE c.session_id = st.session_id AND c.station_id = st.station_id)
                   AS coverage_segment_count,
               (SELECT COUNT(*) FROM calibration_points cp
                 WHERE cp.session_id = st.session_id
                   AND cp.station_id = st.station_id)
                   AS calibration_point_count
        FROM stations st WHERE st.session_id = ? ORDER BY st.station_id
        """,
        (session_id,),
    ).fetchall()
    versions = conn.execute(
        """
        SELECT version, station_id, committed_at_ms, exposure_count,
               coverage_segment_count, kind, calibration_point_count
        FROM data_versions WHERE session_id = ? ORDER BY version
        """,
        (session_id,),
    ).fetchall()

    detail = dict(summary)
    detail["stations"] = [dict(r) for r in stations]
    detail["versions"] = [dict(r) for r in versions]
    return detail


def list_exposures(
    conn: sqlite3.Connection, session_id: str, station_id: str
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT seq, start_ms, duration_ms, end_ms FROM exposures "
        "WHERE session_id = ? AND station_id = ? ORDER BY seq, start_ms",
        (session_id, station_id),
    ).fetchall()
    return [dict(r) for r in rows]


def list_coverage(
    conn: sqlite3.Connection, session_id: str, station_id: str
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT seg_index, start_ms, end_ms FROM coverage "
        "WHERE session_id = ? AND station_id = ? ORDER BY seg_index",
        (session_id, station_id),
    ).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        item["length_ms"] = int(r["end_ms"]) - int(r["start_ms"])
        out.append(item)
    return out


def list_versions(conn: sqlite3.Connection, session_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT version, station_id, committed_at_ms, exposure_count, "
        "coverage_segment_count, kind, calibration_point_count FROM data_versions "
        "WHERE session_id = ? ORDER BY version",
        (session_id,),
    ).fetchall()
    return [dict(r) for r in rows]
