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
FLUSH_SECONDS = max(30, int(os.environ.get("HISTORY_FLUSH_SECONDS", 300)))   # buffered samples -> disk
PRUNE_SECONDS = 3600                                                            # deleting old rows: hourly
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
        self.buffer: list[list] = []   # samples not yet on disk; written in one transaction every FLUSH_SECONDS
        self._last_prune = 0
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        with self.lock:
            for stmt in SCHEMA:
                self.db.execute(stmt)
            self.db.execute("INSERT OR IGNORE INTO meta VALUES ('schema', ?)", (SCHEMA_VERSION,))
            self.db.execute("INSERT OR IGNORE INTO pending VALUES (1, ?, 0, ?)", (json.dumps(empty_pending()), time.time()))

    def close(self):
        try:
            self.maintain(prune=False)    # write whatever is still buffered
        finally:
            with self.lock:
                self.db.close()

    # ------------------------------------------------------------------ history
    def add_sample(self, ts: float, values: dict):
        """Buffer a sample in memory. Every commit costs at least one 4 KB page write, so samples are
        written in batches by maintain() instead of one transaction per 5 s sample."""
        row = [int(ts)] + [values.get(c) for c in COLS]
        with self.lock:
            self.buffer.append(row)
            del self.buffer[:-20000]     # bound memory (~28 h of samples) if the disk is unwritable for long

    def maintain(self, now: float | None = None, prune: bool | None = None):
        """One transaction: write buffered samples, roll finished buckets up into the coarser tiers,
        and (hourly, or when asked) drop rows past retention."""
        now = int(now or time.time())
        if prune is None:
            prune = now - self._last_prune >= PRUNE_SECONDS
        if prune:
            self._last_prune = now
        avg = ", ".join(f"AVG({c})" for c in COLS)
        with self.lock:
            rows, self.buffer = self.buffer, []
            try:
                self.db.execute("BEGIN")
                if rows:
                    self.db.executemany(f"INSERT OR REPLACE INTO samples VALUES ({','.join('?' * (len(COLS) + 1))})", rows)
                self._maintain_locked(now, avg, prune)
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                self.buffer = rows + self.buffer
                raise

    def _maintain_locked(self, now: int, avg: str, prune: bool):
        for table, bucket, keep, src in TIERS:      # roll up first (finest -> coarsest) ...
            if src:
                last = self.db.execute(f"SELECT MAX(ts) FROM {table}").fetchone()[0]
                start = (last + bucket) if last is not None else 0
                end = now - now % bucket  # only complete buckets
                if end > start:
                    self.db.execute(
                        f"INSERT OR REPLACE INTO {table} SELECT (ts / {bucket}) * {bucket}, {avg} FROM {src} "
                        f"WHERE ts >= ? AND ts < ? GROUP BY ts / {bucket}", (start, end))
        if not prune:
            return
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
        cols = ", ".join(f"AVG({c}), COUNT({c})" for c in series)
        with self.lock:
            rows = self.db.execute(
                f"SELECT ts / {step}, MAX(ts), {cols} FROM {table} WHERE ts >= ? GROUP BY ts / {step} ORDER BY 1",
                (start,)).fetchall()
            pending = [r for r in self.buffer if r[0] >= start] if table == "samples" else []
        # merge buffered samples (not yet on disk) into the same buckets, weighting by count
        buckets = {r[0]: [r[1]] + [[r[2 + 2 * k], r[3 + 2 * k]] for k in range(len(series))] for r in rows}
        idx = [COLS.index(s_) + 1 for s_ in series]
        for r in pending:
            b = buckets.setdefault(r[0] // step, [r[0]] + [[None, 0] for _ in series])
            b[0] = max(b[0], r[0])
            for k, i in enumerate(idx):
                v = r[i]
                if v is None:
                    continue
                a, n = b[k + 1]
                b[k + 1] = [v if n == 0 or a is None else (a * n + v) / (n + 1), n + 1]
        keys = sorted(buckets)
        return {"t": [buckets[k][0] for k in keys],
                "series": {s_: [None if buckets[k][j + 1][0] is None else round(buckets[k][j + 1][0], 2) for k in keys]
                           for j, s_ in enumerate(series)},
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
