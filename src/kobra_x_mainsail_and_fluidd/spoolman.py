"""Moonraker-compatible Spoolman component emulation.

Original Moonraker's ``[spoolman]`` component is a proxy between the web UI and
an external Spoolman server (its own HTTP/WebSocket API, normally on port 7912).
This module implements the same RPC surface used by Mainsail/Fluidd:

- ``server.spoolman.status``                 (GET)
- ``server.spoolman.post_spool_id``          (POST)
- ``server.spoolman.spool_id``               (GET)
- ``server.spoolman.proxy``                  (POST, ``use_v2_response``)

plus notifications ``notify_spoolman_status_changed`` /
``notify_active_spool_set`` and filament usage reporting
(``PUT /api/v1/spool/<id>/use``) based on the printer's ``supplies_usage``
counter (millimetres of filament used by the current print).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any

import aiohttp

log = logging.getLogger("kobra_x_mainsail_and_fluidd.spoolman")

DB_NAMESPACE = "moonraker"
ACTIVE_SPOOL_KEY = "spoolman.spool_id"
DEFAULT_SYNC_RATE = 5.0


class SpoolmanComponent:
    def __init__(self, server: Any, section: dict[str, str]):
        self.server = server
        self.bridge = server.bridge
        raw = str(section.get("server") or "").strip()
        m = re.match(r"(?i:(?P<scheme>https?)://)?(?P<host>.+)", raw)
        if m is None:
            raise ValueError(f"[spoolman] server: {raw!r}: invalid URL format")
        scheme = m["scheme"] or "http"
        host = m["host"].rstrip("/")
        self.api_url = f"{scheme}://{host}/api"
        try:
            sync = float(section.get("sync_rate") or DEFAULT_SYNC_RATE)
        except ValueError:
            sync = DEFAULT_SYNC_RATE
        self.sync_rate = max(1.0, sync)
        self.session: aiohttp.ClientSession | None = None
        self.connected = False
        self._running = False
        self._task: asyncio.Task | None = None
        self._last_check = 0.0
        self._last_flush = 0.0
        self._error_logged = False
        self.spool_id: int | None = self._load_active_spool()
        self.pending: dict[int, float] = {}
        self._tracked_job: str | None = None
        self._last_used_mm = 0.0

    # -- persistence ---------------------------------------------------
    def _load_active_spool(self) -> int | None:
        store = self.server.db.data.get(DB_NAMESPACE) or {}
        value = store.get(ACTIVE_SPOOL_KEY)
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _save_active_spool(self) -> None:
        store = self.server.db.data.setdefault(DB_NAMESPACE, {})
        store[ACTIVE_SPOOL_KEY] = self.spool_id
        self.server.db.save()

    # -- lifecycle -----------------------------------------------------
    async def start(self) -> None:
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        self._running = True
        self._last_check = 0.0
        self._last_flush = time.time()
        self._task = asyncio.create_task(
            self._loop(), name=f"spoolman-{self.bridge.config.id}"
        )

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
        if self.session is not None:
            await self.session.close()
            self.session = None

    async def _loop(self) -> None:
        while self._running:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.debug("[%s] Spoolman loop error: %s", self.bridge.config.id, e)
            await asyncio.sleep(1.0)

    async def _tick(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self._track_usage()
        check_every = min(self.sync_rate, 5.0)
        if self._last_check == 0.0 or now - self._last_check >= check_every:
            await self._check_connection(now)
        if self.connected and now - self._last_flush >= self.sync_rate:
            await self.flush_pending(now)

    # -- connection state ----------------------------------------------
    def _set_connected(self, value: bool) -> None:
        if value == self.connected:
            return
        self.connected = value
        if value:
            log.info(
                "[%s] Spoolman connected: %s",
                self.bridge.config.id,
                self.api_url,
            )
        else:
            log.warning(
                "[%s] Spoolman unavailable: %s",
                self.bridge.config.id,
                self.api_url,
            )
        self.server.emit_notification(
            "notify_spoolman_status_changed", {"spoolman_connected": value}
        )

    async def _check_connection(self, now: float | None = None) -> None:
        self._last_check = time.time() if now is None else now
        if self.session is None:
            return
        reachable = False
        for path in ("/v1/info", "/v1/spool?limit=1"):
            try:
                async with self.session.get(
                    f"{self.api_url}{path}",
                    timeout=aiohttp.ClientTimeout(total=3),
                ) as r:
                    await r.read()
                    if r.status == 200:
                        reachable = True
                        break
                    if r.status != 404:
                        # Reachable server, just an error/auth response.
                        reachable = r.status < 500
                        break
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                continue
        self._set_connected(reachable)

    # -- active spool --------------------------------------------------
    def set_active_spool(self, value: Any) -> dict[str, Any]:
        if value is None or value == "":
            spool_id: int | None = None
        else:
            if isinstance(value, bool):
                raise ValueError("spool_id must be an integer")
            try:
                spool_id = int(value)
            except (TypeError, ValueError) as e:
                raise ValueError("spool_id must be an integer") from e
            if spool_id <= 0:
                spool_id = None
        if spool_id == self.spool_id:
            return {"spool_id": self.spool_id}
        self.spool_id = spool_id
        self._save_active_spool()
        # Do not charge the new spool for filament already used by this print.
        job = self.bridge.jobs.active_job()
        if job:
            self._tracked_job = str(job.get("job_id"))
            self._last_used_mm = float(job.get("filament_used") or 0.0)
        else:
            self._tracked_job = None
            self._last_used_mm = 0.0
        log.info("[%s] active Spoolman spool set to %s", self.bridge.config.id, spool_id)
        self.server.emit_notification(
            "notify_active_spool_set", {"spool_id": spool_id}
        )
        return {"spool_id": self.spool_id}

    # -- usage tracking ------------------------------------------------
    def _track_usage(self) -> None:
        if self.spool_id is None:
            return
        state = self.bridge.s.print_state
        job = self.bridge.jobs.active_job()
        if state not in ("printing", "paused") or not job:
            self._tracked_job = None
            return
        job_id = str(job.get("job_id"))
        current = float(job.get("filament_used") or 0.0)
        if job_id != self._tracked_job:
            self._tracked_job = job_id
            self._last_used_mm = current
            return
        delta = current - self._last_used_mm
        if delta > 0:
            self.pending[self.spool_id] = self.pending.get(self.spool_id, 0.0) + delta
            self._last_used_mm = current

    async def flush_pending(self, now: float | None = None) -> None:
        self._last_flush = time.time() if now is None else now
        if not self.connected or not self.pending or self.session is None:
            return
        for sid in list(self.pending):
            used = self.pending.get(sid, 0.0)
            if used <= 0:
                self.pending.pop(sid, None)
                continue
            try:
                async with self.session.put(
                    f"{self.api_url}/v1/spool/{sid}/use",
                    json={"use_length": round(used, 3)},
                ) as r:
                    await r.read()
                    if r.status == 404:
                        self.pending.pop(sid, None)
                        if sid == self.spool_id:
                            self.set_active_spool(None)
                        continue
                    if r.status >= 400:
                        if not self._error_logged:
                            self._error_logged = True
                            log.warning(
                                "[%s] Spoolman usage update failed: HTTP %d",
                                self.bridge.config.id,
                                r.status,
                            )
                        continue
                self.pending.pop(sid, None)
                self._error_logged = False
                log.debug(
                    "[%s] Spoolman: reported %.1f mm used from spool %d",
                    self.bridge.config.id,
                    used,
                    sid,
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self._set_connected(False)
                if not self._error_logged:
                    self._error_logged = True
                    log.warning(
                        "[%s] Spoolman usage update failed: %s",
                        self.bridge.config.id,
                        e,
                    )
                break

    # -- RPC surface ---------------------------------------------------
    def status(self) -> dict[str, Any]:
        return {
            "spoolman_connected": self.connected,
            "pending_reports": [
                {"spool_id": sid, "filament_used": round(used, 3)}
                for sid, used in sorted(self.pending.items())
            ],
            "spool_id": self.spool_id,
        }

    async def proxy(self, params: dict[str, Any]) -> Any:
        from .moonraker import RpcError

        method = str(params.get("request_method") or "GET").upper()
        if method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            raise RpcError(400, f"Invalid HTTP method: {method}")
        path = str(params.get("path") or "")
        if len(path) < 4 or not path.startswith("/v1/"):
            raise RpcError(400, "Invalid path, must start with the API version, e.g. /v1")
        body = params.get("body")
        if body is not None and method == "GET":
            raise RpcError(400, "GET requests cannot have a body")
        use_v2_response = bool(params.get("use_v2_response", False))
        url = f"{self.api_url}{path}"
        query = params.get("query")
        if query:
            q = str(query).lstrip("?")
            if q:
                url = f"{url}?{q}"
        if not self.connected:
            await self._check_connection()
        if not self.connected or self.session is None:
            if not use_v2_response:
                raise RpcError(503, "Spoolman server not available")
            return {
                "response": None,
                "error": {
                    "status_code": 503,
                    "message": "Spoolman server not available",
                },
            }
        try:
            kwargs: dict[str, Any] = {}
            if body is not None and method != "GET":
                kwargs["json"] = body
            async with self.session.request(method, url, **kwargs) as r:
                status = r.status
                headers = dict(r.headers)
                text = await r.text()
            data: Any = {}
            if text:
                try:
                    data = json.loads(text)
                except json.JSONDecodeError:
                    data = text
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self._set_connected(False)
            if not use_v2_response:
                raise RpcError(503, f"Spoolman server not available: {e}") from e
            return {
                "response": None,
                "error": {
                    "status_code": 503,
                    "message": f"Spoolman server not available: {e}",
                },
            }
        if status >= 400:
            message = ""
            if isinstance(data, dict):
                message = str(data.get("message") or data.get("detail") or "")
            if not message:
                message = text[:300] or f"Spoolman HTTP error {status}"
            if not use_v2_response:
                raise RpcError(status if 400 <= status < 600 else 502, message)
            return {
                "response": None,
                "error": {"status_code": status, "message": message},
            }
        if use_v2_response:
            return {
                "response": data,
                "response_headers": headers,
                "error": None,
            }
        return data
