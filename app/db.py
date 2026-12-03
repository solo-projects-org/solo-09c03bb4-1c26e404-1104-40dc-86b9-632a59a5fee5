"""SQLite persistence for sessions, raw exposures and materialized coverage.

Design notes
------------
* Raw exposure rows are the submitted detail; ``coverage`` stores the merged
  seamless segments per station and is maintained inside the same write
  transaction as the raw rows, so "new exposures and coverage take effect
  together".
* ``coverage_snapshot`` freezes the whole session coverage at every committed
  ``data_version``.  Analyses may pin a version to repeatedly check different
  durations / station counts against exactly the same submitted dataset.
* SQLite runs in WAL mode with a busy timeout so that correction writes and
  read-only queries can proceed concurrently; readers never block writers.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

DEFAULT_DB_PATH = os.environ.get("SKYWATCH_DB", "data/skywatch.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id    TEXT PRIMARY KEY,
    created_at_ms INTEGER NOT NULL,
    data_version  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS stations (
    session_id    TEXT NOT NULL,
    station_id    TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    PRIMARY KEY (session_id, station_id)
);

-- Raw submitted exposure segments (half-open [start_ms, end_ms)).
CREATE TABLE IF NOT EXISTS exposures (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL,
    station_id  TEXT NOT NULL,
    start_ms    INTEGER NOT NULL,
    duration_ms INTEGER NOT NULL,
    end_ms      INTEGER NOT NULL,
    seq         INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_exposures_lookup
    ON exposures (session_id, station_id, start_ms);

-- Materialized per-station merged continuous coverage.
CREATE TABLE IF NOT EXISTS coverage (
    session_id  TEXT NOT NULL,
    station_id  TEXT NOT NULL,
    seg_index   INTEGER NOT NULL,
    start_ms    INTEGER NOT NULL,
    end_ms      INTEGER NOT NULL,
    PRIMARY KEY (session_id, station_id, seg_index)
);
CREATE INDEX IF NOT EXISTS idx_coverage_session
    ON coverage (session_id, station_id);

-- One row per committed change (monotonic session version).  ``kind`` is
-- 'exposures' for a full-station exposure correction and 'calibration' for
-- a clock-calibration batch; the counts describe the touched station's
-- state right after the commit.
CREATE TABLE IF NOT EXISTS data_versions (
    session_id               TEXT NOT NULL,
    version                  INTEGER NOT NULL,
    station_id               TEXT NOT NULL,
    committed_at_ms          INTEGER NOT NULL,
    exposure_count           INTEGER NOT NULL,
    coverage_segment_count   INTEGER NOT NULL,
    kind                     TEXT NOT NULL DEFAULT 'exposures',
    calibration_point_count  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (session_id, version)
);

-- Frozen full-session coverage at each version (for pinned re-checks).
CREATE TABLE IF NOT EXISTS coverage_snapshot (
    session_id  TEXT NOT NULL,
    version     INTEGER NOT NULL,
    station_id  TEXT NOT NULL,
    seg_index   INTEGER NOT NULL,
    start_ms    INTEGER NOT NULL,
    end_ms      INTEGER NOT NULL,
    PRIMARY KEY (session_id, version, station_id, seg_index)
);
CREATE INDEX IF NOT EXISTS idx_snapshot_lookup
    ON coverage_snapshot (session_id, version);

-- Effective clock-calibration points per (session, station).  A point says:
-- at local reading local_ms the true UTC instant is inside the CLOSED
-- interval [utc_lo_ms, utc_hi_ms].  Committed sets are always feasible
-- under UTC = a*local + b with |a-1| <= 500 ppm (infeasible batches are
-- rejected wholesale and never reach this table).
CREATE TABLE IF NOT EXISTS calibration_points (
    session_id    TEXT NOT NULL,
    station_id    TEXT NOT NULL,
    point_id      TEXT NOT NULL,
    local_ms      INTEGER NOT NULL,
    utc_lo_ms     INTEGER NOT NULL,
    utc_hi_ms     INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    PRIMARY KEY (session_id, station_id, point_id)
);
CREATE INDEX IF NOT EXISTS idx_calibration_lookup
    ON calibration_points (session_id, station_id);

-- Frozen full-session calibration set at each version, so a pinned timing-QC
-- query reads coverage and calibration from the SAME committed state.
CREATE TABLE IF NOT EXISTS calibration_snapshot (
    session_id  TEXT NOT NULL,
    version     INTEGER NOT NULL,
    station_id  TEXT NOT NULL,
    point_id    TEXT NOT NULL,
    local_ms    INTEGER NOT NULL,
    utc_lo_ms   INTEGER NOT NULL,
    utc_hi_ms   INTEGER NOT NULL,
    PRIMARY KEY (session_id, version, station_id, point_id)
);
CREATE INDEX IF NOT EXISTS idx_calibration_snapshot_lookup
    ON calibration_snapshot (session_id, version);
"""

# Idempotent column additions for databases created by older versions.
_MIGRATIONS = (
    ("data_versions", "kind", "kind TEXT NOT NULL DEFAULT 'exposures'"),
    (
        "data_versions",
        "calibration_point_count",
        "calibration_point_count INTEGER NOT NULL DEFAULT 0",
    ),
)


def resolve_db_path(db_path: str | os.PathLike[str] | None = None) -> str:
    return str(db_path or DEFAULT_DB_PATH)


def connect(db_path: str | os.PathLike[str] | None = None) -> sqlite3.Connection:
    """Open a SQLite connection tuned for concurrent read/write service use.

    FastAPI runs sync endpoints (and possibly sync yield-dependency setup) in
    a worker thread pool, so a per-request connection may be created and used
    on different pool threads.  ``check_same_thread=False`` allows that; each
    connection is still owned by exactly one request and used serially, so
    there is no cross-thread sharing of a live connection.  Cross-request
    coordination is provided by SQLite WAL + busy_timeout and the explicit
    write transaction.
    """
    path = resolve_db_path(db_path)
    conn = sqlite3.connect(
        path, timeout=15.0, isolation_level=None, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    # Autocommit-ish mode: we issue explicit BEGIN/COMMIT where needed.
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(db_path: str | os.PathLike[str] | None = None) -> None:
    """Create the schema and parent directory if needed."""
    path = Path(resolve_db_path(db_path))
    if path.parent and not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
        for table, column, ddl in _MIGRATIONS:
            existing = {
                row["name"]
                for row in conn.execute(f"PRAGMA table_info({table})")
            }
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")
    finally:
        conn.close()
