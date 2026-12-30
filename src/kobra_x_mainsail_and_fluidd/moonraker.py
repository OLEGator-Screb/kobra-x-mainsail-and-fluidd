"""Moonraker-compatible HTTP + WebSocket server for a single printer.

Each printer gets its own port (7125, 7126, ...). The server exposes the subset
of the Moonraker API used by Mainsail and Fluidd, plus the static UI itself.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from aiohttp import WSMsgType, web

from . import __version__, camera
from .gcode import GcodeError, is_allowed_filename, sanitize_relpath
from .printer import (
    REMOTE_VIRTUAL_DIR,
    BridgeError,
    BridgeOfflineError,
    PrinterBridge,
    local_ip_for,
)
from .config import moonraker_conf_path, telegram_conf_path, ui_dir
from .moonraker_conf import ensure_moonraker_conf, load_moonraker_conf
from .spoolman import SpoolmanComponent
from .telegram_bot import TelegramBot
from .ui_install import UI_SOURCES

log = logging.getLogger("kobra_x_mainsail_and_fluidd.moonraker")

# Delay before a host reboot/shutdown command runs, so the JSON-RPC reply reaches
# Mainsail/Fluidd (and the Telegram bot) before the host goes down.
HOST_POWER_DELAY = 0.5


def _host_power_command(action: str) -> list[str] | None:
    """Return the host reboot/poweroff command, or None if unavailable."""
    systemctl = shutil.which("systemctl")
    if systemctl:
        return [systemctl, "reboot" if action == "reboot" else "poweroff"]
    shutdown = shutil.which("shutdown")
    if shutdown:
        return [shutdown, "-r" if action == "reboot" else "-h", "now"]
    return None


def _run_host_power(action: str) -> None:
    """Run the host reboot/poweroff command (blocking helper)."""
    cmd = _host_power_command(action)
    if cmd is None:
        log.warning("Host %s requested but no systemctl/shutdown command was found", action)
        return
    subprocess.run(cmd, check=False, timeout=30)

SAFE_SPECIAL_NAMESPACES = {
    "mainsail",
    "fluidd",
    "lane_data",
    "obico",
    "AFC",
    "afc-install",
    "happy_hare",
    "maintenance",
    "history_notes",
    "announcements",
}


def _is_browser_ua(ua: str) -> bool:
    """True when a request comes from a web browser (Mainsail/Fluidd UI)."""
    low = (ua or "").lower()
    return any(tag in low for tag in ("mozilla", "chrome", "firefox", "safari", "edg/"))


class RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class MoonrakerDatabase:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.data = {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}
        except Exception:  # noqa: BLE001
            self.data = {}

    def save(self) -> None:
        fd, tmp = tempfile.mkstemp(prefix=".db-", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.data, f)
            os.replace(tmp, self.path)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass


class MoonrakerServer:
    def __init__(
        self,
        bridge: PrinterBridge,
        port: int,
        ui_root: Path | None,
        data_dir: Path,
        host: str = "0.0.0.0",
    ):
        self.bridge = bridge
        self.port = port
        self.host = host
        self.ui_root = ui_root
        self.data_dir = data_dir
        self.db = MoonrakerDatabase(data_dir / f"db-{bridge.config.id}.json")
        self.clients: set[web.WebSocketResponse] = set()
        self._push_event: asyncio.Event | None = None
        self._push_task: asyncio.Task | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._extra_runners: list[web.AppRunner] = []
        self._connection_counter = 0
        self._oneshot_tokens: dict[str, float] = {}
        self._job_queue: list[dict[str, Any]] = []
        self._started = time.time()
        self._gcode_store: deque[dict[str, Any]] = deque(maxlen=500)
        self._bg_tasks: set[asyncio.Task] = set()
        bridge.on_gcode_response = self.emit_gcode_response
        bridge.on_files_changed = self.notify_files_changed
        bridge.on_klippy_restart = self.schedule_klippy_restart
        # Emulated Moonraker components configured in per-printer moonraker.conf.
        self._conf_path = moonraker_conf_path(bridge.config.id)
        # Optional upstream moonraker-telegram-bot config, editable from the web UI.
        self._telegram_conf_path = telegram_conf_path(bridge.config.id)
        try:
            ensure_moonraker_conf(self._conf_path)
        except OSError as e:
            log.warning("[%s] cannot create %s: %s", bridge.config.id, self._conf_path, e)
        self._conf: dict[str, dict[str, str]] = {}
        self.spoolman: SpoolmanComponent | None = None
        self.telegram: TelegramBot | None = None
        self._load_components()

    def _load_components(self) -> None:
        """Read moonraker.conf and instantiate the emulated components."""
        self._conf = load_moonraker_conf(self._conf_path)
        self.spoolman = None
        spoolman_conf = self._conf.get("spoolman") or {}
        if str(spoolman_conf.get("server") or "").strip():
            try:
                self.spoolman = SpoolmanComponent(self, spoolman_conf)
                log.info(
                    "[%s] Spoolman component enabled (%s)",
                    self.bridge.config.id,
                    self.spoolman.api_url,
                )
            except Exception as e:  # noqa: BLE001
                log.warning("[%s] invalid [spoolman] config: %s", self.bridge.config.id, e)
        self.telegram = None
        telegram_conf = self._conf.get("telegram") or {}
        if (
            str(telegram_conf.get("token") or "").strip()
            and str(telegram_conf.get("chat_id") or telegram_conf.get("chat_ids") or "").strip()
        ):
            try:
                self.telegram = TelegramBot(self, telegram_conf)
            except Exception as e:  # noqa: BLE001
                log.warning("[%s] invalid [telegram] config: %s", self.bridge.config.id, e)

    async def reload_components(self) -> None:
        """Apply moonraker.conf changes without restarting the bridge process."""
        if self.telegram is not None:
            await self.telegram.stop()
            self.telegram = None
        if self.spoolman is not None:
            await self.spoolman.stop()
            self.spoolman = None
        self._load_components()
        if self.spoolman is not None:
            await self.spoolman.start()
        if self.telegram is not None:
            await self.telegram.start()

    def extra_components(self) -> list[str]:
        comps: list[str] = []
        if self.spoolman is not None:
            comps.append("spoolman")
        return comps

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def _pinned_ui_for_port(self, port: int) -> str | None:
        """UI pinned to a port via ``printer.ui_ports`` (if any)."""
        ui_ports = getattr(self.bridge.config, "ui_ports", None) or {}
        for ui, raw in ui_ports.items():
            try:
                if int(raw) == int(port) and ui in UI_SOURCES:
                    return str(ui)
            except (TypeError, ValueError):
                continue
        return None

    async def start(self) -> None:
        self._push_event = asyncio.Event()
        self.bridge.on_state_changed = self.schedule_push
        primary_ui = self._pinned_ui_for_port(self.port)
        app = self.make_app(ui=primary_ui)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port)
        await self._site.start()
        await self._start_extra_ui_sites()
        self._push_task = asyncio.create_task(self._push_loop(), name=f"push-{self.bridge.config.id}")
        if self.spoolman is not None:
            await self.spoolman.start()
        if self.telegram is not None:
            await self.telegram.start()
        shown_ui = primary_ui or (self.ui_root if self.ui_root else "not installed")
        log.info(
            "Moonraker for %s listening on http://%s:%d (UI: %s)",
            self.bridge.config.name,
            self.host,
            self.port,
            shown_ui,
        )

    async def _start_extra_ui_sites(self) -> None:
        """Serve each UI configured with its own port in ``printer.ui_ports``."""
        ui_ports = getattr(self.bridge.config, "ui_ports", None) or {}
        seen: set[int] = {int(self.port)}
        for ui, raw in ui_ports.items():
            try:
                port = int(raw)
            except (TypeError, ValueError):
                continue
            if port in seen:
                continue
            seen.add(port)
            if ui not in UI_SOURCES:
                log.warning("[%s] unknown UI '%s' in ui_ports; ignoring", self.bridge.config.id, ui)
                continue
            if not (ui_dir() / ui / "index.html").is_file():
                log.warning(
                    "[%s] %s is not installed; port %d not started for it",
                    self.bridge.config.id,
                    ui,
                    port,
                )
                continue
            runner = web.AppRunner(self.make_app(ui=ui), access_log=None)
            try:
                await runner.setup()
                site = web.TCPSite(runner, self.host, port)
                await site.start()
            except OSError as e:
                log.error(
                    "[%s] cannot listen on port %d for %s UI: %s",
                    self.bridge.config.id,
                    port,
                    ui,
                    e,
                )
                await runner.cleanup()
                continue
            self._extra_runners.append(runner)
            log.info(
                "Moonraker for %s: %s UI on http://%s:%d",
                self.bridge.config.name,
                UI_SOURCES[ui]["title"],
                self.host,
                port,
            )

    async def stop(self) -> None:
        if self.telegram is not None:
            await self.telegram.stop()
        if self.spoolman is not None:
            await self.spoolman.stop()
        if self._push_task:
            self._push_task.cancel()
            try:
                await self._push_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        for ws in list(self.clients):
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass
        self.clients.clear()
        for extra in self._extra_runners:
            try:
                await extra.cleanup()
            except Exception:  # noqa: BLE001
                pass
        self._extra_runners.clear()
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    # ------------------------------------------------------------------
    # State push
    # ------------------------------------------------------------------
    def emit_gcode_response(self, text: str) -> None:
        """Queue and broadcast a Klipper-style gcode response line.

        Mainsail and Fluidd derive their native dialog from
        ``// action:prompt_*`` lines delivered as ``notify_gcode_response``.
        """
        text = str(text)
        self._gcode_store.append({"message": text, "type": "response", "time": time.time()})
        if not self.clients:
            return
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "notify_gcode_response",
                "params": [text],
            },
            separators=(",", ":"),
        )
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        for ws in list(self.clients):
            if ws.closed:
                self.clients.discard(ws)
                continue
            task = loop.create_task(ws.send_str(payload))
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

    def emit_notification(self, method: str, payload: Any | None = None) -> None:
        """Broadcast a Moonraker JSON-RPC notification to connected clients."""
        if not self.clients:
            return
        params = [] if payload is None else [payload]
        data = json.dumps(
            {"jsonrpc": "2.0", "method": method, "params": params},
            separators=(",", ":"),
        )
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        for ws in list(self.clients):
            if ws.closed:
                self.clients.discard(ws)
                continue
            task = loop.create_task(ws.send_str(data))
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

    def notify_files_changed(self) -> None:
        """Tell clients to reload the gcodes tree (printer files appeared)."""
        self.emit_notification(
            "notify_filelist_changed",
            {
                "action": "root_update",
                "item": {
                    "root": "gcodes",
                    "path": "gcodes",
                    "modified": time.time(),
                    "size": 0,
                    "permissions": "rw",
                },
            },
        )

    def schedule_klippy_restart(self, firmware: bool = False) -> None:
        """Emulate a Klipper / firmware restart cycle for Mainsail/Fluidd and bots."""
        async def _restart() -> None:
            self.emit_notification("notify_klippy_disconnected")
            await asyncio.sleep(0.5)
            bridge = self.bridge
            log.info(
                "[%s] %s restart: refreshing limits and printer state",
                bridge.config.id,
                "firmware" if firmware else "klipper",
            )
            bridge._reload_limits(force=True)
            if not bridge.client.connected:
                try:
                    await bridge.client.connect()
                except Exception as e:  # noqa: BLE001
                    log.warning("[%s] reconnect after restart failed: %s", bridge.config.id, e)
            self.emit_notification("notify_klippy_ready")
            bridge._notify()
            self.schedule_push()

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(_restart())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def schedule_host_power(self, action: str) -> None:
        """Schedule host reboot/poweroff after the JSON-RPC reply is sent."""
        if _host_power_command(action) is None:
            raise RpcError(400, "Host reboot/shutdown is not available on this system")

        async def _power() -> None:
            await asyncio.sleep(HOST_POWER_DELAY)
            try:
                await asyncio.to_thread(_run_host_power, action)
            except Exception as e:  # noqa: BLE001
                log.warning("[%s] host %s failed: %s", self.bridge.config.id, action, e)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(_power())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def schedule_push(self) -> None:
        if self._push_event is not None and self.clients:
            self._push_event.set()

    async def _push_loop(self) -> None:
        assert self._push_event is not None
        while True:
            await self._push_event.wait()
            self._push_event.clear()
            await asyncio.sleep(0.15)
            self._push_event.clear()
            await self._broadcast_status()

    async def _broadcast_status(self) -> None:
        if not self.clients:
            return
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "notify_status_update",
                "params": [self.bridge.live_objects(), time.time()],
            },
            separators=(",", ":"),
        )
        for ws in list(self.clients):
            try:
                if ws.closed:
                    self.clients.discard(ws)
                    continue
                await ws.send_str(payload)
            except Exception:  # noqa: BLE001
                self.clients.discard(ws)

    # ------------------------------------------------------------------
    # Database helpers
    # ------------------------------------------------------------------
    def db_namespaces(self) -> list[str]:
        names = set(self.db.data.keys()) | SAFE_SPECIAL_NAMESPACES
        return sorted(names)

    def db_get(self, namespace: str, key: str | None) -> Any:
        if namespace == "lane_data":
            return self.bridge.lane_data()
        if namespace in ("AFC", "afc-install", "happy_hare"):
            return None
        if namespace == "obico":
            if key:
                return self.db.data.get("obico", {}).get(key)
            return self.db.data.get("obico", {})
        if namespace in self.db.data:
            store = self.db.data[namespace]
            if key:
                return store.get(key)
            return dict(store)
        if namespace in SAFE_SPECIAL_NAMESPACES:
            return {} if not key else None
        raise RpcError(404, f"Namespace '{namespace}' not found")

    def db_post(self, namespace: str, key: str, value: Any) -> Any:
        if namespace == "lane_data":
            return value
        store = self.db.data.setdefault(namespace, {})
        if key:
            store[key] = value
        elif isinstance(value, dict):
            store.update(value)
        self.db.save()
        return value

    def db_delete(self, namespace: str, key: str | None) -> dict[str, Any]:
        store = self.db.data.get(namespace)
        if store is None:
            raise RpcError(404, f"Namespace '{namespace}' not found")
        if key:
            if key not in store:
                raise RpcError(404, f"Key '{key}' not found in namespace '{namespace}'")
            del store[key]
        else:
            self.db.data.pop(namespace, None)
        self.db.save()
        return {}

    # ------------------------------------------------------------------
    # Common helpers
    # ------------------------------------------------------------------
    def _base_url(self, request: web.Request | None = None) -> str:
        # Always use the local interface that routes to the printer so the
        # printer can fetch /serve/<file> URLs.
        return f"http://{local_ip_for(self.bridge.config.ip)}:{self.port}"

    def _browser_base_url(self, request: web.Request | None = None) -> str:
        # Webcam URLs must share the origin the browser used to load the UI,
        # otherwise Mainsail's fetch-based stream worker hits CORS.
        if request is not None:
            host = request.headers.get("Host", "").strip()
            if host:
                proto = request.headers.get("X-Forwarded-Proto", "").strip()
                if proto not in ("http", "https"):
                    proto = request.scheme if request.scheme in ("http", "https") else "http"
                return f"{proto}://{host}"
        return f"http://{local_ip_for(self.bridge.config.ip)}:{self.port}"

    def _db_file_path(self) -> str:
        return str(self.db.path)

    def _filter_objects(self, requested: Any) -> dict[str, Any]:
        all_objects = self.bridge.printer_objects()
        if not requested:
            return all_objects
        if isinstance(requested, dict):
            keys = list(requested.keys())
        elif isinstance(requested, (list, tuple)):
            keys = [str(k) for k in requested]
        elif isinstance(requested, str):
            keys = [s.strip() for s in requested.split(",") if s.strip()]
        else:
            keys = []
        if not keys:
            return all_objects
        out: dict[str, Any] = {}
        for key in keys:
            if key in all_objects:
                out[key] = all_objects[key]
        return out

    def _extract_object_keys(self, params: dict[str, Any]) -> Any:
        objs = params.get("objects")
        if objs is not None:
            return objs
        if params:
            return params
        return None

    def _base_status(self, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        out = {
            "klippy_connected": True,
            "klippy_state": "ready",
            "files": self.bridge.gcode.list("gcodes"),
            "job_totals": self.bridge.jobs.totals(),
        }
        if extra:
            out.update(extra)
        return out

    # ------------------------------------------------------------------
    # RPC dispatch (WebSocket + shared with HTTP)
    # ------------------------------------------------------------------
    async def dispatch_rpc(
        self,
        method: str,
        params: dict[str, Any],
        base_url: str | None = None,
        interactive: bool = False,
    ) -> Any:
        b = self.bridge
        if method in ("server.info", "server_info"):
            return b.server_info(len(self.clients), self.extra_components())
        if method in ("server.connection.identify",):
            self._connection_counter += 1
            return {"connection_id": self._connection_counter, "client_name": params.get("client_name", "")}
        if method == "server.config":
            return b.server_config()
        if method == "printer.info":
            return b.printer_info()
        if method in ("machine.system_info",):
            return b.system_info()
        if method == "printer.objects.list":
            return {"objects": list(b.printer_objects().keys())}
        if method in ("printer.objects.query", "printer.objects.get"):
            requested = self._extract_object_keys(params)
            return {"status": self._filter_objects(requested), "eventtime": time.time()}
        if method == "printer.objects.subscribe":
            requested = self._extract_object_keys(params)
            return {"status": self._filter_objects(requested), "eventtime": time.time()}
        if method in ("printer.gcode.script",):
            script = str(params.get("script", ""))
            try:
                return await b.exec_gcode(script)
            except BridgeError as e:
                raise RpcError(400, str(e)) from e
        if method in ("printer.gcode.help",):
            return {}
        if method == "printer.print.start":
            filename = str(params.get("filename") or b.s.file_ready or "").strip()
            if not filename:
                raise RpcError(400, "No filename provided")
            options = params.get("options")
            if not isinstance(options, dict):
                top = {
                    k: params[k]
                    for k in (
                        "auto_leveling",
                        "vibration_compensation",
                        "flow_calibration",
                        "timelapse",
                        "ai_detection",
                    )
                    if k in params
                }
                options = top or None
            if interactive and options is None and b.print_options.mode == "menu":
                try:
                    await b.open_print_prompt(filename, self._base_url())
                except GcodeError as e:
                    raise RpcError(404, str(e)) from e
                return "ok"
            try:
                await b.start_print(filename, self._base_url(), options=options)
            except GcodeError as e:
                raise RpcError(404, str(e)) from e
            except BridgeError as e:
                raise RpcError(400, str(e)) from e
            return "ok"
        if method == "printer.print.pause":
            try:
                await b.pause()
            except BridgeError as e:
                raise RpcError(400, str(e)) from e
            return "ok"
        if method == "printer.print.resume":
            try:
                await b.resume()
            except BridgeError as e:
                raise RpcError(400, str(e)) from e
            return "ok"
        if method == "printer.print.cancel":
            try:
                await b.cancel()
            except BridgeError as e:
                raise RpcError(400, str(e)) from e
            return "ok"
        if method == "printer.emergency_stop":
            try:
                await b.emergency_stop()
            except BridgeError as e:
                raise RpcError(400, str(e)) from e
            return "ok"
        if method in ("printer.restart", "printer.firmware_restart"):
            self.schedule_klippy_restart(firmware=method == "printer.firmware_restart")
            return "ok"
        if method == "printer.query_endstops.status":
            return {"x": "open", "y": "open", "z": "open"}
        if method == "server.files.list":
            root = str(params.get("root") or "gcodes")
            files = (
                self._config_list_entries()
                if root == "config"
                else b.gcode.list(root)
            )
            if root == "gcodes" and b.s.connected:
                entries = await b.remote_list("") or []
                for entry in entries:
                    if entry.get("is_dir"):
                        continue
                    files.append(
                        {
                            "path": f"{REMOTE_VIRTUAL_DIR}/{entry['filename']}",
                            "size": entry.get("size", 0),
                            "modified": entry.get("modified", 0.0),
                            "permissions": "rw",
                        }
                    )
            return files
        if method == "server.files.roots":
            st = shutil.disk_usage(str(b.gcode.root))
            cfg_dir = b._printer_cfg_path.parent
            try:
                cst = shutil.disk_usage(str(cfg_dir if cfg_dir.exists() else self.data_dir))
                cfg_capacity, cfg_used = cst.total, cst.used
            except OSError:
                cfg_capacity, cfg_used = 0, 0
            return [
                {
                    "name": "gcodes",
                    "permissions": "rw",
                    "path": str(b.gcode.root),
                    "capacity": st.total,
                    "used": st.used,
                },
                {
                    "name": "config",
                    "permissions": "rw",
                    "path": str(cfg_dir),
                    "capacity": cfg_capacity,
                    "used": cfg_used,
                },
            ]
        if method == "server.files.metadata" or method == "server.files.metascan":
            name = str(params.get("filename") or "")
            if not name:
                raise RpcError(400, "filename required")
            if b._remote_rel(name) is not None and not b.gcode.exists(name):
                try:
                    return await b.remote_metadata(name)
                except GcodeError as e:
                    raise RpcError(404, str(e)) from e
            try:
                return b.file_metadata(name)
            except GcodeError:
                return b.synthetic_file_metadata(name)
        if method == "server.files.get_directory":
            return await self._files_get_directory(params)
        if method == "server.files.delete_file":
            path = str(params.get("path") or "")
            if b._remote_rel(path) is not None and not b.gcode.exists(path):
                try:
                    await b.remote_delete(path)
                except GcodeError as e:
                    raise RpcError(404, str(e)) from e
                except BridgeError as e:
                    raise RpcError(400, str(e)) from e
                return {"item": {"path": path, "root": "gcodes"}, "action": "delete_file"}
            try:
                b.gcode.delete(path)
            except GcodeError as e:
                raise RpcError(404, str(e)) from e
            return {"item": {"path": path, "root": "gcodes"}, "action": "delete_file"}
        if method == "server.files.post_directory":
            path = sanitize_relpath(str(params.get("path") or ""))
            (b.gcode.root / path).mkdir(parents=True, exist_ok=True)
            return {"item": {"path": path, "root": "gcodes"}, "action": "create_dir"}
        if method == "server.files.delete_directory":
            path = sanitize_relpath(str(params.get("path") or ""))
            target = b.gcode.path_for(path)
            if target.is_dir():
                shutil.rmtree(target)
            return {"item": {"path": path, "root": "gcodes"}, "action": "delete_dir"}
        if method == "server.files.move":
            src = sanitize_relpath(str(params.get("source") or ""))
            dst = sanitize_relpath(str(params.get("dest") or ""))
            src_p, dst_p = b.gcode.path_for(src), b.gcode.path_for(dst)
            if not src_p.is_file():
                raise RpcError(404, "Source file not found")
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src_p), str(dst_p))
            return {"item": {"path": dst, "root": "gcodes"}, "action": "move_file"}
        if method == "server.files.copy":
            src = sanitize_relpath(str(params.get("source") or ""))
            dst = sanitize_relpath(str(params.get("dest") or ""))
            src_p, dst_p = b.gcode.path_for(src), b.gcode.path_for(dst)
            if not src_p.is_file():
                raise RpcError(404, "Source file not found")
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_p, dst_p)
            return {"item": {"path": dst, "root": "gcodes"}, "action": "copy_file"}
        if method == "server.files.zip":
            raise RpcError(400, "ZIP creation is not supported by Kobra X Mainsail and Fluidd")
        if method == "server.files.thumbnails":
            name = str(params.get("filename") or "")
            data = b.file_thumbnail(name) if name else None
            if not data:
                raise RpcError(404, "Thumbnail not found")
            import base64

            return base64.b64encode(data).decode("ascii")
        if method == "server.history.list":
            limit = int(params.get("limit") or 50)
            return b.jobs.list(limit)
        if method == "server.history.totals":
            return {"job_totals": b.jobs.totals()}
        if method == "server.history.reset_totals":
            return {"job_totals": b.jobs.totals()}
        if method == "server.history.delete_job":
            ids = params.get("job_ids") or []
            if params.get("all"):
                b.jobs.jobs.clear()
            else:
                wanted = {str(i) for i in ids}
                b.jobs.jobs[:] = [j for j in b.jobs.jobs if str(j.get("job_id")) not in wanted]
            b.jobs._save()
            return {"removed": len(ids) if not params.get("all") else 0}
        if method == "server.job_queue.status":
            return self._job_queue_status()
        if method == "server.job_queue.post_job":
         
            files = [str(f) for f in (params.get("filenames") or [])]
            for f in files:
                self._job_queue.append(
                    {"filename": f, "job_id": f"q{len(self._job_queue) + 1}", "time_added": time.time()}
                )
            return self._job_queue_status()
        if method == "server.job_queue.delete_job":
            if params.get("all"):
                self._job_queue.clear()
            else:
                ids = {str(i) for i in (params.get("job_ids") or [])}
                self._job_queue[:] = [j for j in self._job_queue if str(j["job_id"]) not in ids]
            return self._job_queue_status()
        if method == "server.job_queue.start":
            if self._job_queue:
                nxt = self._job_queue.pop(0)
                try:
                    await b.start_print(str(nxt["filename"]), self._base_url())
                except Exception as e:  # noqa: BLE001
                    log.warning("queued start failed: %s", e)
            return self._job_queue_status()
        if method == "server.job_queue.pause":
            return self._job_queue_status()
        if method == "server.webcams.list":
            return b.webcams(base_url or self._base_url())
        if method == "server.webcams.post_item":
            return params
        if method == "server.webcams.delete_item":
            return {}
        if method == "server.database.get_item":
            ns = str(params.get("namespace") or "")
            key = params.get("key")
            value = self.db_get(ns, str(key) if key else None)
            return {"namespace": ns, "key": key or "", "value": value}
        if method == "server.database.post_item":
            ns = str(params.get("namespace") or "")
            key = str(params.get("key") or "")
            value = params.get("value")
            self.db_post(ns, key, value)
            return value
        if method == "server.database.delete_item":
            self.db_delete(str(params.get("namespace") or ""), params.get("key"))
            return {}
        if method == "server.database.list":
            return {"namespaces": self.db_namespaces()}
        if method == "server.database.compact":
            return {}
        if method == "server.database.post_backup":
            return {"backup_path": str(self.db.path)}
        if method in ("server.database.delete_backup", "server.database.restore"):
            return {}
        if method == "server.announcements.list":
            return {"entries": [], "feeds": []}
        if method == "server.announcements.dismiss":
            return {}
        if method == "server.temperature_store":
            return b.temperature_store()
        if method == "server.gcode_store":
            return {"gcode_store": list(self._gcode_store)}
        if method == "server.sensors.list":
            return {"sensors": {}}
        if method == "server.analysis.status":
            return {"status": "idle"}
        if method == "server.restart":
            await self.reload_components()
            return "ok"
        if method == "server.extension.list":
            return {"extensions": []}
        if method == "server.extensions.list":
            return {"extensions": []}
        if method in ("server.logs.rollover",):
            return {}
        if method == "machine.update.status":
            return self._update_status()
        if method == "machine.update.refresh":
            return self._update_status()
        if method in (
            "machine.update.client",
            "machine.update.klipper",
            "machine.update.moonraker",
            "machine.update.system",
            "machine.update.full",
            "machine.update.recover",
        ):
            raise RpcError(400, "Updates are managed on the Kobra X Mainsail and Fluidd host, not via Moonraker")
        if method in ("machine.services.restart", "machine.services.start", "machine.services.stop"):
            service = str(params.get("service") or "").strip().lower()
            if method == "machine.services.restart":
                if service in ("klipper", "klippy"):
                    self.schedule_klippy_restart()
                elif service == "moonraker":
                    await self.reload_components()
            return "ok"
        if method in ("machine.reboot", "machine.shutdown"):
            action = "reboot" if method == "machine.reboot" else "poweroff"
            self.schedule_host_power(action)
            return "ok"
        if method == "machine.proc_stats":
            now = time.time()
            return {
                "throttled_state": {"flags": []},
                "cpu_temp": 45.0,
                "system_uptime": max(1.0, now - self._started),
                "system_cpu_usage": 0.05,
                "network": {
                    "lo": {"rx_bytes": 0, "tx_bytes": 0},
                    "eth0": {"rx_bytes": 0, "tx_bytes": 0},
                },
                "moonraker_stats": [
                    {
                        "time": now,
                        "cpu_usage": 0.02,
                        "memory": 64 * 1024 * 1024,
                        "mem_available": 512 * 1024 * 1024,
                        "websocket_connections": len(self.clients),
                    }
                ],
            }
        if method in ("machine.peripherals.usb", "machine.peripherals.serial", "machine.peripherals.video", "machine.peripherals.canbus"):
            return {}
        if method in ("machine.device_power.devices",):
            return {"devices": []}
        if method in ("machine.device_power.status",):
            return {}
        if method in ("machine.timelapse.get_settings", "machine.timelapse.lastframeinfo"):
            return {}
        if method in ("machine.timelapse.post_settings", "machine.timelapse.render", "machine.timelapse.saveframes"):
            return {}
        if method in ("access.info",):
            return {"default_source": "moonraker", "available_sources": ["moonraker"], "trust_cors": True}
        if method == "access.get_api_key":
            return "kobra-x-mainsail-and-fluidd-no-auth"
        if method == "access.oneshot_token":
            token = secrets.token_urlsafe(24)
            now = time.time()
            self._oneshot_tokens = {t: e for t, e in self._oneshot_tokens.items() if e > now}
            self._oneshot_tokens[token] = now + 5.0
            return token
        if method in ("access.login", "access.logout", "access.refresh_jwt", "access.users.list"):
            return {}
        if method.startswith("server.spoolman"):
            if self.spoolman is None:
                raise RpcError(404, "Spoolman is not configured")
            if method == "server.spoolman.status":
                return self.spoolman.status()
            if method == "server.spoolman.post_spool_id":
                try:
                    return self.spoolman.set_active_spool(params.get("spool_id"))
                except ValueError as e:
                    raise RpcError(400, str(e)) from e
            if method == "server.spoolman.spool_id":
                if "spool_id" in params:
                    try:
                        return self.spoolman.set_active_spool(params.get("spool_id"))
                    except ValueError as e:
                        raise RpcError(400, str(e)) from e
                return {"spool_id": self.spoolman.spool_id}
            if method == "server.spoolman.proxy":
                return await self.spoolman.proxy(params)
            raise RpcError(-32601, f"Method not found: {method}")
        raise RpcError(-32601, f"Method not found: {method}")

    def _print_options_payload(self) -> dict[str, Any]:
        b = self.bridge
        data = b.print_options.public(b.s.features)
        data["pa"] = {
            "mode": b.s.pressure_advance_mode,
            "value": b.s.pressure_advance,
            "auto_value": b.s.pressure_advance_auto_value,
            "smooth_time": b.s.pressure_advance_smooth_time,
            "source": b.s.pressure_advance_source,
        }
        data["printer"] = {
            "name": b.s.printer_name,
            "state": b.s.print_state,
            "connected": b.s.connected,
        }
        data["features"] = b.s.features or {}
        return data

    def _update_status(self) -> dict[str, Any]:
        return {
            "version_info": {},
            "busy": False,
            "github_rate_limit": 0,
            "github_requests_remaining": 0,
        }

    def _job_queue_status(self) -> dict[str, Any]:
        now = time.time()
        return {
            "queued_jobs": [
                {
                    "filename": j["filename"],
                    "job_id": j["job_id"],
                    "time_added": j["time_added"],
                    "time_in_queue": max(0.0, now - j["time_added"]),
                }
                for j in self._job_queue
            ],
            "queue_state": "ready",
        }

    def _editable_config_files(self) -> dict[str, tuple[Path, int]]:
        """Config files exposed in the Mainsail/Fluidd Config Files editor."""
        files: dict[str, tuple[Path, int]] = {
            self.bridge._printer_cfg_path.name: (self.bridge._printer_cfg_path, 0o644),
            self._conf_path.name: (self._conf_path, 0o600),
        }
        telegram_conf = self._telegram_conf_path
        if telegram_conf.exists():
            files[telegram_conf.name] = (telegram_conf, 0o600)
        return files

    def _config_list_entries(self) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for name, (path, _mode) in self._editable_config_files().items():
            try:
                st = path.stat()
            except OSError:
                continue
            entries.append(
                {
                    "path": name,
                    "modified": st.st_mtime,
                    "size": st.st_size,
                    "permissions": "rw",
                    "type": "file",
                    "root": "config",
                }
            )
        return entries

    async def _files_get_directory(self, params: dict[str, Any]) -> dict[str, Any]:
        b = self.bridge
        raw_path = str(params.get("path") or "").strip("/")
        root = str(params.get("root") or "gcodes")
        path = ""
        if raw_path == "config" or raw_path.startswith("config/"):
            root = "config"
            path = raw_path[len("config") :].strip("/")
        elif raw_path == "gcodes" or raw_path.startswith("gcodes/"):
            root = "gcodes"
            path = raw_path[len("gcodes") :].strip("/")
        elif raw_path:
            if root == "gcodes":
                path = raw_path
            else:
                root = raw_path.split("/", 1)[0]
                path = raw_path.split("/", 1)[1] if "/" in raw_path else ""
        if root == "config":
            cfg_dir = b._printer_cfg_path.parent
            cfg_files: list[dict[str, Any]] = []
            for name, (cfg_path, _mode) in self._editable_config_files().items():
                try:
                    st = cfg_path.stat()
                    cfg_files.append(
                        {
                            "filename": name,
                            "modified": st.st_mtime,
                            "size": st.st_size,
                            "permissions": "rw",
                        }
                    )
                except OSError:
                    pass
            try:
                st_disk = shutil.disk_usage(str(cfg_dir if cfg_dir.exists() else self.data_dir))
                disk = {"total": st_disk.total, "used": st_disk.used, "free": st_disk.free}
            except OSError:
                disk = {"total": 0, "used": 0, "free": 0}
            return {
                "dirs": [],
                "files": cfg_files,
                "disk_usage": disk,
                "root_info": {"name": "config", "permissions": "rw", "path": str(cfg_dir)},
            }
        if root != "gcodes":
            return {
                "dirs": [],
                "files": [],
                "disk_usage": {"total": 0, "used": 0, "free": 0},
                "root_info": {"name": root, "permissions": "r", "path": ""},
            }
        st = shutil.disk_usage(str(b.gcode.root))
        disk = {"total": st.total, "used": st.used, "free": st.free}
        root_info = {
            "name": "gcodes",
            "permissions": "rw",
            "path": str(b.gcode.root),
            "capacity": st.total,
            "used": st.used,
        }
        extended = bool(params.get("extended"))
        if path == REMOTE_VIRTUAL_DIR or path.startswith(REMOTE_VIRTUAL_DIR + "/"):
            sub = path[len(REMOTE_VIRTUAL_DIR) :].strip("/")
            entries = await b.remote_list(sub)
            dirs: list[dict[str, Any]] = []
            remote_files: list[dict[str, Any]] = []
            for entry in entries or []:
                if entry.get("is_dir"):
                    dirs.append(
                        {
                            "dirname": entry["filename"],
                            "modified": entry.get("modified", 0.0),
                            "size": 0,
                            "permissions": "r",
                        }
                    )
                else:
                    remote_files.append(entry)

            async def _remote_entry(entry: dict[str, Any]) -> dict[str, Any]:
                item = {
                    "filename": entry["filename"],
                    "modified": entry.get("modified", 0.0),
                    "size": entry.get("size", 0),
                    "permissions": "rw",
                }
                if not extended:
                    return item
                ui_rel = (
                    f"{REMOTE_VIRTUAL_DIR}/{sub}/{entry['filename']}"
                    if sub
                    else f"{REMOTE_VIRTUAL_DIR}/{entry['filename']}"
                )
                try:
                    meta = await b.remote_metadata(ui_rel, entry=entry)
                except Exception:  # noqa: BLE001
                    meta = {}
                for key, value in meta.items():
                    if key not in ("filename", "size", "modified"):
                        item[key] = value
                return item

            files = list(await asyncio.gather(*(_remote_entry(e) for e in remote_files))) if remote_files else []
            return {"dirs": dirs, "files": files, "disk_usage": disk, "root_info": root_info}
        all_files = b.gcode.list("gcodes")
        dirs = []
        files = []
        seen_dirs: set[str] = set()
        prefix = f"{path}/" if path else ""
        for item in all_files:
            rel = item["path"]
            if prefix and not rel.startswith(prefix):
                continue
            rest = rel[len(prefix) :] if prefix else rel
            if "/" in rest:
                d = rest.split("/", 1)[0]
                if d not in seen_dirs:
                    seen_dirs.add(d)
                    dirs.append(
                        {
                            "dirname": d,
                            "modified": item["modified"],
                            "size": 0,
                            "permissions": "rw",
                        }
                    )
            else:
                entry = {
                    "filename": rest,
                    "modified": item["modified"],
                    "size": item["size"],
                    "permissions": "rw",
                }
                if extended:
                    try:
                        meta = b.file_metadata(rel)
                    except Exception:  # noqa: BLE001
                        meta = {}
                    for key, value in meta.items():
                        if key not in ("filename", "size", "modified"):
                            entry[key] = value
                files.append(entry)
        # The printer-storage folder must exist even while the printer is still
        # connecting (or offline); otherwise a UI loaded during startup caches a
        # root listing without it and never shows printer files until reload.
        if not path and REMOTE_VIRTUAL_DIR not in seen_dirs:
            dirs.append(
                {
                    "dirname": REMOTE_VIRTUAL_DIR,
                    "modified": time.time(),
                    "size": 0,
                    "permissions": "r",
                }
            )
        dirs.sort(key=lambda d: d["dirname"].lower())
        files.sort(key=lambda f: f["filename"].lower())
        return {"dirs": dirs, "files": files, "disk_usage": disk, "root_info": root_info}

    # ------------------------------------------------------------------
    # WebSocket
    # ------------------------------------------------------------------
    async def handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=30.0, max_msg_size=16 * 1024 * 1024)
        await ws.prepare(request)
        self.clients.add(ws)
        ws_base = self._browser_base_url(request)
        interactive = _is_browser_ua(request.headers.get("User-Agent", ""))
        log.debug("[%s] websocket connected (%d)", self.bridge.config.id, len(self.clients))
        try:
            await ws.send_json({"jsonrpc": "2.0", "method": "notify_klippy_ready", "params": []})
            await ws.send_json(
                {
                    "jsonrpc": "2.0",
                    "method": "notify_status_update",
                    "params": [self.bridge.live_objects(), time.time()],
                }
            )
            async for msg in ws:
                if msg.type in (WSMsgType.TEXT, WSMsgType.BINARY):
                    try:
                        raw = msg.data if isinstance(msg.data, str) else msg.data.decode("utf-8")
                        data = json.loads(raw)
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    requests = data if isinstance(data, list) else [data]
                    for req in requests:
                        if isinstance(req, dict):
                            await self._handle_ws_request(ws, req, ws_base, interactive=interactive)
                elif msg.type == WSMsgType.ERROR:
                    break
        finally:
            self.clients.discard(ws)
            log.debug("[%s] websocket disconnected (%d)", self.bridge.config.id, len(self.clients))
        return ws

    async def _handle_ws_request(
        self,
        ws: web.WebSocketResponse,
        req: dict[str, Any],
        base_url: str | None = None,
        interactive: bool = False,
    ) -> None:
        req_id = req.get("id")
        method = str(req.get("method") or "")
        raw_params = req.get("params")
        if isinstance(raw_params, list):
            params: dict[str, Any] = raw_params[0] if raw_params and isinstance(raw_params[0], dict) else {}
        elif isinstance(raw_params, dict):
            params = raw_params
        else:
            params = {}
        try:
            result = await self.dispatch_rpc(
                method, params, base_url=base_url, interactive=interactive
            )
        except RpcError as e:
            if req_id is not None:
                await ws.send_json(
                    {"jsonrpc": "2.0", "id": req_id, "error": {"code": e.code, "message": e.message}}
                )
            return
        except Exception as e:  # noqa: BLE001
            log.warning("[%s] RPC %s failed: %s", self.bridge.config.id, method, e)
            if req_id is not None:
                await ws.send_json(
                    {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": str(e)}}
                )
            return
        if req_id is not None:
            await ws.send_json({"jsonrpc": "2.0", "id": req_id, "result": result})

    # ------------------------------------------------------------------
    # HTTP API routes
    # ------------------------------------------------------------------
    def make_app(self, ui: str | None = None) -> web.Application:
        """Build the Moonraker HTTP app; ``ui`` pins the served web UI."""
        app = web.Application(client_max_size=4 * 1024 * 1024 * 1024)
        r = app.router

        async def get_server_info(request):
            return web.json_response(
                {"result": self.bridge.server_info(len(self.clients), self.extra_components())}
            )

        async def get_printer_info(request):
            return web.json_response({"result": self.bridge.printer_info()})

        async def get_system_info(request):
            return web.json_response({"result": self.bridge.system_info()})

        async def get_server_config(request):
            return web.json_response({"result": self.bridge.server_config()})

        async def objects_list(request):
            return web.json_response({"result": {"objects": list(self.bridge.printer_objects().keys())}})

        async def objects_query(request):
            requested: Any = None
            if request.method == "POST":
                try:
                    body = await request.json()
                except Exception:  # noqa: BLE001
                    body = {}
                if isinstance(body, dict):
                    requested = body.get("objects") or body
            if requested is None:
                q = dict(request.query)
                if "objects" in q:
                    requested = q["objects"]
                else:
                    requested = list(q.keys())
            return web.json_response(
                {
                    "result": {
                        "status": self._filter_objects(requested),
                        "eventtime": time.time(),
                    }
                }
            )

        async def files_list(request):
            root = request.query.get("root", "gcodes")
            if root == "config":
                return web.json_response({"result": self._config_list_entries()})
            return web.json_response({"result": self.bridge.gcode.list(root)})

        async def files_metadata(request):
            name = request.query.get("filename") or self.bridge.s.filename
            if not name:
                return web.json_response({"result": {}})
            if self.bridge._remote_rel(name) is not None and not self.bridge.gcode.exists(name):
                try:
                    meta = await self.bridge.remote_metadata(name)
                except GcodeError as e:
                    return web.json_response({"error": {"code": 404, "message": str(e)}}, status=404)
            else:
                try:
                    meta = self.bridge.file_metadata(name)
                except GcodeError:
                    meta = self.bridge.synthetic_file_metadata(name)
            return web.json_response({"result": meta})

        async def file_thumbnail(request):
            data = self.bridge.gcode.thumbnail(request.match_info["name"])
            if data is None:
                encoded = request.match_info["name"]
                try:
                    from .gcode import thumb_filename_from_url

                    filename = thumb_filename_from_url(encoded)
                    data = self.bridge.file_thumbnail(filename)
                except Exception:  # noqa: BLE001
                    data = None
            if data is None:
                raise web.HTTPNotFound()
            return web.Response(body=data, content_type="image/png")

        async def file_download(request):
            rel = request.match_info["path"]
            # Mainsail/Fluidd build thumbnail URLs as
            # /server/files/gcodes/<subdir>/.thumbs/<name> for files in folders.
            if rel.startswith(".thumbs/") or "/.thumbs/" in rel:
                name = rel.rsplit("/", 1)[-1]
                data = self.bridge.gcode.thumbnail(name)
                if data is None:
                    try:
                        from .gcode import thumb_filename_from_url

                        data = self.bridge.file_thumbnail(thumb_filename_from_url(name))
                    except Exception:  # noqa: BLE001
                        data = None
                if data is None:
                    raise web.HTTPNotFound()
                return web.Response(body=data, content_type="image/png")
            try:
                path = self.bridge.gcode.path_for(rel)
            except GcodeError:
                raise web.HTTPNotFound() from None
            if not path.is_file():
                raise web.HTTPNotFound()
            return web.FileResponse(path)

        async def config_file(request):
            tail = request.match_info["tail"]
            if tail.endswith("default.json"):
                return web.json_response({})
            if tail in ("klippy.log", "moonraker.log"):
                return web.Response(text=f"Kobra X Mainsail and Fluidd log: {self.data_dir / 'bridge.log'}\n")
            config_files = {
                name: path for name, (path, _mode) in self._editable_config_files().items()
            }
            path = config_files.get(tail)
            if path is not None and path.is_file():
                resp = web.FileResponse(path)
                resp.headers["Cache-Control"] = "no-cache"
                return resp
            raise web.HTTPNotFound()

        async def file_upload(request):
            filename = ""
            dest_dir = ""
            data_bytes = b""
            print_flag = False
            root = "gcodes"
            try:
                reader = await request.multipart()
                while True:
                    part = await reader.next()
                    if part is None:
                        break
                    name = part.name or ""
                    if name == "file":
                        filename = part.filename or ""
                        chunks: list[bytes] = []
                        while True:
                            chunk = await part.read_chunk(1024 * 1024)
                            if not chunk:
                                break
                            chunks.append(chunk)
                        data_bytes = b"".join(chunks)
                    else:
                        val = (await part.text()).strip()
                        if name == "path":
                            dest_dir = val
                        elif name == "print":
                            print_flag = val.lower() == "true"
                        elif name == "root":
                            root = val or "gcodes"
            except Exception as e:  # noqa: BLE001
                return web.json_response({"error": f"Invalid multipart upload: {e}"}, status=400)
            if not filename or not data_bytes:
                return web.json_response({"error": "No file received"}, status=400)
            if root == "config":
                clean_dir = dest_dir.strip("/")
                if clean_dir not in ("", "config"):
                    return web.json_response(
                        {"error": "Only top-level config files can be edited"}, status=400
                    )
                config_files = self._editable_config_files()
                entry = config_files.get(filename)
                if entry is None:
                    return web.json_response(
                        {
                            "error": "Only printer.cfg, moonraker.conf and telegram.conf can be edited"
                        },
                        status=400,
                    )
                target, mode = entry
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    # Follow a symlink (for example telegram.conf -> upstream bot config)
                    # so saving edits updates the real file and keeps the link intact.
                    real_target = target.resolve()
                    owner: tuple[int, int] | None = None
                    try:
                        st_target = real_target.stat()
                        owner = (st_target.st_uid, st_target.st_gid)
                    except OSError:
                        owner = None
                    real_target.parent.mkdir(parents=True, exist_ok=True)
                    fd, tmp = tempfile.mkstemp(prefix=".cfg-upload-", dir=str(real_target.parent))
                    try:
                        with os.fdopen(fd, "wb") as f:
                            f.write(data_bytes)
                        os.chmod(tmp, mode)
                        if owner is not None and hasattr(os, "chown"):
                            try:
                                os.chown(tmp, owner[0], owner[1])
                            except OSError:
                                pass
                        os.replace(tmp, real_target)
                    finally:
                        try:
                            os.unlink(tmp)
                        except FileNotFoundError:
                            pass
                except OSError as e:
                    return web.json_response({"error": f"Cannot save {filename}: {e}"}, status=500)
                item = {"path": filename, "root": "config"}
                return web.json_response(
                    {"item": item, "action": "create_file", "done": True, "result": {"item": item, "action": "create_file"}},
                    status=201,
                )
            if not self.bridge.client.connected:
                # Allow saving to the local library while offline? Match Kobralink: refuse.
                return web.json_response(
                    {"error": "Printer is offline: cannot send the file to the printer"},
                    status=503,
                )
            if root != "gcodes":
                return web.json_response({"error": "Only root=gcodes or config is supported"}, status=400)
            combined = f"{dest_dir.rstrip('/')}/{filename}" if dest_dir.strip("/") else filename
            try:
                rel = sanitize_relpath(combined)
            except GcodeError as e:
                return web.json_response({"error": str(e)}, status=400)
            if not is_allowed_filename(rel):
                return web.json_response({"error": "Only GCode files are allowed (.gcode, .bgcode)"}, status=400)
            interactive = _is_browser_ua(request.headers.get("User-Agent", ""))
            menu_print = (
                print_flag
                and interactive
                and self.bridge.print_options.mode == "menu"
            )
            try:
                rel = await self.bridge.upload_and_print(
                    rel,
                    data_bytes,
                    print_flag and not menu_print,
                    self._base_url(request),
                )
                if menu_print:
                    await self.bridge.open_print_prompt(rel, self._base_url(request))
            except BridgeOfflineError as e:
                return web.json_response({"error": str(e)}, status=503)
            except (BridgeError, GcodeError) as e:
                return web.json_response({"error": str(e)}, status=400)
            host = request.headers.get("Host", f"localhost:{self.port}")
            item = {"path": rel, "root": "gcodes"}
            return web.json_response(
                {
                    "item": item,
                    "action": "create_file",
                    "done": True,
                    "files": {
                        "local": {
                            "name": rel,
                            "origin": "local",
                            "path": rel,
                            "refs": {
                                "download": f"http://{host}/server/files/gcodes/{rel}",
                                "resource": f"http://{host}/server/files/gcodes/{rel}",
                            },
                        }
                    },
                    "result": {"item": item, "action": "create_file"},
                },
                status=201,
            )

        async def print_start(request):
            body: dict[str, Any] = {}
            try:
                if request.can_read_body:
                    body = await request.json()
            except Exception:  # noqa: BLE001
                body = {}
            filename = str(
                request.query.get("filename")
                or body.get("filename")
                or self.bridge.s.file_ready
                or ""
            ).strip()
            if not filename:
                return web.json_response({"error": "no filename"}, status=400)
            options = body.get("options") if isinstance(body.get("options"), dict) else None
            interactive = _is_browser_ua(request.headers.get("User-Agent", ""))
            try:
                if interactive and options is None and self.bridge.print_options.mode == "menu":
                    await self.bridge.open_print_prompt(filename, self._base_url(request))
                else:
                    await self.bridge.start_print(filename, self._base_url(request), options=options)
            except GcodeError as e:
                return web.json_response({"error": {"code": 404, "message": str(e)}}, status=404)
            except BridgeError as e:
                return web.json_response({"error": {"code": 400, "message": str(e)}}, status=400)
            return web.json_response({"result": "ok"})

        def print_action(action: str):
            async def handler(request):
                try:
                    await getattr(self.bridge, action)()
                except BridgeError as e:
                    return web.json_response({"error": {"code": 400, "message": str(e)}}, status=400)
                return web.json_response({"result": "ok"})

            return handler

        emergency_stop = print_action("emergency_stop")

        async def gcode_script(request):
            script = request.query.get("script", "")
            try:
                body = await request.json()
                if isinstance(body, dict) and body.get("script") is not None:
                    script = str(body["script"])
            except Exception:  # noqa: BLE001
                pass
            try:
                result = await self.bridge.exec_gcode(script)
            except BridgeError as e:
                return web.json_response({"error": {"code": 400, "message": str(e)}}, status=400)
            return web.json_response({"result": result})

        async def history_list(request):
            limit = int(request.query.get("limit", "50") or 50)
            return web.json_response({"result": self.bridge.jobs.list(limit)})

        async def history_totals(request):
            return web.json_response({"result": {"job_totals": self.bridge.jobs.totals()}})

        async def webcams_list(request):
            return web.json_response(
                {"result": self.bridge.webcams(self._browser_base_url(request))}
            )

        async def update_status(request):
            return web.json_response({"result": self._update_status()})

        async def database_item(request):
            if request.method == "GET":
                ns = request.query.get("namespace", "")
                key = request.query.get("key")
                try:
                    value = self.db_get(ns, key)
                except RpcError as e:
                    return web.json_response({"error": {"code": e.code, "message": e.message}}, status=e.code)
                return web.json_response({"result": {"namespace": ns, "key": key or "", "value": value}})
            if request.method == "POST":
                body: dict[str, Any] = {}
                try:
                    body = await request.json()
                except Exception:  # noqa: BLE001
                    pass
                ns = str(body.get("namespace") or request.query.get("namespace") or "")
                key = str(body.get("key") or request.query.get("key") or "")
                value = body.get("value") if body else request.query.get("value")
                if not ns or not key:
                    return web.json_response(
                        {"error": {"code": 400, "message": "namespace + key required"}}, status=400
                    )
                self.db_post(ns, key, value)
                return web.json_response({"result": {"namespace": ns, "key": key, "value": value}})
            if request.method == "DELETE":
                ns = request.query.get("namespace", "")
                key = request.query.get("key")
                try:
                    self.db_delete(ns, key)
                except RpcError as e:
                    return web.json_response({"error": {"code": e.code, "message": e.message}}, status=e.code)
                return web.json_response({"result": {}})
            raise web.HTTPMethodNotAllowed(request.method, ["GET", "POST", "DELETE"])

        async def database_list(request):
            return web.json_response({"result": {"namespaces": self.db_namespaces()}})

        async def job_queue_status(request):
            return web.json_response({"result": self._job_queue_status()})

        async def job_queue_job(request):
            if request.method == "POST":
                names: list[str] = []
                try:
                    body = await request.json()
                    if isinstance(body, dict):
                        names = [str(x) for x in body.get("filenames") or []]
                except Exception:  # noqa: BLE001
                    pass
                if not names and request.query.get("filenames"):
                    names = [x.strip() for x in request.query["filenames"].split(",") if x.strip()]
                for f in names:
                    self._job_queue.append(
                        {"filename": f, "job_id": f"q{len(self._job_queue) + 1}", "time_added": time.time()}
                    )
            elif request.method == "DELETE":
                all_flag = request.query.get("all") == "true"
                if all_flag:
                    self._job_queue.clear()
                else:
                    ids_q = request.query.get("job_ids", "")
                    ids = {x.strip() for x in ids_q.split(",") if x.strip()}
                    self._job_queue[:] = [j for j in self._job_queue if str(j["job_id"]) not in ids]
            return web.json_response({"result": self._job_queue_status()})

        async def job_queue_start(request):
            if request.path.endswith("/start") and self._job_queue:
                nxt = self._job_queue.pop(0)
                try:
                    await self.bridge.start_print(str(nxt["filename"]), self._base_url(request))
                except Exception:  # noqa: BLE001
                    pass
            return web.json_response({"result": self._job_queue_status()})

        async def camera_stream(request):
            url = self.bridge.s.camera_url
            if not url:
                raise web.HTTPServiceUnavailable(text="Camera URL not reported by printer yet")
            started = await self.bridge.ensure_camera()
            if started:
                await asyncio.sleep(1.0)
            return await camera.stream(url, request)

        async def camera_snapshot(request):
            url = self.bridge.s.camera_url
            if not url:
                raise web.HTTPServiceUnavailable(text="Camera URL not reported by printer yet")
            started = await self.bridge.ensure_camera()
            if started:
                await asyncio.sleep(0.8)
            data = await camera.snapshot(url)
            if not data:
                raise web.HTTPServiceUnavailable(text="Camera snapshot failed")
            return web.Response(body=data, content_type="image/jpeg", headers={"Cache-Control": "no-store"})

        async def serve_file(request):
            rel = request.match_info["filename"]
            try:
                path = self.bridge.gcode.path_for(rel)
            except GcodeError:
                raise web.HTTPNotFound() from None
            if not path.is_file():
                raise web.HTTPNotFound()
            return web.FileResponse(path)

        async def landing(request):
            return await self._serve_ui(request, fixed_ui=ui)

        async def api_version(request):
            return web.json_response(
                {"server": "1.5.0", "api": "0.1", "text": f"OctoPrint 1.5.0 (Kobra X Mainsail and Fluidd {__version__})"}
            )

        async def announcements_list(request):
            return web.json_response({"result": {"entries": [], "feeds": []}})

        async def announcements_feed(request):
            name = request.query.get("name", "feed")
            return web.json_response({"result": {"name": name}})

        async def access_api_key(request):
            return web.json_response({"result": "kobra-x-mainsail-and-fluidd-no-auth"})

        async def access_info(request):
            return web.json_response(
                {"result": {"default_source": "moonraker", "available_sources": ["moonraker"]}}
            )

        async def access_oneshot(request):
            return web.json_response({"result": secrets.token_urlsafe(24)})

        def _spoolman_unavailable():
            return web.json_response(
                {"error": {"code": 404, "message": "Spoolman is not configured"}},
                status=404,
            )

        async def spoolman_status(request):
            if self.spoolman is None:
                return _spoolman_unavailable()
            return web.json_response({"result": self.spoolman.status()})

        async def spoolman_spool_id(request):
            if self.spoolman is None:
                return _spoolman_unavailable()
            try:
                if request.method == "POST":
                    try:
                        body = await request.json()
                    except Exception:  # noqa: BLE001
                        body = {}
                    if not isinstance(body, dict):
                        body = {}
                    result = self.spoolman.set_active_spool(body.get("spool_id"))
                else:
                    result = {"spool_id": self.spoolman.spool_id}
            except ValueError as e:
                return web.json_response(
                    {"error": {"code": 400, "message": str(e)}}, status=400
                )
            return web.json_response({"result": result})

        async def spoolman_proxy(request):
            if self.spoolman is None:
                return _spoolman_unavailable()
            try:
                body = await request.json()
            except Exception:  # noqa: BLE001
                body = {}
            if not isinstance(body, dict):
                body = {}
            try:
                result = await self.spoolman.proxy(body)
            except RpcError as e:
                status = e.code if 400 <= int(e.code) < 600 else 400
                return web.json_response(
                    {"error": {"code": e.code, "message": e.message}}, status=status
                )
            return web.json_response({"result": result})

        async def kobra_print_options(request):
            if request.method == "GET":
                return web.json_response({"result": self._print_options_payload()})
            body: dict[str, Any] = {}
            try:
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body = parsed
            except Exception:  # noqa: BLE001
                return web.json_response(
                    {"error": {"code": 400, "message": "Invalid JSON body"}}, status=400
                )
            pa = body.get("pa")
            if isinstance(pa, dict) and pa.get("clear"):
                self.bridge.clear_manual_pressure_advance()
            self.bridge.print_options.update(body)
            return web.json_response({"result": self._print_options_payload()})

        # -- register API routes --
        r.add_get("/server/info", get_server_info)
        r.add_get("/printer/info", get_printer_info)
        r.add_get("/machine/system_info", get_system_info)
        r.add_get("/server/config", get_server_config)
        r.add_get("/server/spoolman/status", spoolman_status)
        r.add_route("*", "/server/spoolman/spool_id", spoolman_spool_id)
        r.add_post("/server/spoolman/proxy", spoolman_proxy)
        r.add_get("/printer/objects/list", objects_list)
        r.add_route("*", "/printer/objects/query", objects_query)
        r.add_get("/server/files/list", files_list)
        r.add_get("/server/files/metadata", files_metadata)
        r.add_get("/server/files/gcodes/.thumbs/{name}", file_thumbnail)
        r.add_get("/server/files/gcodes/{path:.+}", file_download)
        r.add_get("/server/files/config/{tail:.+}", config_file)
        r.add_post("/server/files/upload", file_upload)
        r.add_post("/api/files/local", file_upload)
        r.add_post("/printer/print/start", print_start)
        r.add_post("/printer/print/pause", print_action("pause"))
        r.add_post("/printer/print/resume", print_action("resume"))
        r.add_post("/printer/print/cancel", print_action("cancel"))
        r.add_post("/printer/emergency_stop", emergency_stop)
        r.add_route("*", "/printer/gcode/script", gcode_script)
        r.add_get("/server/history/list", history_list)
        r.add_get("/server/history/totals", history_totals)
        r.add_get("/server/webcams/list", webcams_list)
        r.add_get("/machine/update/status", update_status)
        r.add_route("*", "/server/database/item", database_item)
        r.add_get("/server/database/list", database_list)
        r.add_get("/server/job_queue/status", job_queue_status)
        r.add_route("*", "/server/job_queue/job", job_queue_job)
        r.add_post("/server/job_queue/start", job_queue_start)
        r.add_post("/server/job_queue/pause", job_queue_status)
        r.add_get("/camera/stream", camera_stream)
        r.add_get("/camera/snapshot", camera_snapshot)
        r.add_get("/serve/{filename:.+}", serve_file)
        r.add_get("/api/version", api_version)
        r.add_get("/websocket", self.handle_ws)
        r.add_get("/server/announcements/list", announcements_list)
        r.add_post("/server/announcements/feed", announcements_feed)
        r.add_get("/access/api_key", access_api_key)
        r.add_get("/access/info", access_info)
        r.add_route("*", "/access/oneshot_token", access_oneshot)
        r.add_route("*", "/kobra-x-mainsail-and-fluidd/print-options", kobra_print_options)
        r.add_get("/", landing)
        r.add_route("*", "/{tail:.*}", landing)
        return app

    # ------------------------------------------------------------------
    # Static UI
    # ------------------------------------------------------------------
    async def _serve_ui(
        self, request: web.Request, fixed_ui: str | None = None
    ) -> web.StreamResponse:
        path = request.match_info.get("tail", "")
        if path.startswith(("server/", "printer/", "machine/", "access/", "api/", "kobra-x-mainsail-and-fluidd/")):
            return web.json_response({"error": {"code": 404, "message": "Not found"}}, status=404)
        rel = unquote(path).lstrip("/")
        if ".." in rel.split("/"):
            raise web.HTTPNotFound()

        root = self._current_ui_root(fixed_ui)
        if root is None or not (root / "index.html").is_file():
            return web.Response(
                text=self._landing_html(), content_type="text/html", headers={"Cache-Control": "no-store"}
            )
        if rel and (root / rel).is_file():
            return self._static_response(root / rel, rel)
        if rel and (root / rel).is_dir() and (root / rel / "index.html").is_file():
            return self._static_response(root / rel / "index.html", rel + "/index.html")
        # SPA fallback for extension-less paths
        if (not rel) or ("." not in Path(rel).name):
            return self._static_response(root / "index.html", "index.html")
        raise web.HTTPNotFound()

    def _current_ui_root(self, fixed_ui: str | None = None) -> Path | None:
        if fixed_ui:
            candidate = ui_dir() / fixed_ui
            return candidate if (candidate / "index.html").is_file() else None
        try:
            from .config import load_config

            cfg_ui = load_config().ui
        except Exception:  # noqa: BLE001
            cfg_ui = None
        if cfg_ui:
            candidate = ui_dir() / cfg_ui
            if (candidate / "index.html").is_file():
                return candidate
        return self.ui_root

    def _static_response(self, path: Path, rel: str) -> web.StreamResponse:
        resp = web.FileResponse(path)
        if rel in ("index.html", "config.json") or rel.endswith("/index.html"):
            resp.headers["Cache-Control"] = "no-cache"
        return resp

    def _landing_html(self) -> str:
        p = self.bridge.config
        return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Kobra X Mainsail and Fluidd — {_esc(p.name)}</title>
<style>
body{{font-family:system-ui,sans-serif;background:#101418;color:#e6edf3;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}}
.card{{max-width:640px;padding:2rem 2.5rem;background:#161b22;border:1px solid #30363d;border-radius:18px}}
h1{{margin:.2rem 0 1rem;font-size:1.6rem;color:#34d399}} code{{background:#0d1117;padding:.15rem .35rem;border-radius:6px}}
a{{color:#58a6ff}} .dim{{color:#8b949e}}
</style></head><body><div class="card">
<h1>Kobra X Mainsail and Fluidd</h1>
<p>Moonraker API is running on this port for <b>{_esc(p.name)}</b> ({_esc(p.ip)}), but no web UI is installed yet.</p>
<p>Open the TUI on the host and install <b>Mainsail</b> or <b>Fluidd</b> from its original GitHub release:</p>
<pre><code>kobra-x-mainsail-and-fluidd
# 1) Install / update UI → Mainsail or Fluidd</code></pre>
<p class="dim">Direct Moonraker endpoints: <code>/server/info</code>, <code>/printer/info</code>, <code>/websocket</code>.
Add this printer to OrcaSlicer as Moonraker: <code>http://{_esc(p.ip)}:{p.port}</code> is not the bridge — use the host IP on port {p.port}.</p>
</div></body></html>"""


def _esc(s: str) -> str:
    return (
        str(s)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
