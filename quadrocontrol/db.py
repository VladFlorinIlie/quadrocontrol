"""SQLite store for time-series history, events, the device-write log and the server-side send queue.

Settings stay in config.json (small, hand-editable); everything that grows lives here.
History tiers: raw 5 s samples -> 1 min averages -> 15 min averages, each with its own retention.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

COLS = ([f"temp{i}" for i in range(1, 5)] + [f"out{i}" for i in range(1, 5)]
        + [f"rpm{i}" for i in range(1, 5)] + [f"power{i}" for i in range(1, 5)] + ["flow"])

# (table, bucket seconds, retention seconds, source table)
TIERS = [
    ("samples", 5, int(float(os.environ.get("HISTORY_RAW_HOURS", 48)) * 3600), None),
    ("samples_1m", 60, int(float(os.environ.get("HISTORY_1M_DAYS", 30)) * 86400), "samples"),
    ("samples_15m", 900, int(float(os.environ.get("HISTORY_15M_DAYS", 365)) * 86400), "samples_1m"),
]
EVENTS_KEEP_DAYS = 365
WRITES_KEEP_DAYS = 3650

SCHEMA = [f"CREATE TABLE IF NOT EXISTS {t} (ts INTEGER PRIMARY KEY, {', '.join(c + ' REAL' for c in COLS)})"
          for t, *_ in TIERS] + [
    """CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, ts REAL NOT NULL, level TEXT NOT NULL, msg TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS events_ts ON events(ts)",
    """CREATE TABLE IF NOT EXISTS writes (id INTEGER PRIMARY KEY, ts REAL NOT NULL, reason TEXT NOT NULL,
         changed INTEGER NOT NULL, areas TEXT NOT NULL, backup TEXT, ok INTEGER NOT NULL, error TEXT)""",
    "CREATE INDEX IF NOT EXISTS writes_ts ON writes(ts)",
    """CREATE TABLE IF NOT EXISTS pending (id INTEGER PRIMARY KEY CHECK (id = 1), data TEXT NOT NULL,
         version INTEGER NOT NULL, updated REAL NOT NULL)""",
    "CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)",
]
SCHEMA_VERSION = "1"


