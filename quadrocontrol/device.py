"""Thread-safe Quadro access: status reader thread, paced settings read-modify-write with backup + verify."""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Callable

from . import protocol as P

log = logging.getLogger(__name__)


class WriteError(Exception):
    pass


class QuadroDevice:
    def __init__(self, transport_factory: Callable, backup_dir: str, on_status: Callable[[dict], None],
                 keep_backups: int = 200, on_write: Callable | None = None):
        self.on_write = on_write or (lambda **kw: None)
        self.transport_factory = transport_factory
        self.backup_dir = backup_dir
        self.keep_backups = keep_backups
        self.on_status = on_status
        self.t = None
        self.connected = False
        self.error = None
        self.path = None
        self.kind = None
        self.io_lock = threading.RLock()
        self.last_op = 0.0
        self.settings_raw: bytes | None = None
        self.settings: dict | None = None
        self.writes = 0
        self.last_status_time = 0.0
        self._stop = threading.Event()
        self._thread = None
        os.makedirs(backup_dir, exist_ok=True)

    # ------------------------------------------------------------ lifecycle
    def start(self):
        self._thread = threading.Thread(target=self._run, name="quadro-reader", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        with self.io_lock:
            if self.t:
                self.t.close()

    def _connect(self):
        t = self.transport_factory()
        t.open()
        with self.io_lock:
            self.t = t
            self.path, self.kind = t.path, t.kind
            self.refresh_settings()
        self.connected, self.error = True, None

    def _run(self):
        while not self._stop.is_set():
            if not self.connected:
                try:
                    self._connect()
                except Exception as e:  # noqa: BLE001
                    self.error = f"{type(e).__name__}: {e}"
                    log.warning("connect failed: %s", self.error)
                    self._drop()
                    self._stop.wait(5)
                    continue
            try:
                raw = self.t.read_status(timeout=3.0)
                if raw is None:
                    if time.monotonic() - self.last_status_time > 10:
                        raise TimeoutError("no status report for 10 s")
                    continue
                st = P.decode_status(raw)
                self.last_status_time = time.monotonic()
                self.on_status(st)
            except Exception as e:  # noqa: BLE001
                self.error = f"{type(e).__name__}: {e}"
                log.warning("device error: %s", self.error)
                self._drop()
                self._stop.wait(2)

    def _drop(self):
        self.connected = False
        with self.io_lock:
            if self.t:
                try:
                    self.t.close()
                except Exception:  # noqa: BLE001
                    pass
            self.t = None

    # ------------------------------------------------------------ settings io
    def _pace(self):
        d = time.monotonic() - self.last_op
        if d < P.OP_DELAY:
            time.sleep(P.OP_DELAY - d)

    def _read_raw(self) -> bytes:
        self._pace()
        try:
            raw = self.t.get_feature(P.SETTINGS_REPORT_ID, P.SETTINGS_LEN)
        finally:
            self.last_op = time.monotonic()
        raw = raw[:P.SETTINGS_LEN]
        P.check_settings(raw)
        return raw

    def refresh_settings(self) -> dict:
        with self.io_lock:
            if not self.t:
                raise WriteError("device not connected")
            raw = self._read_raw()
            self.settings_raw, self.settings = raw, P.decode_settings(raw)
            return self.settings

    def _backup(self, raw: bytes, reason: str) -> str:
        name = time.strftime("settings-%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}-{reason}.bin"
        path = os.path.join(self.backup_dir, name)
        with open(path, "wb") as f:
            f.write(raw)
        files = sorted(x for x in os.listdir(self.backup_dir) if x.startswith("settings-") and x.endswith(".bin"))
        for old in files[:-self.keep_backups]:
            try:
                os.remove(os.path.join(self.backup_dir, old))
            except OSError:
                pass
        return path

    def modify(self, mutate: Callable[[bytearray], None], reason: str = "edit", backup: bool = True) -> dict:
        """Read current settings, apply `mutate`, write + commit, read back and verify."""
        with self.io_lock:
            if not self.t or not self.connected:
                raise WriteError("device not connected")
            cur = self._read_raw()
            new = bytearray(cur)
            mutate(new)
            P.seal_settings(new)
            changed = P.changed_offsets(cur, new)
            if not changed:
                self.settings_raw, self.settings = cur, P.decode_settings(cur)
                return self.settings
            backup_path = self._backup(cur, reason) if backup else None
            areas = P.describe_areas(changed)
            self._pace()
            try:
                self.t.set_feature(bytes(new))
                self.last_op = time.monotonic()
                self._pace()
                try:
                    self.t.set_feature(P.SAVE_REPORT)          # what the kernel driver does
                except OSError:
                    os.write(self.t.fd, P.SAVE_REPORT)          # aquasuite sends it as an output report
            except Exception as e:
                self.on_write(reason=reason, changed=len(changed), areas=areas,
                              backup=os.path.basename(backup_path) if backup_path else None, ok=False, error=str(e))
                raise
            finally:
                self.last_op = time.monotonic()
            self.writes += 1
            back = self._read_raw()
            bad = [o for o in changed if back[o] != new[o]]
            self.settings_raw, self.settings = back, P.decode_settings(back)
            err = f"device did not accept {len(bad)} changed byte(s), first at {bad[0]:#x}" if bad else None
            self.on_write(reason=reason, changed=len(changed), areas=areas,
                          backup=os.path.basename(backup_path) if backup_path else None, ok=not bad, error=err)
            if bad:
                raise WriteError(err)
            log.info("settings written (%s): %d bytes changed", reason, len(changed))
            return self.settings

    def restore(self, raw: bytes) -> dict:
        P.check_settings(raw)
        if self.settings_raw and raw[1:3] != self.settings_raw[1:3]:
            raise WriteError("backup structure id differs from this device's")

        def mut(buf):
            buf[:] = raw[:P.SETTINGS_LEN]
        return self.modify(mut, reason="restore")