class Store:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        with self.lock:
            for stmt in SCHEMA:
                self.db.execute(stmt)
            self.db.execute("INSERT OR IGNORE INTO meta VALUES ('schema', ?)", (SCHEMA_VERSION,))
            self.db.execute("INSERT OR IGNORE INTO pending VALUES (1, ?, 0, ?)", (json.dumps(empty_pending()), time.time()))

    def close(self):
        with self.lock:
            self.db.close()

    # ------------------------------------------------------------------ history
    def add_sample(self, ts: float, values: dict):
        row = [int(ts)] + [values.get(c) for c in COLS]
        with self.lock:
            self.db.execute(f"INSERT OR REPLACE INTO samples VALUES ({','.join('?' * len(row))})", row)

    def maintain(self, now: float | None = None):
        """Roll finished buckets up into the coarser tiers, then drop rows past retention."""
        now = int(now or time.time())
        avg = ", ".join(f"AVG({c})" for c in COLS)
        with self.lock:
            for table, bucket, keep, src in TIERS:      # roll up first (finest -> coarsest) ...
                if src:
                    last = self.db.execute(f"SELECT MAX(ts) FROM {table}").fetchone()[0]
                    start = (last + bucket) if last is not None else 0
                    end = now - now % bucket  # only complete buckets
                    if end > start:
                        self.db.execute(
                            f"INSERT OR REPLACE INTO {table} SELECT (ts / {bucket}) * {bucket}, {avg} FROM {src} "
                            f"WHERE ts >= ? AND ts < ? GROUP BY ts / {bucket}", (start, end))
            for table, bucket, keep, src in TIERS:      # ... then prune, so nothing is dropped un-aggregated
                self.db.execute(f"DELETE FROM {table} WHERE ts < ?", (now - keep,))
            self.db.execute("DELETE FROM events WHERE ts < ?", (now - EVENTS_KEEP_DAYS * 86400,))
            self.db.execute("DELETE FROM writes WHERE ts < ?", (now - WRITES_KEEP_DAYS * 86400,))

    def history(self, seconds: int, max_points: int = 600, series=None, now: float | None = None) -> dict:
        now = int(now or time.time())
        start = now - seconds
        series = [s for s in (series or COLS) if s in COLS]
        # finest tier that still covers the whole range
        table, bucket = TIERS[-1][0], TIERS[-1][1]
        for t, b, keep, _ in TIERS:
            if seconds <= keep:
                table, bucket = t, b
                break
        step = max(bucket, -(-seconds // max(1, max_points)))
        step = -(-step // bucket) * bucket
        cols = ", ".join(f"ROUND(AVG({c}), 2)" for c in series)
        with self.lock:
            rows = self.db.execute(
                f"SELECT MAX(ts), {cols} FROM {table} WHERE ts >= ? GROUP BY ts / {step} ORDER BY 1",
                (start,)).fetchall()
        return {"t": [r[0] for r in rows], "series": {s: [r[k + 1] for r in rows] for k, s in enumerate(series)},
                "resolution_s": step, "tier": table}

    # ------------------------------------------------------------------ events
    def add_event(self, level: str, msg: str, ts: float | None = None):
        with self.lock:
            self.db.execute("INSERT INTO events (ts, level, msg) VALUES (?, ?, ?)", (ts or time.time(), level, msg))

    def events(self, limit=100, before: float | None = None) -> list:
        with self.lock:
            rows = self.db.execute("SELECT ts, level, msg FROM events WHERE ts < ? ORDER BY ts DESC LIMIT ?",
                                   (before or 1e12, limit)).fetchall()
        return [{"time": r[0], "level": r[1], "msg": r[2]} for r in rows]

    # ------------------------------------------------------------------ device write log
    def add_write(self, reason: str, changed: int, areas: list, backup: str | None, ok: bool, error: str | None = None):
        with self.lock:
            self.db.execute("INSERT INTO writes (ts, reason, changed, areas, backup, ok, error) VALUES (?,?,?,?,?,?,?)",
                            (time.time(), reason, changed, json.dumps(areas), backup, int(ok), error))

    def writes(self, limit=100) -> list:
        with self.lock:
            rows = self.db.execute("SELECT ts, reason, changed, areas, backup, ok, error FROM writes "
                                   "ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
        return [{"time": r[0], "reason": r[1], "changed": r[2], "areas": json.loads(r[3]),
                 "backup": r[4], "ok": bool(r[5]), "error": r[6]} for r in rows]

    def write_count(self, since: float = 0) -> int:
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM writes WHERE ok = 1 AND ts >= ?", (since,)).fetchone()[0]

    # ------------------------------------------------------------------ send queue
    def get_pending(self) -> dict:
        with self.lock:
            data, version, updated = self.db.execute("SELECT data, version, updated FROM pending WHERE id = 1").fetchone()
        return {"data": json.loads(data), "version": version, "updated": updated}

    def set_pending(self, data: dict, expect_version: int | None = None) -> dict:
        """Replace the queue. With expect_version, refuse if someone else changed it meanwhile."""
        with self.lock:
            cur = self.db.execute("SELECT version FROM pending WHERE id = 1").fetchone()[0]
            if expect_version is not None and expect_version != cur:
                raise VersionConflict(cur)
            self.db.execute("UPDATE pending SET data = ?, version = ?, updated = ? WHERE id = 1",
                            (json.dumps(data), cur + 1, time.time()))
        return self.get_pending()


class VersionConflict(Exception):
    def __init__(self, current):
        super().__init__(f"queue changed elsewhere (now version {current})")
        self.current = current


def empty_pending() -> dict:
    return {"fans": {}, "software": {}, "global": None, "pairing": {}}
