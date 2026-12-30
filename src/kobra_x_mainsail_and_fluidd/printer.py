"""Per-printer bridge: MQTT session, live state, commands and Moonraker models."""

from __future__ import annotations

import ast
import asyncio
import base64
import json
import logging
import math
import os
import re
import shlex
import socket
import tempfile
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

from .config import Config, PrinterConfig, printer_cfg_path
from .gcode import GcodeError, GcodeStore, is_allowed_filename, png_info, sanitize_relpath, thumb_name
from .jobs import JobStore
from .limits import PrinterLimits, ensure_printer_cfg, load_printer_limits
from .kobra_client import KobraMqttClient, KobraMqttError
from .print_options import (
    DEFAULT_SMOOTH_TIME,
    DEFAULT_TOGGLES,
    MODE_MACRO_NAME,
    OPTION_MACRO_NAMES,
    OPTION_MACRO_TO_ID,
    PA_AUTO_MACRO_NAME,
    PrintOptionsStore,
)

log = logging.getLogger("kobra_x_mainsail_and_fluidd.printer")

# ---------------------------------------------------------------------------
# Kobra state constants (from the community protocol documentation)
# ---------------------------------------------------------------------------
PREPARING_KOBRA_STATES = {
    "preheating",
    "auto_leveling",
    "vibrating",
    "flow_calibrating",
    "checking",
    "updated",
    "init",
    "drying",
    "downloading",
    "slicing",
    "waiting",
    "hotbed_heating",
    "hotbed_cooling_off",
    "nozzle_heating",
    "nozzle_cooling",
    "nozzle_cooling_off",
    "nozzle_purging",
    "nozzle_wiping",
    "frequency_sweeping",
    "z_offset_calibrating",
    "filament_cutting",
    "extfilbox_filament_feeding",
    "extfilbox_filament_unfeeding",
    "ace_filament_feeding",
    "ace_filament_unfeeding",
}
TERMINAL_PRINT_STATES = {"finished", "stoped", "canceled"}
PAUSE_KOBRA_STATES = {"pausing", "paused", "pause"}
ACTIVE_PRINT_STATES = {"printing", *[s for s in PREPARING_KOBRA_STATES if s != "updated"]}
# print/report actions that describe the current job. Other actions (for
# example getSliceParam, which the printer pushes every ~10 s with state
# "done") are live queries and must never touch the print state.
PRINT_JOB_ACTIONS = {"start", "pause", "resume", "stop", "finish", "query", "", None}
ACK_REPORT_STATES = {"done", "success", "updated"}

KOBRA_TO_KLIPPER_STATE: dict[str, str] = {
    "free": "standby",
    "busy": "printing",
    "printing": "printing",
    **{s: "printing" for s in PREPARING_KOBRA_STATES},
    "pausing": "paused",
    "paused": "paused",
    "pause": "paused",
    "resuming": "printing",
    "resumed": "printing",
    "stopping": "printing",
    "stoped": "standby",
    "finished": "complete",
    "failed": "error",
    "canceled": "standby",
    "offline": "error",
}

SPEED_FACTORS = {1: 0.5, 2: 1.0, 3: 1.3, 4: 1.5}
SLOT_STATUS_OCCUPIED = 5
# Moonraker/Klipper exposes the printer's chamber/camera LED as an output_pin so
# Mainsail and Fluidd render a toggle + brightness slider for it.
LIGHT_PIN_NAME = "kobra_light"
# Virtual folder inside the Moonraker gcodes root that mirrors the files
# stored on the printer itself (file/listLocal).
REMOTE_VIRTUAL_DIR = "printer"

# ---------------------------------------------------------------------------
# AMS helpers
# ---------------------------------------------------------------------------

def _rgb(value: Any) -> list[int]:
    if isinstance(value, (list, tuple)) and len(value) >= 3:
        try:
            return [int(value[0]), int(value[1]), int(value[2])]
        except (TypeError, ValueError):
            pass
    return [255, 255, 255]


def detect_filament_mode(boxes: list[dict[str, Any]]) -> str:
    toolhead = any(int(b.get("id", -1)) == -1 for b in boxes)
    ace = any(int(b.get("id", -1)) >= 0 for b in boxes)
    if ace and toolhead:
        return "ace_hub"
    if ace:
        return "ace_direct"
    return "toolhead"


def aggregate_slots(boxes: list[dict[str, Any]], mode: str) -> tuple[list[dict[str, Any]], int]:
    toolhead = next((b for b in boxes if int(b.get("id", -1)) == -1), None)
    ace_boxes = sorted(
        (b for b in boxes if int(b.get("id", -1)) >= 0), key=lambda b: int(b.get("id", 0))
    )
    slots: list[dict[str, Any]] = []
    loaded = -1

    def make_slot(raw: dict[str, Any], global_index: int, box_id: int) -> dict[str, Any]:
        s = {
            "global_index": global_index,
            "box_id": box_id,
            "index": int(raw.get("index", global_index) or 0),
            "status": int(raw.get("status", 0) or 0),
            "type": str(raw.get("type") or ""),
            "color": _rgb(raw.get("color")),
            "rfid": raw.get("rfid"),
            "sku": raw.get("sku"),
            "remaining_pct": raw.get("weight"),
            "activity": "",
        }
        return s

    if mode == "toolhead":
        if toolhead:
            for i, raw in enumerate((toolhead.get("slots") or [])):
                slots.append(make_slot(raw, i, -1))
            l = int(toolhead.get("loaded_slot", -1) or -1)
            if l >= 0:
                loaded = l
        return slots, loaded

    if mode == "ace_direct":
        for ace in ace_boxes:
            box_id = int(ace.get("id", 0))
            base = box_id * 4
            for i, raw in enumerate((ace.get("slots") or [])[:4]):
                slots.append(make_slot(raw, base + i, box_id))
            l = int(ace.get("loaded_slot", -1) or -1)
            if 0 <= l < 4:
                loaded = base + l
        return slots, loaded

    # ace_hub
    if toolhead:
        for i, raw in enumerate((toolhead.get("slots") or [])[:3]):
            slots.append(make_slot(raw, i, -1))
        l = int(toolhead.get("loaded_slot", -1) or -1)
        if 0 <= l <= 2:
            loaded = l
    for ace in ace_boxes:
        box_id = int(ace.get("id", 0))
        base = 3 + box_id * 4
        for i, raw in enumerate((ace.get("slots") or [])):
            slots.append(make_slot(raw, base + i, box_id))
        l = int(ace.get("loaded_slot", -1) or -1)
        if l >= 0:
            loaded = base + l
    return slots, loaded


def slot_usable_for_print(slot: dict[str, Any], mode: str) -> bool:
    if int(slot.get("status", 0)) != SLOT_STATUS_OCCUPIED:
        return False
    if mode == "ace_hub":
        return True
    if mode == "ace_direct":
        return int(slot.get("box_id", -1)) >= 0
    return int(slot.get("box_id", -1)) == -1


def slot_to_print_ams_index(slot: dict[str, Any], mode: str) -> int:
    if mode == "ace_hub" and int(slot.get("box_id", -1)) >= 0:
        return 4 + int(slot["box_id"]) * 4 + int(slot["index"])
    return int(slot["global_index"])


def build_auto_ams_mapping(slots: list[dict[str, Any]], mode: str) -> list[dict[str, Any]]:
    usable = [s for s in slots if slot_usable_for_print(s, mode)]
    if not usable:
        return []
    by_index = {int(s["global_index"]): s for s in usable}
    max_idx = max(by_index)
    fallback = by_index[max_idx]
    out: list[dict[str, Any]] = []
    for i in range(max_idx + 1):
        s = by_index.get(i, fallback)
        c = s.get("color") or [255, 255, 255]
        out.append(
            {
                "paint_index": i,
                "ams_index": slot_to_print_ams_index(s, mode),
                "paint_color": [255, 255, 255, 255],
                "ams_color": [c[0], c[1], c[2], 255],
                "material_type": s.get("type") or "PLA",
            }
        )
    return out


def _hex(color: Any) -> str:
    c = _rgb(color)
    return "".join(f"{max(0, min(255, int(v))):02X}" for v in c)


def parse_hex_color(value: Any) -> list[int] | None:
    """Parse ``RRGGBB`` / ``#RRGGBB`` / ``RRGGBBAA`` / ``RGB`` into ``[r, g, b]``."""
    text = str(value or "").strip().lstrip("#")
    if text.startswith("#"):
        text = text[1:]
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    elif len(text) in (4, 8):
        text = text[:6] if len(text) == 8 else "".join(ch * 2 for ch in text[:3])
    if len(text) != 6:
        return None
    try:
        return [int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16)]
    except ValueError:
        return None


def local_ip_for(printer_ip: str) -> str:
    """Best local address to reach a printer on the same LAN."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect((printer_ip, 1))
            return sock.getsockname()[0]
        finally:
            sock.close()
    except OSError:
        return "127.0.0.1"


class BridgeError(RuntimeError):
    pass


class BridgeOfflineError(BridgeError):
    pass


# ---------------------------------------------------------------------------
# Live state
# ---------------------------------------------------------------------------

class LiveState:
    def __init__(self, name: str):
        self.printer_name = name
        self.connected = False
        self.connection_error: str | None = None
        self.model = ""
        self.firmware_version = "unknown"
        self.kobra_state = "offline"
        self.print_state = "error"
        self.nozzle_temp = 0.0
        self.nozzle_target = 0.0
        self.bed_temp = 0.0
        self.bed_target = 0.0
        self.progress = 0.0  # 0..1
        self.print_duration_sec = 0.0
        self.remain_time_sec = 0.0
        self.curr_layer = 0
        self.total_layers = 0
        self.z_mm = 0.0
        self.position: dict[str, float] | None = None
        self.filename = ""
        self.slicer_time_sec = 0.0
        self.thumbnail = ""
        self.camera_url = ""
        self.fan_speed_pct = 0.0
        self.print_speed_mode = 2
        self.light_on = False
        self.light_brightness = 0
        # Real heater duty is not part of the Kobra LAN protocol. Keep these
        # None unless a report actually carries a value; never fabricate it.
        self.nozzle_power: float | None = None
        self.bed_power: float | None = None
        self.pressure_advance: float | None = None
        self.pressure_advance_mode: str = "auto"
        self.pressure_advance_auto_value: float | None = None
        self.pressure_advance_smooth_time: float = DEFAULT_SMOOTH_TIME
        self.pressure_advance_source: str = ""
        self.task_id = "-1"
        self.file_ready = ""
        self.error_code = 0
        self.pause_msg = ""
        self.filament_mode = "toolhead"
        self.ams_slots: list[dict[str, Any]] = []
        self.ams_loaded_slot = -1
        self.ams_selected_gate = -1
        self.ams_action = ""
        self.external_spool_only = True
        self.skipped_objects: list[str] = []
        self.print_objects: list[str] = []
        self.current_object: str = ""
        self.storage_total_mb = 0
        self.storage_used_mb = 0
        self.features: dict[str, bool] | None = None
        self.peripherals: dict[str, bool] | None = None
        self.upload_url = ""
        self.print_percent_from_slicer = 0.0
        self.updated_at = time.time()
        self.temp_history: deque[tuple[float, float, float, float | None, float | None]] = deque(maxlen=600)


# ---------------------------------------------------------------------------
# PrinterBridge
# ---------------------------------------------------------------------------

class PrinterBridge:
    def __init__(
        self,
        config: PrinterConfig,
        data_dir: Path,
        gcode_store: GcodeStore,
        on_state_changed: Callable[[], None] | None = None,
    ):
        self.config = config
        self.data_dir = data_dir
        self.gcode = gcode_store
        self.jobs = JobStore(data_dir / f"jobs-{config.id}.json")
        self.print_options = PrintOptionsStore(data_dir / f"print-options-{config.id}.json")
        self.on_state_changed = on_state_changed
        self.on_files_changed: Callable[[], None] | None = None
        self.s = LiveState(config.name)
        # Klipper-style printer.cfg with hard limits (travel + temperatures).
        self._printer_cfg_path = printer_cfg_path(config.id)
        self.limits = PrinterLimits.from_spec(config.spec)
        self._limits_mtime: tuple[int, int] | None = None
        self._limits_warnings: tuple[str, ...] = ()
        try:
            ensure_printer_cfg(self._printer_cfg_path, config.spec)
        except OSError as e:
            log.warning("[%s] cannot create %s: %s", config.id, self._printer_cfg_path, e)
        self._reload_limits(force=True)
        self._sync_pa_from_store(self.print_options.pa())
        # User edits of the MMU gate map (Mainsail/Fluidd "Edit gate map").
        self._gate_edits: dict[int, dict[str, Any]] = {}
        self._gate_base: dict[int, dict[str, Any]] = {}
        self._load_gate_edits()
        self.on_gcode_response: Callable[[str], None] | None = None
        self.on_klippy_restart: Callable[[bool], None] | None = None
        self._pending_print: dict[str, Any] | None = None
        self.running = False
        self._task: asyncio.Task | None = None
        self._pos_task: asyncio.Task | None = None
        self._file_waiters: dict[str, asyncio.Future] = {}
        self._file_queue: dict[str, asyncio.Lock] = {}
        self._printer_thumbs: dict[str, str] = {}
        self._file_objects: dict[str, list[str]] = {}
        self._last_upload: dict[str, Any] | None = None
        self._known_url_keys = ""
        self._unknown_states: set[str] = set()
        self._connect_fail_logged = ""
        self._last_poll_error = ""
        self._camera_started_at = 0.0
        self._details_requested_for = ""
        self._feed_ack_keys: dict[int, tuple[tuple[int, int], bool]] = {}
        self._feed_ack_tasks: set[asyncio.Task] = set()
        self._mmu_tasks: set[asyncio.Task] = set()
        self.feed_ack_delay = 2.0
        self._remote_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._detail_waiters: dict[str, asyncio.Future] = {}
        self._detail_sem: asyncio.Semaphore | None = None
        self._active_remote_ui = ""
        self._active_local_ui = ""
        self.client = KobraMqttClient(
            host=config.ip,
            port=config.mqtt_port,
            username=config.username,
            password=config.password,
            mode_id=config.mode_id,
            device_id=config.device_id,
            http_port=config.http_port,
            on_report=self._on_report,
        )

    # -- lifecycle -----------------------------------------------------
    def start(self) -> None:
        if self.running:
            return
        self.running = True
        self._task = asyncio.create_task(self._poll_loop(), name=f"poll-{self.config.id}")
        self._pos_task = asyncio.create_task(self._position_loop(), name=f"pos-{self.config.id}")

    async def stop(self) -> None:
        self.running = False
        for task in (self._task, self._pos_task):
            if task:
                task.cancel()
        for task in (self._task, self._pos_task):
            if task:
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
        for task in list(self._feed_ack_tasks) + list(self._mmu_tasks):
            task.cancel()
        await self.client.disconnect()

    def _notify(self) -> None:
        self.s.updated_at = time.time()
        if self.on_state_changed is not None:
            try:
                self.on_state_changed()
            except Exception:  # noqa: BLE001
                pass

    def _notify_files_changed(self) -> None:
        cb = self.on_files_changed
        if cb is not None:
            try:
                cb()
            except Exception:  # noqa: BLE001
                pass

    # -- printer.cfg limits --------------------------------------------
    def _reload_limits(self, force: bool = False) -> bool:
        """Pick up printer.cfg edits (mtime/size check). Returns True if changed."""
        path = self._printer_cfg_path
        try:
            st = path.stat()
            mtime = (st.st_mtime_ns, st.st_size)
        except OSError:
            mtime = None
        if not force and mtime == self._limits_mtime:
            return False
        self._limits_mtime = mtime
        if mtime is None:
            new = PrinterLimits.from_spec(self.config.spec)
            new = PrinterLimits(
                **{
                    **new.__dict__,
                    "warnings": (
                        f"{path} is missing; using built-in limits for {self.config.spec.name}",
                    ),
                }
            )
        else:
            new = load_printer_limits(path, self.config.spec)
        changed = new != self.limits
        known = set(self._limits_warnings)
        for warning in new.warnings:
            if warning not in known:
                log.warning("[%s] printer.cfg: %s", self.config.id, warning)
        self._limits_warnings = new.warnings
        self.limits = new
        if changed:
            log.info(
                "[%s] printer.cfg limits: X %.1f..%.1f Y %.1f..%.1f Z %.1f..%.1f "
                "nozzle %.0f..%.0f°C bed %.0f..%.0f°C",
                self.config.id,
                new.x_min,
                new.x_max,
                new.y_min,
                new.y_max,
                new.z_min,
                new.z_max,
                new.nozzle_min,
                new.nozzle_max,
                new.bed_min,
                new.bed_max,
            )
        return changed

    def _check_axis_target(self, letter: str, target: float) -> None:
        lo, hi = self.limits.axis(letter)
        if target < lo - 1e-4 or target > hi + 1e-4:
            raise BridgeError(
                f"Move out of range: {letter}{target:g} — allowed {lo:g}..{hi:g} mm "
                f"(printer.cfg)"
            )

    async def _poll_loop(self) -> None:
        while self.running:
            try:
                if not self.client.connected:
                    self._mark_offline(self.s.connection_error or "offline")
                    await self._try_connect()
                    if not self.client.connected:
                        await asyncio.sleep(2.0)
                        continue
                info = await self.client.query_info(timeout=5.0)
                if info is not None:
                    self._on_info(info)
                elif not self.client.connected:
                    self._mark_offline("Connection lost")
                    await self.client.disconnect()
                    await asyncio.sleep(1.0)
                    continue
                if (
                    self.s.kobra_state in ACTIVE_PRINT_STATES
                    or self.s.print_state in ("printing", "paused")
                ):
                    pr = await self.client.query_print(timeout=3.0)
                    if pr is not None:
                        self._on_print(pr)
                box = await self.client.query_multi_color_box(timeout=4.0)
                if box is not None:
                    self._on_multi_color_box(box)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                msg = str(e)
                if msg != self._last_poll_error:
                    self._last_poll_error = msg
                    log.warning("[%s] poll error: %s", self.config.id, msg)
                if not self.client.connected:
                    self._mark_offline(msg)
            if self._reload_limits():
                self._notify()
            await asyncio.sleep(max(1.0, float(self.config.poll_interval or 1.5)))

    async def _position_loop(self) -> None:
        while self.running:
            try:
                if self.client.connected and self.s.print_state == "printing":
                    await self.client.query_axis(timeout=2.0)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(1.0)

    async def _try_connect(self) -> None:
        try:
            await self.client.connect()
            self.s.connected = True
            self.s.connection_error = None
            self.s.print_state = "standby" if self.s.print_state == "error" else self.s.print_state
            self._connect_fail_logged = ""
            self.client.query_light()
            self.client.query_peripherals()
            if self.s.filename:
                self.client.request_file_details(self.s.filename)
            log.info("[%s] connected to %s", self.config.id, self.config.ip)
            self._notify()
            self._notify_files_changed()
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if msg != self._connect_fail_logged:
                self._connect_fail_logged = msg
                log.warning("[%s] connection failed: %s", self.config.id, msg)
            self._mark_offline(msg)
            await self.client.disconnect()

    def _mark_offline(self, error: str) -> None:
        was = self.s.connected
        self.s.connected = False
        self.s.connection_error = error
        self.s.kobra_state = "offline"
        self.s.print_state = "error"
        if was:
            self._notify()

    # -- report handling ----------------------------------------------
    def _on_report(self, suffix: str, payload: dict[str, Any]) -> None:
        try:
            self._scan_report_for_pa(payload)
            if suffix == "tempature/report":
                self._on_temp(payload)
            elif suffix == "print/report":
                self._on_print(payload)
            elif suffix == "info/report":
                self._on_info(payload)
            elif suffix == "multiColorBox/report":
                self._on_multi_color_box(payload)
            elif suffix == "fan/report":
                self._on_fan(payload)
            elif suffix == "light/report":
                self._on_light(payload)
            elif suffix == "peripherie/report":
                self._on_peripherals(payload)
            elif suffix == "file/report":
                self._on_file(payload)
            elif suffix == "axis/report":
                self._on_axis(payload)
            elif suffix == "skip/report":
                self._on_skip(payload)
            elif suffix == "buried/report":
                self._on_buried(payload)
        except Exception as e:  # noqa: BLE001
            log.debug("[%s] unreadable %s: %s", self.config.id, suffix, e)

    def _apply_kobra_state(self, kobra_state: str, fallback: str = "standby") -> None:
        if not kobra_state:
            return
        known = KOBRA_TO_KLIPPER_STATE.get(kobra_state)
        if known is None and kobra_state not in self._unknown_states:
            self._unknown_states.add(kobra_state)
            log.warning("[%s] unknown Kobra state %r", self.config.id, kobra_state)
        if known is not None:
            self.s.print_state = known
        elif self.s.kobra_state == "offline":
            self.s.print_state = fallback
        self.s.kobra_state = kobra_state

    def _set_print_time(self, seconds: float) -> None:
        if seconds >= 0:
            self.s.print_duration_sec = seconds
            self.jobs.update_active(duration_sec=seconds)

    def _on_info(self, payload: dict[str, Any]) -> None:
        d = payload.get("data") or {}
        if not isinstance(d, dict):
            return
        if d.get("printerName"):
            self.s.printer_name = str(d["printerName"])
        if d.get("model"):
            self.s.model = str(d["model"])
        if d.get("version"):
            self.s.firmware_version = str(d["version"])
        project = d.get("project") if isinstance(d.get("project"), dict) else {}
        kobra_state = project.get("state") or d.get("state") or ""
        if kobra_state:
            self._apply_kobra_state(kobra_state)
            if kobra_state in TERMINAL_PRINT_STATES:
                self.s.curr_layer = 0
                self.s.total_layers = 0
        if project.get("filename") is not None and kobra_state not in TERMINAL_PRINT_STATES:
            reported = str(project["filename"])
            self.s.filename = self._map_reported_filename(reported)
            self._request_details_if_needed(self.s.filename)
        if kobra_state in TERMINAL_PRINT_STATES:
            self._active_remote_ui = ""
            self._active_local_ui = ""
        if project.get("curr_layer") is not None:
            self.s.curr_layer = int(_num(project.get("curr_layer"), self.s.curr_layer))
        if project.get("progress") is not None and not _is_preparing(kobra_state, self.s.curr_layer):
            self.s.progress = _num(project.get("progress"), 0.0) / 100.0
        if project.get("print_time") is not None:
            self._set_print_time(_num(project.get("print_time"), 0.0) * 60.0)
        if project.get("remain_time") is not None:
            self.s.remain_time_sec = _num(project.get("remain_time"), 0.0) * 60.0
        if project.get("total_layers") is not None:
            self.s.total_layers = int(_num(project.get("total_layers"), 0))
        if project.get("taskid") is not None:
            self.s.task_id = str(project["taskid"])
        temp = d.get("temp")
        if isinstance(temp, dict):
            self._read_temp(temp)
        urls = d.get("urls")
        if isinstance(urls, dict):
            keys = ",".join(sorted(urls))
            if keys != self._known_url_keys:
                self._known_url_keys = keys
                log.info("[%s] printer URLs: %s", self.config.id, list(urls))
            if urls.get("fileUploadurl"):
                self.s.upload_url = str(urls["fileUploadurl"])
                self.client._upload_url = self.s.upload_url
            if urls.get("rtspUrl"):
                self.s.camera_url = str(urls["rtspUrl"])
        if d.get("fan_speed_pct") is not None:
            self.s.fan_speed_pct = _num(d.get("fan_speed_pct"), self.s.fan_speed_pct)
        features = read_features(d.get("features"))
        if features is not None:
            self.s.features = features
        if d.get("print_speed_mode") is not None:
            self.s.print_speed_mode = int(_num(d.get("print_speed_mode"), self.s.print_speed_mode))
        if kobra_state in TERMINAL_PRINT_STATES:
            self._maybe_finish_job(kobra_state)
            self.s.print_objects = []
            self.s.skipped_objects = []
            self.s.current_object = ""
        elif kobra_state in ("printing", "paused", "pause") and not self.jobs.active_job():
            if self.s.filename:
                self.jobs.begin(self.s.filename, self.s.slicer_time_sec or None)
        self._notify()

    def _read_temp(self, d: dict[str, Any]) -> None:
        if d.get("curr_nozzle_temp") is not None:
            self.s.nozzle_temp = _num(d["curr_nozzle_temp"], self.s.nozzle_temp)
        if d.get("target_nozzle_temp") is not None:
            self.s.nozzle_target = _num(d["target_nozzle_temp"], self.s.nozzle_target)
        if d.get("curr_hotbed_temp") is not None:
            self.s.bed_temp = _num(d["curr_hotbed_temp"], self.s.bed_temp)
        if d.get("target_hotbed_temp") is not None:
            self.s.bed_target = _num(d["target_hotbed_temp"], self.s.bed_target)
        # Only expose real heater duty if the firmware ever reports it. The
        # observed Kobra LAN protocol has no power/PID field, so these stay
        # None and are omitted from the Moonraker objects instead of faking a
        # percentage that is not measured.
        np = _to_float(d.get("nozzle_power"))
        if np is None:
            np = _to_float(d.get("curr_nozzle_power"))
        if np is not None:
            self.s.nozzle_power = max(0.0, min(1.0, np))
        bp = _to_float(d.get("hotbed_power"))
        if bp is None:
            bp = _to_float(d.get("bed_power"))
        if bp is None:
            bp = _to_float(d.get("curr_hotbed_power"))
        if bp is not None:
            self.s.bed_power = max(0.0, min(1.0, bp))
        now = time.time()
        self.s.temp_history.append(
            (now, self.s.nozzle_temp, self.s.bed_temp, self.s.nozzle_power, self.s.bed_power)
        )

    def _on_temp(self, payload: dict[str, Any]) -> None:
        if payload.get("state") == "failed":
            return
        d = payload.get("data")
        if isinstance(d, dict):
            self._read_temp(d)
        self._notify()

    def _on_print(self, payload: dict[str, Any]) -> None:
        if payload.get("ack") is True:
            return
        action = payload.get("action")
        if action is not None and str(action) not in PRINT_JOB_ACTIONS:
            # getSliceParam and similar live queries answer with state "done";
            # they are not job states. Keep their data away from the job view.
            return
        d = payload.get("data") or {}
        if not isinstance(d, dict):
            d = {}
        raw_state = str(payload.get("state") or "")
        if raw_state == "failed":
            log.warning(
                "[%s] printer refused %s (code %s): %s",
                self.config.id,
                action or "request",
                payload.get("code"),
                payload.get("msg") or "",
            )
            return
        if raw_state == "stoped" and action in ("start", "stop", None, ""):
            code = payload.get("code")
            if code is not None and int(_num(code, 0)) not in (0, 200, 10601):
                log.warning(
                    "[%s] print ended abnormally (code %s): %s",
                    self.config.id,
                    code,
                    payload.get("msg") or "",
                )
        acknowledgement = raw_state in ACK_REPORT_STATES
        kobra_state = self.s.kobra_state if acknowledgement else raw_state
        if d.get("supplies_usage") is not None:
            self.jobs.update_active(filament_used=_num(d.get("supplies_usage"), 0.0))
        if kobra_state and not acknowledgement:
            self._apply_kobra_state(kobra_state, "printing")
        if not acknowledgement and kobra_state in PAUSE_KOBRA_STATES:
            code = int(_num(payload.get("code"), 0))
            msg = str(payload.get("msg") or "")
            if msg and (msg != self.s.pause_msg or code != self.s.error_code):
                self.s.error_code = code
                self.s.pause_msg = msg
        elif kobra_state in ("resuming", "resumed", "printing"):
            self.s.error_code = 0
            self.s.pause_msg = ""
        if d.get("print_time") is not None:
            self._set_print_time(_num(d.get("print_time"), 0.0) * 60.0)
        self._sync_job_from_state(kobra_state, str(d.get("filename") or self.s.filename))
        if kobra_state in TERMINAL_PRINT_STATES:
            pass
        else:
            if d.get("filename"):
                self.s.filename = self._map_reported_filename(str(d["filename"]))
                self._request_details_if_needed(self.s.filename)
        if kobra_state in TERMINAL_PRINT_STATES:
            self._active_remote_ui = ""
            self._active_local_ui = ""
        if d.get("curr_layer") is not None:
            self.s.curr_layer = int(_num(d.get("curr_layer"), self.s.curr_layer))
        if kobra_state and _is_preparing(kobra_state, self.s.curr_layer):
            self.s.progress = 0.0
        elif d.get("progress") is not None:
            self.s.progress = _num(d.get("progress"), 0.0) / 100.0
        if d.get("remain_time") is not None:
            self.s.remain_time_sec = _num(d.get("remain_time"), 0.0) * 60.0
        if d.get("total_layers") is not None:
            self.s.total_layers = int(_num(d.get("total_layers"), self.s.total_layers))
        if d.get("taskid") is not None:
            self.s.task_id = str(d["taskid"])
        settings = d.get("settings")
        if isinstance(settings, dict):
            if settings.get("print_speed_mode") is not None:
                self.s.print_speed_mode = int(_num(settings.get("print_speed_mode"), self.s.print_speed_mode))
            if settings.get("fan_speed_pct") is not None:
                self.s.fan_speed_pct = _num(settings.get("fan_speed_pct"), self.s.fan_speed_pct)
            if settings.get("target_nozzle_temp") is not None:
                self.s.nozzle_target = _num(settings.get("target_nozzle_temp"), self.s.nozzle_target)
            if settings.get("target_hotbed_temp") is not None:
                self.s.bed_target = _num(settings.get("target_hotbed_temp"), self.s.bed_target)
        if kobra_state in TERMINAL_PRINT_STATES:
            self._maybe_finish_job(kobra_state)
            self.s.filename = ""
            self.s.progress = 0.0
            self.s.curr_layer = 0
            self.s.total_layers = 0
            self.s.remain_time_sec = 0.0
            self.s.print_duration_sec = 0.0
            self.s.print_objects = []
            self.s.skipped_objects = []
            self.s.current_object = ""
        self._notify()

    def _sync_job_from_state(self, kobra_state: str, filename: str) -> None:
        if kobra_state in ACTIVE_PRINT_STATES or kobra_state in PAUSE_KOBRA_STATES:
            if filename:
                self.s.filename = filename
            if not self.jobs.active_job() and filename:
                self.jobs.begin(filename, self.s.slicer_time_sec or None)
        elif kobra_state in TERMINAL_PRINT_STATES:
            self._maybe_finish_job(kobra_state)

    def _maybe_finish_job(self, kobra_state: str) -> None:
        status = {
            "finished": "completed",
            "stoped": "cancelled",
            "canceled": "cancelled",
            "failed": "error",
        }.get(kobra_state)
        if not status:
            return
        if self.jobs.active_job():
            self.jobs.finish_active(status, duration_sec=self.s.print_duration_sec)

    def _on_multi_color_box(self, payload: dict[str, Any]) -> None:
        if payload.get("state") == "failed":
            # A failed multiColorBox/report is a refused setInfo/command, not
            # an empty box list.
            return
        d = payload.get("data") or {}
        boxes = d.get("multi_color_box") if isinstance(d, dict) else None
        if not isinstance(boxes, list):
            return
        self.s.external_spool_only = len(boxes) == 0
        if not boxes:
            self.s.ams_slots = []
            self.s.ams_loaded_slot = -1
            self.s.ams_action = ""
            self._notify()
            return
        mode = detect_filament_mode(boxes)
        self.s.filament_mode = mode
        slots, loaded = aggregate_slots(boxes, mode)
        self._gate_base = {
            int(slot.get("global_index", 0)): self._base_gate_fields(slot) for slot in slots
        }
        self._apply_gate_edits_to_slots(slots)
        activity, actions = self._box_activity(boxes, slots, mode)
        for slot in slots:
            g = int(slot.get("global_index", -1))
            slot["activity"] = activity.get(g, "")
        self.s.ams_action = "Loading" if "loading" in actions else (
            "Preloading" if "preloading" in actions else (
                "Unloading" if "unloading" in actions else ""
            )
        )
        self.s.ams_slots = slots
        self.s.ams_loaded_slot = loaded
        self._notify()

    def _box_activity(
        self,
        boxes: list[dict[str, Any]],
        slots: list[dict[str, Any]],
        mode: str,
    ) -> tuple[dict[int, str], set[str]]:
        """Map per-slot activity and schedule the type-3 feed acknowledgement."""
        by_box_local = {
            (int(s.get("box_id", -1)), int(s.get("index", 0))): int(s.get("global_index", 0))
            for s in slots
        }
        activity: dict[int, str] = {}
        actions: set[str] = set()
        for box in boxes:
            box_id = int(_num(box.get("id", -1), -1))
            fs = box.get("feed_status") if isinstance(box.get("feed_status"), dict) else {}
            cstatus = int(_num(fs.get("current_status"), -1))
            local = int(_num(fs.get("slot_index"), -1))
            ftype = int(_num(fs.get("type"), -1))
            if cstatus in (10, 11) and local >= 0:
                self._handle_feed_complete(box_id, local, cstatus)
            if local >= 0 and cstatus >= 0 and cstatus not in (10, 11) and ftype in (1, 2):
                g = by_box_local.get((box_id, local))
                if g is not None:
                    act = "loading" if ftype == 1 else "unloading"
                    activity[g] = act
                    actions.add(act)
            # Slot status values from the protocol: 1 feeding, 2 unloading,
            # 7 preloading (shown on the slot badge).
            for raw in box.get("slots") or []:
                if not isinstance(raw, dict):
                    continue
                idx = int(_num(raw.get("index", 0), 0))
                g = by_box_local.get((box_id, idx))
                if g is None:
                    continue
                st = int(_num(raw.get("status"), 0))
                if st == 1:
                    activity[g] = "loading"
                    actions.add("loading")
                elif st == 2:
                    activity[g] = "unloading"
                    actions.add("unloading")
                elif st == 7:
                    activity[g] = "loading"
                    actions.add("preloading")
        return activity, actions

    def _handle_feed_complete(self, box_id: int, local_slot: int, cstatus: int) -> None:
        key = (cstatus, local_slot)
        entry = self._feed_ack_keys.get(box_id)
        if entry is not None and entry[0] == key:
            return
        self._feed_ack_keys[box_id] = (key, True)
        task = asyncio.create_task(
            self._send_feed_ack_later(box_id, local_slot), name=f"feed-ack-{box_id}-{local_slot}"
        )
        self._feed_ack_tasks.add(task)
        task.add_done_callback(self._feed_ack_tasks.discard)

    async def _send_feed_ack_later(self, box_id: int, local_slot: int) -> None:
        try:
            await asyncio.sleep(self.feed_ack_delay)
            if self.client.connected and self.s.print_state == "printing":
                # KX-Bridge only forms the tip when no job is active.
                return
            if self.client.connected:
                self.client.feed_filament(box_id, local_slot, 3)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            pass

    def _on_fan(self, payload: dict[str, Any]) -> None:
        d = payload.get("data") or {}
        if isinstance(d, dict) and d.get("fan_speed_pct") is not None:
            self.s.fan_speed_pct = _num(d["fan_speed_pct"], self.s.fan_speed_pct)
            self._notify()

    def _on_light(self, payload: dict[str, Any]) -> None:
        d = payload.get("data") or {}
        if not isinstance(d, dict):
            return
        light: dict[str, Any] | None = None
        lights = d.get("lights")
        if isinstance(lights, list):
            light = next((x for x in lights if isinstance(x, dict) and x.get("type") == 3), None)
        elif d.get("type") in (None, 3):
            light = d
        if not light or light.get("status") is None:
            return
        self.s.light_on = int(_num(light.get("status"), 0)) == 1
        self.s.light_brightness = int(_num(light.get("brightness"), 0))
        self._notify()

    def _on_peripherals(self, payload: dict[str, Any]) -> None:
        d = payload.get("data") or {}
        if not isinstance(d, dict):
            return
        flag = lambda v: v is True or v == 1  # noqa: E731
        if any(k in d for k in ("camera", "udisk", "multiColorBox")):
            self.s.peripherals = {
                "camera": flag(d.get("camera")),
                "usb_drive": flag(d.get("udisk")),
                "ace": flag(d.get("multiColorBox")),
            }
            self._notify()

    def _on_axis(self, payload: dict[str, Any]) -> None:
        if payload.get("action") != "query" or payload.get("state") == "failed":
            return
        if self.s.print_state != "printing":
            return
        d = payload.get("data") or {}
        if not isinstance(d, dict):
            return
        try:
            x, y, z = float(d["x"]), float(d["y"]), float(d["z"])
        except (KeyError, TypeError, ValueError):
            return
        if all(math.isfinite(v) for v in (x, y, z)):
            self.s.position = {"x": round(x, 3), "y": round(y, 3), "z": round(z, 3)}
            self.s.z_mm = round(z, 3)
            self._notify()

    def _on_file(self, payload: dict[str, Any]) -> None:
        action = str(payload.get("action") or "")
        waiter = self._file_waiters.get(action)
        if waiter is not None and not waiter.done():
            waiter.set_result(payload)
        if action in ("listLocal", "deleteBatch"):
            return
        d = payload.get("data") or {}
        if not isinstance(d, dict):
            return
        details = d.get("file_details") if isinstance(d.get("file_details"), dict) else {}
        thumb = str(details.get("thumbnail") or details.get("png_image") or "")
        filename = str(d.get("filename") or details.get("filename") or "")
        objects = details.get("objects_skip_parts")
        if filename and isinstance(objects, list):
            names = [str(n) for n in objects if isinstance(n, str) and n]
            norm_objs = filename.strip("/")
            self._file_objects[norm_objs] = names
            current = self._remote_rel(self.s.filename) or self.s.filename.strip("/")
            if current and current == norm_objs and self.s.filename:
                self.s.print_objects = names
                self._notify()
        if filename:
            norm = filename.strip("/")
            if thumb:
                self._printer_thumbs[filename] = thumb
                self._printer_thumbs[norm] = thumb
                if filename == self.s.filename or norm == self.s.filename:
                    self.s.thumbnail = thumb
                    self._notify()
                self._cache_thumbnail(norm, thumb)
            fut = self._detail_waiters.get(norm)
            if fut is not None and not fut.done():
                fut.set_result(thumb)
            if fut is not None and fut.done():
                self._detail_waiters.pop(norm, None)

    def _request_details_if_needed(self, filename: str) -> None:
        if filename and filename != self._details_requested_for and self.client.connected:
            self._details_requested_for = filename
            self.client.request_file_details(filename.rsplit("/", 1)[-1])

    def _cache_thumbnail(self, filename: str, b64: str) -> None:
        try:
            rel = sanitize_relpath(filename)
        except GcodeError:
            return
        try:
            png = base64.b64decode(b64)
        except Exception:  # noqa: BLE001
            return
        if png_info(png) is not None:
            self.gcode.thumbs_dir.mkdir(parents=True, exist_ok=True)
            (self.gcode.thumbs_dir / thumb_name(rel)).write_bytes(png)

    def _on_skip(self, payload: dict[str, Any]) -> None:
        d = payload.get("data") or {}
        if not isinstance(d, dict):
            return
        names = d.get("objects_skip_parts") or d.get("skipped") or d.get("skipped_parts") or []
        if not isinstance(names, list):
            return
        incoming = [str(n) for n in names if n]
        existing = list(self.s.skipped_objects)
        # During a print some firmware answers skip/query_obj with an empty or
        # partial list. Exclusions only grow within one job.
        if self.s.print_state in ("printing", "paused") and existing:
            if not incoming:
                incoming = existing
            elif not set(existing).issubset(incoming):
                incoming = existing + [n for n in incoming if n not in existing]
        self.s.skipped_objects = incoming
        self._notify()

    def _on_buried(self, payload: dict[str, Any]) -> None:
        d = payload.get("data") or {}
        if not isinstance(d, dict):
            return
        if d.get("storage_total") is not None:
            self.s.storage_total_mb = _num(d.get("storage_total"), 0.0)
        if d.get("storage_used") is not None:
            self.s.storage_used_mb = _num(d.get("storage_used"), 0.0)
            self._notify()

    # -- pressure advance ---------------------------------------------
    def _scan_report_for_pa(self, payload: Any, depth: int = 0) -> None:
        """Capture a PA value if a firmware report ever carries one.

        The Kobra LAN protocol seen so far does not report the value its flow
        calibration computes, but some firmware/actions include extra fields.
        Only explicit PA keys are read, so the boolean ``flow_calibration``
        option echoed in buried/report is never mistaken for a value.
        """
        if depth > 4 or not isinstance(payload, dict):
            return
        pa_keys = {
            "pressure_advance",
            "pa_value",
            "pressure_advance_value",
            "k_factor",
            "k_value",
        }
        for key, value in payload.items():
            lk = str(key).lower()
            if lk in pa_keys:
                v = _to_float(value)
                if v is not None and 0.0 <= v <= 10.0:
                    self._set_pressure_advance(v, "printer", notify=False)
            elif lk in ("pressure_advance_smooth_time", "smooth_time"):
                v = _to_float(value)
                if v is not None and 0.0 <= v <= 10.0:
                    self._set_pressure_advance(
                        None, "printer", smooth_time=v, notify=False
                    )
            elif isinstance(value, dict):
                self._scan_report_for_pa(value, depth + 1)
            elif isinstance(value, list) and depth < 2:
                for item in value[:8]:
                    if isinstance(item, dict):
                        self._scan_report_for_pa(item, depth + 1)

    def _sync_pa_from_store(self, pa: dict[str, Any]) -> None:
        mode = str(pa.get("mode") or "auto")
        value = pa.get("value")
        self.s.pressure_advance_mode = "manual" if mode == "manual" and value is not None else "auto"
        self.s.pressure_advance = (
            round(float(value), 6) if self.s.pressure_advance_mode == "manual" else None
        )
        auto_value = pa.get("auto_value")
        self.s.pressure_advance_auto_value = (
            round(float(auto_value), 6) if auto_value is not None else None
        )
        self.s.pressure_advance_source = str(pa.get("source") or "")
        smooth = pa.get("smooth_time")
        if smooth is not None:
            self.s.pressure_advance_smooth_time = round(float(smooth), 6)

    def _set_pressure_advance(
        self,
        value: float | None,
        source: str,
        *,
        smooth_time: float | None = None,
        clear: bool = False,
        persist: bool = True,
        notify: bool = True,
    ) -> None:
        pa = self.print_options.set_pa(
            value,
            source=source,
            smooth_time=smooth_time,
            clear=clear,
            persist=persist,
        )
        self._sync_pa_from_store(pa)
        if notify:
            self._notify()

    def clear_manual_pressure_advance(self) -> None:
        self._set_pressure_advance(None, "user", clear=True)

    def _pa_manual_value(self) -> float | None:
        if self.s.pressure_advance_mode == "manual" and self.s.pressure_advance is not None:
            return float(self.s.pressure_advance)
        return None

    def _apply_gcode_pressure_advance(self, filename: str) -> None:
        """Remember PA embedded in the sliced file as automatic (not manual).

        OrcaSlicer-KX writes ``; pressure_advance = ...`` and a
        ``SET_PRESSURE_ADVANCE`` in the file. Since the printer's flow
        calibration may compute its own value, a non-manual PA is shown as
        ``Auto`` instead of pretending the slicer value is a measured one.
        """
        try:
            meta = self.gcode.metadata(filename)
        except Exception:  # noqa: BLE001
            return
        value = meta.get("pressure_advance")
        if value is None:
            return
        try:
            plain = self.gcode.read_data(filename)[: 1024 * 1024]
            source = "slicer"
            if b"SET_PRESSURE_ADVANCE" in plain or b"M900" in plain:
                source = "gcode"
        except Exception:  # noqa: BLE001
            source = "slicer"
        smooth = meta.get("pressure_advance_smooth_time")
        self._set_pressure_advance(
            float(value),
            source,
            smooth_time=float(smooth) if smooth is not None else None,
            notify=False,
        )

    # -- command helpers ----------------------------------------------
    def ensure_connected(self) -> None:
        if not self.client.connected:
            raise BridgeOfflineError(self.s.connection_error or "Printer is offline")

    async def _expect_accepted(self, awaitable) -> dict[str, Any]:
        result = await awaitable
        if result is None:
            raise BridgeError("No response from printer")
        if result.get("state") == "failed":
            raise BridgeError(
                f"Printer refused command (code {result.get('code')}): {result.get('msg') or ''}".strip()
            )
        code = result.get("code")
        raw_state = str(result.get("state") or "")
        if (
            result.get("ack") is not True
            and raw_state not in PAUSE_KOBRA_STATES
            and code is not None
            and int(_num(code, 0)) not in (0, 200, 10601)
        ):
            raise BridgeError(
                f"Printer refused command (code {code}): {result.get('msg') or ''}".strip()
            )
        return result

    async def pause(self) -> None:
        self.ensure_connected()
        await self._expect_accepted(self.client.pause_print(self.s.task_id))

    async def resume(self) -> None:
        self.ensure_connected()
        await self._expect_accepted(self.client.resume_print(self.s.task_id))

    async def cancel(self) -> None:
        self.ensure_connected()
        await self._expect_accepted(self.client.stop_print(self.s.task_id))

    def _resolve_object_name(self, name: str) -> str:
        wanted = name.strip()
        known = list(self.s.print_objects)
        if wanted in known:
            return wanted
        folded = wanted.casefold()
        for candidate in known:
            if candidate.casefold() == folded:
                return candidate
        return wanted

    async def exclude_object(self, name: str) -> None:
        self.ensure_connected()
        name = self._resolve_object_name(str(name or ""))
        if not name:
            raise BridgeError("EXCLUDE_OBJECT requires NAME")
        if self.s.print_state not in ("printing", "paused"):
            raise BridgeError("Objects can only be excluded during a print")
        if name in self.s.skipped_objects:
            return
        names = [*self.s.skipped_objects, name]
        # Optimistic UIs update immediately; the skip/report below confirms it.
        self.s.skipped_objects = names
        self._notify()
        result = await self.client.skip_objects(names)
        if result is not None and result.get("state") == "failed":
            self.s.skipped_objects = [n for n in names if n != name]
            self._notify()
            raise BridgeError(
                f"Printer refused to exclude {name} (code {result.get('code')}): "
                f"{result.get('msg') or ''}".strip()
            )

    def exclude_object_reset(self) -> None:
        self.s.skipped_objects = []
        self.s.current_object = ""
        self._notify()

    async def emergency_stop(self) -> None:
        self.ensure_connected()
        self._clear_pending_prompt(emit_end=True)
        active = (
            self.s.print_state in ("printing", "paused")
            or self.s.kobra_state in ACTIVE_PRINT_STATES
            or self.s.kobra_state in PAUSE_KOBRA_STATES
        )
        self.client.set_fan(0)
        if active:
            # Cut the heater targets before stopping so a slow stop cannot keep
            # them on, then ask the printer to stop the job.
            self.client.set_printing_temperature(self.s.task_id, 0, 0)
            try:
                result = await self.client.stop_print(self.s.task_id, timeout=1.5)
                if result is not None and result.get("state") == "failed":
                    log.warning(
                        "[%s] emergency stop refused: code %s %s",
                        self.config.id,
                        result.get("code"),
                        result.get("msg") or "",
                    )
            except Exception as e:  # noqa: BLE001
                log.warning("[%s] emergency stop command failed: %s", self.config.id, e)
        else:
            self.client.set_idle_temperature(0, 0)
        self.client.set_fan(0)
        self.client.disable_steppers()
        self.s.nozzle_target = 0.0
        self.s.bed_target = 0.0
        self.s.fan_speed_pct = 0.0
        self._notify()

    def set_temperature(self, nozzle: float | None = None, bed: float | None = None) -> None:
        self.ensure_connected()
        if self._reload_limits():
            self._notify()
        lim = self.limits
        if nozzle is not None:
            nozzle = float(nozzle)
            if nozzle > lim.nozzle_max:
                raise BridgeError(
                    f"Extruder target {nozzle:g}°C exceeds max_temp {lim.nozzle_max:g}°C "
                    f"(printer.cfg)"
                )
            nozzle = max(lim.nozzle_min, nozzle)
        if bed is not None:
            bed = float(bed)
            if bed > lim.bed_max:
                raise BridgeError(
                    f"Heater bed target {bed:g}°C exceeds max_temp {lim.bed_max:g}°C "
                    f"(printer.cfg)"
                )
            bed = max(lim.bed_min, bed)
        if self.s.print_state in ("printing", "paused"):
            self.client.set_printing_temperature(
                self.s.task_id,
                int(round(nozzle)) if nozzle is not None else None,
                int(round(bed)) if bed is not None else None,
            )
        else:
            self.client.set_idle_temperature(
                int(round(nozzle)) if nozzle is not None else None,
                int(round(bed)) if bed is not None else None,
            )
        if nozzle is not None:
            self.s.nozzle_target = nozzle
        if bed is not None:
            self.s.bed_target = bed
        self._notify()

    def set_fan(self, pct: float) -> None:
        self.ensure_connected()
        pct = max(0.0, min(100.0, float(pct)))
        self.client.set_fan(pct)
        self.s.fan_speed_pct = pct
        self._notify()

    def set_speed_factor(self, factor: float) -> None:
        self.ensure_connected()
        mode = 1 if factor <= 0.75 else 3 if factor > 1.15 else 2
        self.client.set_print_speed_mode(self.s.task_id, mode)
        self.s.print_speed_mode = mode
        self._notify()

    def set_light(self, on: bool, brightness: float | None = None) -> None:
        self.ensure_connected()
        if brightness is None:
            b = self.s.light_brightness if on else 0.0
        else:
            b = float(brightness)
        b = max(0.0, min(100.0, b))
        if on and b < 1.0:
            b = 100.0
        if not on:
            b = 0.0
        pct = int(round(b))
        self.client.set_light(on, pct)
        self.s.light_on = on
        self.s.light_brightness = pct
        self._notify()

    def light_pin_value(self) -> float:
        """Klipper output_pin value. The printer's chamber LED is on/off (the
        firmware ignores brightness, always reporting 100%), so expose a switch."""
        return 1.0 if self.s.light_on else 0.0

    def disable_steppers(self) -> None:
        self.ensure_connected()
        self.client.disable_steppers()

    async def ensure_camera(self) -> bool:
        """Ask the printer to start its RTSP/FLV capture if it has not been started recently."""
        if not self.client.connected or not self.s.camera_url:
            return False
        now = time.time()
        if now - self._camera_started_at < 30.0:
            return False
        self._camera_started_at = now
        try:
            await self.client.start_camera()
        except Exception:  # noqa: BLE001
            pass
        return True

    async def home(self, axes: str = "XYZ") -> None:
        self.ensure_connected()
        axes = (axes or "XYZ").upper()
        if "Z" in axes and not ("X" in axes or "Y" in axes):
            code = 3
        elif ("X" in axes or "Y" in axes) and "Z" not in axes:
            code = 4
        else:
            code = 5
        result = await self.client.move_axis(code, 2, 0)
        if result is not None and result.get("state") == "failed":
            raise BridgeError(f"Printer refused homing: {result.get('msg') or result.get('code')}")
        # Homing ends at the axis origin; remember it so absolute G1 moves can work.
        pos = self.s.position or {"x": 0.0, "y": 0.0, "z": 0.0}
        if code in (4, 5):
            pos["x"] = 0.0
            pos["y"] = 0.0
        if code in (3, 5):
            pos["z"] = 0.0
        self.s.position = pos

    async def move_axis(self, letter: str, delta: float) -> None:
        self.ensure_connected()
        letter = letter.upper()
        axis_id = {"X": 1, "Y": 2, "Z": 3}.get(letter)
        if axis_id is None or abs(delta) < 1e-9:
            return
        if self._reload_limits():
            self._notify()
        axis = letter.lower()
        if self.s.position is None:
            raise BridgeError(f"Must home {letter} axis first (use G28)")
        current = float(self.s.position.get(axis, 0.0))
        target = current + float(delta)
        self._check_axis_target(letter, target)
        result = await self.client.move_axis(axis_id, 1 if delta > 0 else 0, abs(float(delta)))
        if result is not None and result.get("state") == "failed":
            raise BridgeError(f"Printer refused move: {result.get('msg') or result.get('code')}")
        self.s.position[axis] = round(target, 3)

    # -- print prompt (native Mainsail/Fluidd action:prompt_* dialog) --
    def _respond(self, text: str) -> None:
        cb = self.on_gcode_response
        if cb is not None:
            try:
                cb(str(text))
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _prompt_text(value: Any) -> str:
        return " ".join(str(value or "").split()).replace("|", "/")

    def _emit_print_prompt(self) -> None:
        pending = self._pending_print
        if not pending:
            return
        filename = str(pending.get("filename") or "")
        chosen = pending.get("options") or {}
        self._respond("// action:prompt_begin Start print")
        self._respond("// action:prompt_text " + self._prompt_text("File: " + filename))
        pa_manual = self._pa_manual_value()
        if pa_manual is not None:
            self._respond("// action:prompt_text PA: %.4g (manual)" % pa_manual)
        else:
            self._respond("// action:prompt_text PA: Auto")
        self._respond(
            "// action:prompt_text Click a calibration to toggle it for this print, then Start."
        )
        public = self.print_options.public(self.s.features)
        for opt in public.get("options") or []:
            if not opt.get("supported"):
                continue
            oid = str(opt["id"])
            state = "ON" if chosen.get(oid) else "off"
            label = self._prompt_text("%s: %s" % (opt.get("label") or oid, state))
            self._respond(
                "// action:prompt_button %s|KOBRA_PRINT_OPTION OPTION=%s" % (label, oid)
            )
        self._respond("// action:prompt_footer_button Start|KOBRA_PRINT_CONFIRM|primary")
        self._respond("// action:prompt_footer_button Cancel|KOBRA_PRINT_CANCEL|error")
        self._respond("// action:prompt_show")

    def _clear_pending_prompt(self, emit_end: bool = True) -> None:
        if self._pending_print is None:
            return
        self._pending_print = None
        if emit_end:
            self._respond("// action:prompt_end")

    async def open_print_prompt(
        self,
        filename: str,
        base_url: str,
        options: dict[str, Any] | None = None,
    ) -> None:
        rel = sanitize_relpath(filename)
        if not self.gcode.exists(rel):
            if self._remote_rel(rel) is None:
                raise GcodeError(f"Unknown file: {rel}")
            entry = await self.remote_entry(rel)
            if entry is None or entry.get("is_dir"):
                raise GcodeError(f"Unknown file on printer: {rel}")
        chosen = self.print_options.resolve_options(self.s.features, options)
        self._pending_print = {
            "filename": rel,
            "base_url": base_url,
            "options": chosen,
        }
        log.info("[%s] menu print prompt for %s", self.config.id, rel)
        self._emit_print_prompt()

    def _prompt_toggle_option(self, kv: dict[str, str]) -> None:
        pending = self._pending_print
        if not pending:
            return
        oid = str(kv.get("OPTION") or "").strip().strip("\"'")
        if not oid:
            return
        if "VALUE" in kv:
            pending["options"][oid] = bool(_num(kv.get("VALUE"), 0))
        else:
            pending["options"][oid] = not bool(pending["options"].get(oid))
        self._emit_print_prompt()

    async def _prompt_confirm_print(self) -> None:
        pending = self._pending_print
        if not pending:
            self._respond("!! No pending print to start")
            return
        self._pending_print = None
        self._respond("// action:prompt_end")
        filename = str(pending["filename"])
        base_url = str(pending.get("base_url") or "")
        options = dict(pending.get("options") or {})
        try:
            await self.start_print(filename, base_url, options=options)
        except (GcodeError, BridgeError, BridgeOfflineError) as e:
            log.warning("[%s] prompt print start failed: %s", self.config.id, e)
            self._respond("!! Failed to start print: %s" % e)
        except Exception as e:  # noqa: BLE001
            log.warning("[%s] prompt print start failed: %s", self.config.id, e)
            self._respond("!! Failed to start print: %s" % e)

    def _prompt_cancel_print(self) -> None:
        if self._pending_print is not None:
            log.info("[%s] menu print prompt cancelled", self.config.id)
        self._clear_pending_prompt(emit_end=True)

    def _handle_option_macro(self, cmd: str, kv: dict[str, str]) -> None:
        if cmd == MODE_MACRO_NAME:
            mode = "auto" if self.print_options.mode == "menu" else "menu"
            for key in ("VALUE", "MODE", "ENABLE", "STATE", "ON"):
                if key in kv:
                    raw = str(kv[key]).strip().strip("\"'").lower()
                    if raw in ("menu", "1", "true", "on", "yes"):
                        mode = "menu"
                    elif raw in ("auto", "0", "false", "off", "no"):
                        mode = "auto"
                    elif raw:
                        self._respond("!! Use VALUE=0 (Auto) or VALUE=1 (Menu)")
                        return
                    break
            self.print_options.update({"mode": mode})
            self._notify()
            self._respond("Print options mode: %s" % ("Menu" if mode == "menu" else "Auto"))
            return
        oid = OPTION_MACRO_TO_ID.get(cmd)
        if not oid:
            return
        public = self.print_options.public(self.s.features)
        opt = next((o for o in public.get("options") or [] if o.get("id") == oid), None)
        if opt is not None and not opt.get("supported"):
            self._respond("!! %s is not supported by this printer" % oid)
            return
        value: bool | None = None
        for key in ("VALUE", "ENABLE", "STATE", "ON"):
            if key in kv:
                raw = str(kv[key]).strip().strip("\"'").lower()
                if raw in ("1", "true", "on", "yes"):
                    value = True
                elif raw in ("0", "false", "off", "no"):
                    value = False
                elif raw:
                    self._respond("!! Use VALUE=0 or VALUE=1")
                    return
                break
        if value is None:
            value = not bool(self.print_options.toggles().get(oid))
        self.print_options.update({"toggles": {oid: bool(value)}})
        self._notify()
        label = str((opt or {}).get("label") or oid)
        self._respond("%s: %s" % (label, "ON" if value else "off"))

    async def exec_gcode(self, script: str) -> str:
        if self._reload_limits():
            self._notify()
        relative = False
        for raw_line in (script or "").splitlines():
            line = raw_line.split(";", 1)[0].strip()
            if not line:
                continue
            parts = line.split(None, 1)
            cmd = parts[0].upper()
            args = parts[1] if len(parts) > 1 else ""
            kv = {k.upper(): v for k, v in re.findall(r"([A-Za-z_][A-Za-z0-9_]*)=([^\s]+)", args)}

            if cmd in ("PAUSE", "M25", "M600", "M601"):
                await self.pause()
            elif cmd in ("RESUME", "M24"):
                await self.resume()
            elif cmd in ("CANCEL_PRINT", "ABORT", "M524"):
                await self.cancel()
            elif cmd in ("M0", "M1"):
                await self.cancel()
            elif cmd in ("M104", "M109"):
                temp = _first_number(args, "S")
                if temp is not None:
                    self.set_temperature(nozzle=temp)
            elif cmd in ("M140", "M190"):
                temp = _first_number(args, "S")
                if temp is not None:
                    self.set_temperature(bed=temp)
            elif cmd == "M141":
                temp = _first_number(args, "S")
                if temp is not None:
                    self.set_temperature(bed=temp)
            elif cmd == "M106":
                s = _first_number(args, "S")
                pct = (s if s is not None else 255.0) / 255.0 * 100.0
                self.set_fan(pct)
            elif cmd == "M107":
                self.set_fan(0)
            elif cmd == "M220":
                s = _first_number(args, "S")
                if s is not None:
                    self.set_speed_factor(s / 100.0)
            elif cmd == "SET_HEATER_TEMPERATURE":
                heater = str(kv.get("HEATER", "")).lower()
                target = _to_float(kv.get("TARGET"))
                if target is not None:
                    if heater == "extruder":
                        self.set_temperature(nozzle=target)
                    elif heater in ("heater_bed", "bed"):
                        self.set_temperature(bed=target)
            elif cmd == "SET_FAN_SPEED":
                speed = _to_float(kv.get("SPEED"))
                fan = str(kv.get("FAN", "fan")).lower()
                if speed is not None and fan in ("fan", "fan0"):
                    self.set_fan(speed * 100.0)
            elif cmd == "SET_PIN":
                pin = str(kv.get("PIN", "")).strip("\"'").lower()
                value = _to_float(kv.get("VALUE"))
                if pin in (LIGHT_PIN_NAME, "light", "camera_light") and value is not None:
                    if value <= 0:
                        self.set_light(False, 0)
                    else:
                        # Mainsail/Fluidd send Klipper's 0..1 scale; accept 1..100 too.
                        pct = value * 100.0 if value <= 1.0 else value
                        self.set_light(True, pct)
            elif cmd == "SET_PRESSURE_ADVANCE":
                adv = _to_float(kv.get("ADVANCE"))
                smooth = _to_float(kv.get("SMOOTH_TIME"))
                if adv is not None or smooth is not None:
                    self._set_pressure_advance(adv, "user", smooth_time=smooth)
            elif cmd == "M900":
                k = _first_number(args, "K")
                if k is not None:
                    self._set_pressure_advance(k, "user")
            elif cmd == "RESPOND":
                msg = str(kv.get("MSG", "")).strip().strip("\"'")
                if msg:
                    if msg.startswith("action:prompt_end"):
                        self._pending_print = None
                    self._respond("// " + msg)
            elif cmd == "M118":
                msg = args.strip().strip("\"'")
                if msg:
                    self._respond(msg)
            elif cmd == "KOBRA_PRINT_OPTION":
                self._prompt_toggle_option(kv)
            elif cmd == "KOBRA_PRINT_CONFIRM":
                await self._prompt_confirm_print()
            elif cmd == "KOBRA_PRINT_CANCEL":
                self._prompt_cancel_print()
            elif cmd in OPTION_MACRO_TO_ID or cmd == MODE_MACRO_NAME:
                self._handle_option_macro(cmd, kv)
            elif cmd == PA_AUTO_MACRO_NAME:
                self.clear_manual_pressure_advance()
                self._respond("Pressure Advance: Auto")
            elif cmd == "TURN_OFF_HEATERS":
                self.set_temperature(nozzle=0, bed=0)
            elif cmd in ("RESTART", "FIRMWARE_RESTART"):
                firmware = cmd == "FIRMWARE_RESTART"
                if self.on_klippy_restart is not None:
                    self.on_klippy_restart(firmware)
                self._respond("// Firmware restart" if firmware else "// Klipper restart")
            elif cmd == "M112":
                await self.emergency_stop()
            elif cmd == "EXCLUDE_OBJECT_RESET":
                self.exclude_object_reset()
            elif cmd == "EXCLUDE_OBJECT":
                try:
                    tokens = shlex.split(args)
                except ValueError:
                    tokens = args.split()
                name = ""
                for tok in tokens:
                    if tok.upper().startswith("NAME="):
                        name = tok.split("=", 1)[1].strip("\"'")
                        break
                await self.exclude_object(name)
            elif cmd == "MMU_GATE_MAP":
                self._handle_mmu_gate_map(args)
            elif cmd.startswith("MMU_"):
                await self._handle_mmu_gcode(cmd, kv)
            elif cmd == "G28":
                letters = "".join(c for c in args.upper() if c in "XYZ")
                await self.home(letters or "XYZ")
            elif cmd == "G90":
                relative = False
            elif cmd == "G91":
                relative = True
            elif cmd in ("G0", "G1"):
                await self._gcode_move(args, relative)
            elif cmd == "M84":
                self.disable_steppers()
            elif cmd in ("TEMPERATURE_WAIT", "SET_GCODE_OFFSET", "SET_PRINT_STATS_INFO", "SET_RETRACTION"):
                pass
            else:
                log.debug("[%s] ignoring G-code: %s", self.config.id, line)
        return "ok"

    # -- MMU / filament feed (Happy Hare command compatibility) --------
    def _mmu_slot(self, global_index: int) -> dict[str, Any] | None:
        for slot in self.s.ams_slots:
            try:
                if int(slot.get("global_index", -1)) == int(global_index):
                    return slot
            except (TypeError, ValueError):
                continue
        return None

    def _mmu_gate_arg(self, kv: dict[str, str], default: int = -1) -> int:
        for key in ("GATE", "TOOL"):
            if key in kv:
                try:
                    return int(float(str(kv[key]).strip("\"'")))
                except ValueError:
                    pass
        return default

    def _mmu_default_gate(self) -> int:
        sel = int(self.s.ams_selected_gate)
        if sel >= 0 and self._mmu_slot(sel) is not None:
            return sel
        loaded = int(self.s.ams_loaded_slot)
        if loaded >= 0 and self._mmu_slot(loaded) is not None:
            return loaded
        for slot in sorted(self.s.ams_slots, key=lambda x: int(x.get("global_index", 0))):
            if int(slot.get("status", 0)) == SLOT_STATUS_OCCUPIED:
                return int(slot.get("global_index", -1))
        return -1

    def _mmu_send_feed(self, gate: int, feed_type: int) -> bool:
        slot = self._mmu_slot(gate)
        if slot is None:
            log.info("[%s] MMU: no slot %s", self.config.id, gate)
            return False
        if not self.client.connected:
            raise BridgeOfflineError(self.s.connection_error or "Printer is offline")
        box_id = int(slot.get("box_id", -1))
        local_slot = int(slot.get("index", 0))
        self.client.feed_filament(box_id, local_slot, feed_type)
        if feed_type == 1:
            self.s.ams_selected_gate = gate
            self.s.ams_action = "Loading"
        elif feed_type == 2:
            self.s.ams_action = "Unloading"
        log.info(
            "[%s] MMU feed type=%d gate=%d (box=%d slot=%d)",
            self.config.id,
            feed_type,
            gate,
            box_id,
            local_slot,
        )
        self._notify()
        return True

    # -- MMU gate map (Mainsail/Fluidd "Edit gate map") ----------------
    GATE_FIELDS = ("status", "material", "color", "name", "temp", "spool_id", "speed_override")
    GATE_FIELD_ALIASES = {
        "STATUS": "status",
        "AVAILABLE": "status",
        "SPOOLID": "spool_id",
        "SPOOL_ID": "spool_id",
        "MATERIAL": "material",
        "TYPE": "material",
        "COLOR": "color",
        "NAME": "name",
        "FILAMENT_NAME": "name",
        "TEMP": "temp",
        "TEMPERATURE": "temp",
        "SPEED": "speed_override",
        "SPEED_OVERRIDE": "speed_override",
    }

    def _gate_map_path(self) -> Path:
        return self.data_dir / f"gate-map-{self.config.id}.json"

    def _load_gate_edits(self) -> None:
        path = self._gate_map_path()
        if not path.exists():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return
        gates = raw.get("gates") if isinstance(raw, dict) else None
        if not isinstance(gates, dict):
            return
        for key, fields in gates.items():
            try:
                gate = int(key)
            except (TypeError, ValueError):
                continue
            if not isinstance(fields, dict):
                continue
            clean: dict[str, Any] = {}
            for name, value in fields.items():
                field = self.GATE_FIELD_ALIASES.get(str(name).upper())
                if field is None and str(name).lower() in self.GATE_FIELDS:
                    field = str(name).lower()
                if field is None:
                    continue
                norm = self._normalize_gate_value(field, value)
                if norm is not None:
                    clean[field] = norm
            if clean:
                self._gate_edits[gate] = clean

    def _save_gate_edits(self) -> None:
        path = self._gate_map_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "gates": {
                str(gate): dict(fields)
                for gate, fields in sorted(self._gate_edits.items())
                if fields
            }
        }
        fd, tmp = tempfile.mkstemp(prefix=".gate-map-", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, path)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass

    @staticmethod
    def _normalize_gate_value(field: str, raw: Any) -> Any | None:
        if field == "status":
            if isinstance(raw, bool):
                return 1 if raw else 0
            text = str(raw).strip().lower()
            if text in ("available", "true", "on", "yes"):
                return 1
            if text in ("empty", "false", "off", "no"):
                return 0
            if text == "unknown":
                return -1
            try:
                val = int(round(float(text)))
            except (TypeError, ValueError):
                return None
            if val < 0:
                return -1
            return 1 if val > 0 else 0
        if field == "material":
            return str(raw).strip()
        if field == "color":
            text = str(raw).strip()
            if not text:
                return ""
            rgb = parse_hex_color(text)
            return _hex(rgb) if rgb is not None else None
        if field == "name":
            return str(raw).strip()
        if field == "temp":
            try:
                return int(round(float(raw)))
            except (TypeError, ValueError):
                return None
        if field == "spool_id":
            try:
                return int(round(float(raw)))
            except (TypeError, ValueError):
                return None
        if field == "speed_override":
            try:
                return max(10, min(150, int(round(float(raw)))))
            except (TypeError, ValueError):
                return None
        return None

    @staticmethod
    def _base_gate_fields(slot: dict[str, Any]) -> dict[str, Any]:
        occupied = int(slot.get("status", 0)) == SLOT_STATUS_OCCUPIED
        gate = int(slot.get("global_index", 0))
        rgb = _rgb(slot.get("color"))
        return {
            "status": 1 if occupied else 0,
            "material": str(slot.get("type") or "") if occupied else "",
            "color": _hex(rgb) if occupied else "",
            "name": f"Slot {gate + 1}" if occupied else "",
            "temp": 210 if occupied else 0,
            "spool_id": -1,
            "speed_override": 100,
            "slot_status": int(slot.get("status", 0)),
            "color_rgb": rgb,
        }

    def _effective_gate(
        self, gate: int, slot: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        base = self._gate_base.get(gate)
        if base is None:
            if slot is None:
                slot = self._mmu_slot(gate)
            if slot is None:
                return {}
            base = self._base_gate_fields(slot)
        edit = self._gate_edits.get(gate) or {}
        eff: dict[str, Any] = {
            "status": int(edit.get("status", base["status"])),
            "material": str(edit.get("material", base["material"]) or ""),
            "color": str(edit.get("color", base["color"]) or ""),
            "name": str(edit.get("name", base["name"]) or ""),
            "temp": int(edit.get("temp", base["temp"])),
            "spool_id": int(edit.get("spool_id", base["spool_id"])),
            "speed_override": int(edit.get("speed_override", base["speed_override"])),
        }
        rgb = parse_hex_color(eff["color"]) if eff["color"] else None
        eff["color_rgb"] = (
            rgb if rgb is not None else (list(base["color_rgb"]) if eff["color"] else [0, 0, 0])
        )
        return eff

    def _apply_gate_edits_to_slots(self, slots: list[dict[str, Any]]) -> None:
        for slot in slots:
            gate = int(slot.get("global_index", -1))
            base = self._gate_base.get(gate)
            if base is None:
                continue
            edit = self._gate_edits.get(gate) or {}
            eff = self._effective_gate(gate, slot)
            if "status" in edit:
                status = int(eff.get("status", 0))
                if status > 0:
                    slot["status"] = SLOT_STATUS_OCCUPIED
                elif status == 0:
                    slot["status"] = 4
                else:
                    slot["status"] = base["slot_status"]
            else:
                slot["status"] = base["slot_status"]
            slot["type"] = eff["material"]
            slot["color"] = list(eff["color_rgb"])

    def _refresh_gate_slots(self) -> None:
        if self.s.ams_slots:
            self._apply_gate_edits_to_slots(self.s.ams_slots)

    def _apply_gate_fields(self, changes: dict[int, dict[str, Any]]) -> bool:
        changed = False
        push: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for gate, raw_fields in changes.items():
            slot = self._mmu_slot(gate)
            if slot is None:
                continue
            base = self._gate_base.get(gate)
            if base is None:
                base = self._base_gate_fields(slot)
                self._gate_base[gate] = base
            before = self._effective_gate(gate, slot)
            old_edit = self._gate_edits.get(gate) or {}
            new_edit = dict(old_edit)
            for raw_field, raw_value in raw_fields.items():
                field = self.GATE_FIELD_ALIASES.get(str(raw_field).upper())
                if field is None and str(raw_field).lower() in self.GATE_FIELDS:
                    field = str(raw_field).lower()
                if field is None:
                    continue
                value = self._normalize_gate_value(field, raw_value)
                if value is None:
                    continue
                if value == base[field]:
                    new_edit.pop(field, None)
                else:
                    new_edit[field] = value
            if new_edit != old_edit:
                changed = True
                if new_edit:
                    self._gate_edits[gate] = new_edit
                else:
                    self._gate_edits.pop(gate, None)
            after = self._effective_gate(gate, slot)
            if (before.get("material"), before.get("color_rgb")) != (
                after.get("material"),
                after.get("color_rgb"),
            ):
                push.append((after, slot))
        if changed:
            self._save_gate_edits()
        self._refresh_gate_slots()
        if (
            push
            and self.client.connected
            and self.s.print_state not in ("printing", "paused")
        ):
            for eff, slot in push:
                material = str(eff.get("material") or "")
                if not material:
                    continue
                try:
                    self.client.set_slot_info(
                        int(slot.get("box_id", -1)),
                        int(slot.get("index", 0)),
                        material,
                        list(eff.get("color_rgb") or [0, 0, 0]),
                    )
                except Exception:  # noqa: BLE001
                    pass
        if changed or push:
            self._notify()
        return changed

    @staticmethod
    def _parse_mmu_gate_args(args: str) -> dict[str, str]:
        try:
            tokens = shlex.split(args, posix=True)
        except ValueError:
            tokens = []
            for match in re.finditer(
                r"[A-Za-z_][A-Za-z0-9_]*=(?:\"[^\"]*\"|'[^']*'|\S+)", args
            ):
                token = match.group(0)
                key, value = token.split("=", 1)
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                tokens.append(f"{key}={value}")
        kv: dict[str, str] = {}
        for token in tokens:
            if "=" not in token:
                continue
            key, value = token.split("=", 1)
            kv[key.upper()] = value.strip()
        return kv

    @staticmethod
    def _parse_gate_map(text: str) -> dict[int, dict[str, Any]]:
        raw = str(text or "").strip()
        data: Any = None
        try:
            data = ast.literal_eval(raw)
        except (ValueError, SyntaxError):
            try:
                normalised = re.sub(r"([{,]\s*)(\d+)\s*:", r'\1"\2":', raw)
                normalised = normalised.replace("'", '"')
                data = json.loads(normalised)
            except Exception:  # noqa: BLE001
                data = None
        out: dict[int, dict[str, Any]] = {}
        if isinstance(data, dict):
            for key, value in data.items():
                try:
                    gate = int(key)
                except (TypeError, ValueError):
                    continue
                if isinstance(value, dict):
                    out[gate] = dict(value)
        return out

    def _handle_mmu_gate_map(self, args: str) -> None:
        kv = self._parse_mmu_gate_args(args)
        quiet = str(kv.get("QUIET", "")).strip().lower() in ("1", "true", "yes")
        if str(kv.get("RESET", "")).strip().lower() in ("1", "true", "yes"):
            if self._gate_edits:
                self._gate_edits = {}
                self._save_gate_edits()
            self._refresh_gate_slots()
            self._notify()
            if self.client.connected:
                self.client.send("multiColorBox", "getInfo")
            return
        if "MAP" in kv:
            changes = self._parse_gate_map(kv.get("MAP", ""))
            if not changes:
                if not quiet:
                    self._respond("!! MMU_GATE_MAP: could not parse MAP")
                return
            self._apply_gate_fields(changes)
            return
        gate = self._mmu_gate_arg(kv, -1)
        if gate < 0:
            if not quiet:
                self._respond("!! MMU_GATE_MAP: GATE is required")
            return
        fields = {key: value for key, value in kv.items() if key in self.GATE_FIELD_ALIASES}
        if not fields:
            return
        self._apply_gate_fields({gate: fields})

    async def _handle_mmu_gcode(self, cmd: str, kv: dict[str, str]) -> None:
        cmd = cmd.upper()
        if cmd == "MMU_SELECT":
            if str(kv.get("BYPASS", "0")).strip().lower() in ("1", "true", "yes"):
                self.s.ams_selected_gate = -1
            else:
                gate = self._mmu_gate_arg(kv, self._mmu_default_gate())
                if gate >= 0 and self._mmu_slot(gate) is not None:
                    self.s.ams_selected_gate = gate
            self._notify()
            return
        if cmd == "MMU_PRELOAD":
            gate = self._mmu_gate_arg(kv, self._mmu_default_gate())
            if gate >= 0 and gate != self.s.ams_loaded_slot:
                self._mmu_send_feed(gate, 1)
            return
        if cmd == "MMU_LOAD":
            gate = self._mmu_gate_arg(kv, self._mmu_default_gate())
            if gate >= 0 and gate != self.s.ams_loaded_slot:
                self._mmu_send_feed(gate, 1)
            return
        if cmd == "MMU_UNLOAD":
            gate = self._mmu_gate_arg(kv, -1)
            if gate < 0:
                gate = int(self.s.ams_loaded_slot)
            if gate >= 0:
                if self.s.ams_loaded_slot < 0 and "GATE" not in kv and "TOOL" not in kv:
                    return
                self._mmu_send_feed(gate, 2)
            return
        if cmd == "MMU_EJECT":
            gate = self._mmu_gate_arg(kv, -1)
            if self.s.ams_loaded_slot >= 0:
                gate = int(self.s.ams_loaded_slot)
            elif gate < 0:
                gate = self._mmu_default_gate()
            if gate >= 0:
                self._mmu_send_feed(gate, 2)
            return
        if cmd == "MMU_CHANGE_TOOL":
            gate = self._mmu_gate_arg(kv, self._mmu_default_gate())
            if gate < 0 or gate == self.s.ams_loaded_slot:
                return
            self.s.ams_selected_gate = gate
            self._notify()
            task = asyncio.create_task(self._mmu_change_tool_task(gate), name=f"mmu-tool-{gate}")
            self._mmu_tasks.add(task)
            task.add_done_callback(self._mmu_tasks.discard)
            return
        if cmd in ("MMU_CHECK_GATE", "MMU_CHECK_GATES"):
            if self.client.connected:
                self.client.send("multiColorBox", "getInfo")
            return
        if cmd == "MMU_RECOVER":
            gate = self._mmu_gate_arg(kv, self._mmu_default_gate())
            if gate >= 0 and self._mmu_slot(gate) is not None:
                self.s.ams_selected_gate = gate
                loaded_flag = str(kv.get("LOADED", "")).strip()
                if loaded_flag in ("1", "true"):
                    if self.s.ams_loaded_slot != gate:
                        self._mmu_send_feed(gate, 1)
                elif loaded_flag in ("0", "false"):
                    if self.s.ams_loaded_slot >= 0:
                        self._mmu_send_feed(int(self.s.ams_loaded_slot), 2)
            self._notify()
            return
        if cmd == "MMU_UNLOCK":
            self.s.ams_action = ""
            if self.client.connected:
                self.client.send("multiColorBox", "getInfo")
            self._notify()
            return
        # Other Happy Hare commands (grip/release/home/servo/settings/etc.)
        # are harmlessly accepted so the MMU panel does not stall on them.
        log.debug("[%s] MMU command ignored: %s", self.config.id, cmd)

    async def _mmu_change_tool_task(self, gate: int) -> None:
        try:
            loaded = int(self.s.ams_loaded_slot)
            if loaded >= 0 and loaded != gate:
                self._mmu_send_feed(loaded, 2)
                await asyncio.sleep(2.0)
            if self.client.connected:
                self._mmu_send_feed(gate, 1)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("[%s] MMU_CHANGE_TOOL failed: %s", self.config.id, e)

    async def _gcode_move(self, args: str, relative: bool) -> None:
        if self._reload_limits():
            self._notify()
        requested = [
            (letter, _first_number(args, letter))
            for letter in ("X", "Y", "Z")
            if _first_number(args, letter) is not None
        ]
        if not requested:
            return
        if self.s.position is None:
            raise BridgeError(f"Must home {requested[0][0]} axis first (use G28)")
        # Validate every axis before sending any move so a bad target cannot
        # leave the toolhead partially moved.
        moves: list[tuple[str, float]] = []
        for letter, value in requested:
            assert value is not None
            axis = letter.lower()
            current = float(self.s.position.get(axis, 0.0))
            target = current + value if relative else value
            self._check_axis_target(letter, target)
            delta = target - current
            if abs(delta) > 1e-6:
                moves.append((letter, delta))
        for letter, delta in moves:
            await self.move_axis(letter, delta)

    # -- printer-resident files ----------------------------------------
    def _remote_rel(self, filename: str) -> str | None:
        try:
            rel = sanitize_relpath(filename)
        except GcodeError:
            return None
        if rel == REMOTE_VIRTUAL_DIR:
            return ""
        prefix = REMOTE_VIRTUAL_DIR + "/"
        if rel.startswith(prefix):
            return rel[len(prefix) :]
        return None

    def _map_reported_filename(self, reported: str) -> str:
        stripped = reported.strip("/")
        if self._active_remote_ui:
            remote_rel = self._remote_rel(self._active_remote_ui) or ""
            base = remote_rel.rsplit("/", 1)[-1]
            if stripped in (remote_rel, base) or reported == "/" + remote_rel:
                return self._active_remote_ui
        elif self._active_local_ui:
            cur = self._active_local_ui.strip("/")
            base = cur.rsplit("/", 1)[-1]
            if stripped in (cur, base) or reported == "/" + cur:
                return self._active_local_ui
        return reported

    async def remote_list(
        self, subpath: str = "", force: bool = False
    ) -> list[dict[str, Any]] | None:
        sub = subpath.strip("/")
        cached = self._remote_cache.get(sub)
        now = time.time()
        if cached and not force and now - cached[0] < 5.0:
            return cached[1]
        if not self.client.connected:
            return cached[1] if cached else None
        wire = "/" if not sub else "/" + sub
        payload = await self.wait_file_action(
            "listLocal", lambda: self.client.list_local_files(wire), timeout=6.0
        )
        if not payload or payload.get("state") == "failed":
            return cached[1] if cached else None
        d = payload.get("data") or {}
        records = d.get("records") if isinstance(d, dict) else None
        out: list[dict[str, Any]] = []
        for r in records if isinstance(records, list) else []:
            if not isinstance(r, dict):
                continue
            name = str(r.get("filename") or "").strip("/")
            if not name or "/" in name:
                continue
            ts = _num(r.get("timestamp"), 0.0)
            if ts > 1e11:
                ts /= 1000.0
            out.append(
                {
                    "filename": name,
                    "is_dir": bool(r.get("is_dir")),
                    "size": int(_num(r.get("size"), 0)),
                    "modified": ts,
                }
            )
        out.sort(key=lambda e: (not e["is_dir"], e["filename"].lower()))
        self._remote_cache[sub] = (time.time(), out)
        return out

    async def remote_entry(self, filename: str) -> dict[str, Any] | None:
        rel = self._remote_rel(filename)
        if not rel:
            return None
        sub, name = rel.rsplit("/", 1) if "/" in rel else ("", rel)
        entries = await self.remote_list(sub)
        for entry in entries or []:
            if entry["filename"] == name:
                return entry
        return None

    def _thumbnail_descriptor(self, rel: str, b64: str) -> list[dict[str, Any]]:
        """Decode a base64 PNG, cache it and return Moonraker thumbnail entries."""
        try:
            png = base64.b64decode(b64)
        except Exception:  # noqa: BLE001
            return []
        info = png_info(png)
        if not info:
            return []
        self._cache_thumbnail(rel, b64)
        rel_path = f".thumbs/{thumb_name(rel)}"
        width, height = info
        entries: list[dict[str, Any]] = []
        # Mainsail's file list only shows a preview when the metadata carries a
        # 30..64 px thumbnail (and its hover preview wants >=128 px). The Kobra
        # printer returns a single 260 px preview, so point a synthetic small
        # entry at the same cached PNG; the UI scales it down to 32 px.
        if not (30 <= width <= 64 and 30 <= height <= 64):
            entries.append(
                {"width": 48, "height": 48, "size": len(png), "relative_path": rel_path}
            )
        entries.append(
            {
                "width": width,
                "height": height,
                "size": len(png),
                "relative_path": rel_path,
            }
        )
        return entries

    async def _ensure_remote_thumbnail(self, remote_rel: str, timeout: float = 2.0) -> str:
        """Return base64 thumbnail for a printer file, requesting fileDetails if needed."""
        norm = remote_rel.strip("/")
        if not norm or not self.client.connected:
            return ""
        for key in (norm, "/" + norm):
            if key in self._printer_thumbs:
                return self._printer_thumbs[key]
        if self._detail_sem is None:
            self._detail_sem = asyncio.Semaphore(6)
        async with self._detail_sem:
            for key in (norm, "/" + norm):
                if key in self._printer_thumbs:
                    return self._printer_thumbs[key]
            fut = self._detail_waiters.get(norm)
            if fut is None or fut.done():
                fut = asyncio.get_running_loop().create_future()
                self._detail_waiters[norm] = fut
                self.client.request_file_details("/" + norm)
            try:
                thumb = await asyncio.wait_for(asyncio.shield(fut), timeout=timeout)
            except asyncio.TimeoutError:
                thumb = ""
                if self._detail_waiters.get(norm) is fut:
                    self._detail_waiters.pop(norm, None)
            return str(thumb or self._printer_thumbs.get(norm) or self._printer_thumbs.get("/" + norm) or "")

    async def remote_metadata(
        self, filename: str, entry: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        rel = sanitize_relpath(filename)
        remote_rel = self._remote_rel(rel) or ""
        if entry is None:
            entry = await self.remote_entry(rel)
        if entry is None and remote_rel:
            sub, name = remote_rel.rsplit("/", 1) if "/" in remote_rel else ("", remote_rel)
            entries = await self.remote_list(sub, force=True)
            entry = next((e for e in (entries or []) if e["filename"] == name), None)
        size = int(entry["size"]) if entry else 1
        modified = float(entry["modified"]) if entry else time.time()
        b64 = ""
        for key in (rel, "/" + rel, remote_rel, "/" + remote_rel):
            if key in self._printer_thumbs:
                b64 = self._printer_thumbs[key]
                break
        if not b64:
            cached_png = self.gcode.thumbnail_for(rel)
            if cached_png:
                b64 = base64.b64encode(cached_png).decode("ascii")
        if not b64 and remote_rel:
            b64 = await self._ensure_remote_thumbnail(remote_rel)
        thumbs = self._thumbnail_descriptor(rel, b64) if b64 else []
        return {
            "filename": rel,
            "size": size,
            "modified": modified,
            "created": modified,
            "estimated_time": None,
            "layer_height": None,
            "first_layer_height": None,
            "layer_count": None,
            "object_height": None,
            "filament_total": None,
            "filament_weight_total": None,
            "filaments": [],
            "objects": list(self._file_objects.get(remote_rel.strip("/"), [])),
            "thumbnails": thumbs,
        }

    async def remote_delete(self, filename: str) -> None:
        rel = self._remote_rel(filename)
        if not rel:
            raise GcodeError("Invalid printer file path")
        if "/" in rel:
            sub, name = rel.rsplit("/", 1)
            wire_path = "/" + sub
        else:
            name, wire_path = rel, "/"
        if not self.client.connected:
            raise BridgeOfflineError(self.s.connection_error or "Printer is offline")
        payload = await self.wait_file_action(
            "deleteBatch",
            lambda: self.client.delete_local_files([name], wire_path),
            timeout=10.0,
        )
        if payload is None:
            raise BridgeError("No response from printer to deleteBatch")
        code = payload.get("code")
        if payload.get("state") == "failed" or (code is not None and int(_num(code, 0)) not in (0, 200)):
            raise BridgeError(
                f"Printer refused to delete {name} (code {code}): {payload.get('msg') or ''}".strip()
            )
        self._remote_cache.clear()

    # -- upload / print ------------------------------------------------
    async def wait_file_action(self, action: str, send: Callable[[], None], timeout: float = 8.0) -> dict[str, Any] | None:
        lock = self._file_queue.setdefault(action, asyncio.Lock())
        async with lock:
            fut: asyncio.Future = asyncio.get_running_loop().create_future()
            self._file_waiters[action] = fut
            send()
            try:
                return await asyncio.wait_for(fut, timeout=timeout)
            except asyncio.TimeoutError:
                return None
            finally:
                if self._file_waiters.get(action) is fut:
                    self._file_waiters.pop(action, None)

    async def upload_and_print(
        self, filename: str, data: bytes, print_now: bool, base_url: str
    ) -> str:
        rel = self.gcode.save(filename, data)
        self.ensure_connected()
        await self._push_to_printer(rel, data)
        if print_now:
            await self.start_print(rel, base_url)
        return rel

    async def _push_to_printer(self, rel: str, data: bytes) -> None:
        remote_name = rel.rsplit("/", 1)[-1]
        log.info("[%s] uploading %s (%d bytes) to printer", self.config.id, rel, len(data))
        try:
            result = await self.client.upload_gcode(remote_name, data)
        except KobraMqttError as e:
            log.warning("[%s] upload of %s failed: %s", self.config.id, rel, e)
            raise BridgeError(str(e)) from e
        log.info(
            "[%s] upload of %s finished: code=%s",
            self.config.id,
            rel,
            result.get("code") if isinstance(result, dict) else None,
        )
        self._last_upload = {
            "filename": rel,
            "md5": self.gcode.md5(rel),
            "size": len(data),
        }
        self.client.request_file_details(remote_name)

    async def _start_remote_print(
        self,
        ui_rel: str,
        options: dict[str, Any] | None = None,
    ) -> None:
        remote_rel = self._remote_rel(ui_rel)
        if not remote_rel:
            raise GcodeError(f"Unknown file: {ui_rel}")
        self.ensure_connected()
        entry = await self.remote_entry(ui_rel)
        if entry is None:
            sub, name = remote_rel.rsplit("/", 1) if "/" in remote_rel else ("", remote_rel)
            entries = await self.remote_list(sub, force=True)
            entry = next((e for e in (entries or []) if e["filename"] == name), None)
        if entry is None or entry.get("is_dir"):
            raise GcodeError(f"Unknown file on printer: {ui_rel}")
        folder, _, filename = remote_rel.rpartition("/")
        mapping = build_auto_ams_mapping(self.s.ams_slots, self.s.filament_mode)
        chosen = self.print_options.resolve_options(self.s.features, options)

        def flag(key: str) -> int:
            return 1 if chosen.get(key) else 0

        payload = {
            "taskid": "-1",
            "url": "",
            "filename": filename,
            "md5": "",
            "filepath": "/" + folder if folder else "/",
            "filetype": 1,
            "project_type": 1,
            "filesize": int(entry.get("size") or 0),
            "ams_settings": {"use_ams": len(mapping) > 0, "ams_box_mapping": mapping},
            "task_settings": {
                "auto_leveling": flag("auto_leveling"),
                "vibration_compensation": flag("vibration_compensation"),
                "flow_calibration": flag("flow_calibration"),
                "dry_mode": 0,
                "ai_settings": {"status": flag("ai_detection"), "count": 0, "type": 1},
                "timelapse": {"status": flag("timelapse"), "count": 0, "type": 64},
                "drying_settings": {"status": 0, "target_temp": 0, "duration": 0, "remain_time": 0},
                "model_objects_skip_parts": [],
            },
        }
        log.info(
            "[%s] print/start printer file %s (options=%s)",
            self.config.id,
            remote_rel,
            {k: v for k, v in chosen.items() if v},
        )
        previous_remote = self._active_remote_ui
        self._active_remote_ui = ui_rel
        try:
            result = await self.client.start_print(payload)
        except KobraMqttError as e:
            self._active_remote_ui = previous_remote
            log.warning("[%s] print/start %s failed: %s", self.config.id, remote_rel, e)
            raise BridgeError(str(e)) from e
        except Exception:
            self._active_remote_ui = previous_remote
            raise
        if result is None:
            self._active_remote_ui = previous_remote
            raise BridgeError("No response from printer to print/start")
        if result.get("state") == "failed" or (
            result.get("code") is not None and int(_num(result.get("code"), 0)) not in (0, 200)
        ):
            self._active_remote_ui = previous_remote
            raise BridgeError(
                f"Printer refused print/start (code {result.get('code')}): {result.get('msg') or ''}".strip()
            )
        self.s.filename = ui_rel
        self.s.file_ready = ""
        self.s.skipped_objects = []
        self.s.current_object = ""
        self.s.print_objects = list(self._file_objects.get(remote_rel.strip("/"), []))
        self.client.send("skip", "query_obj")
        taskid = ((result.get("data") or {}).get("taskid")) if isinstance(result.get("data"), dict) else None
        if taskid is not None:
            self.s.task_id = str(taskid)
        self.s.error_code = 0
        self.s.pause_msg = ""
        self.s.slicer_time_sec = 0.0
        remote_thumb = await self._ensure_remote_thumbnail(remote_rel)
        objs = self._file_objects.get(remote_rel.strip("/"))
        if objs:
            self.s.print_objects = list(objs)
        if remote_thumb:
            self._cache_thumbnail(ui_rel, remote_thumb)
        self.s.thumbnail = remote_thumb
        self.jobs.begin(ui_rel, None)
        self._notify()

    async def start_print(
        self,
        filename: str,
        base_url: str,
        options: dict[str, Any] | None = None,
    ) -> None:
        rel = sanitize_relpath(filename)
        self._clear_pending_prompt(emit_end=True)
        if not self.gcode.exists(rel):
            if self._remote_rel(rel) is not None:
                await self._start_remote_print(rel, options)
                return
            raise GcodeError(f"Unknown file: {rel}")
        self.ensure_connected()
        data = self.gcode.read_data(rel)
        md5 = self.gcode.md5(rel)
        size = len(data)
        if not self._last_upload or any(
            self._last_upload.get(k) != v
            for k, v in {"filename": rel, "md5": md5, "size": size}.items()
        ):
            await self._push_to_printer(rel, data)

        # Show the PA the slicer embedded in this G-code in Mainsail/Fluidd
        # before the print runs.
        self._apply_gcode_pressure_advance(rel)

        mapping = build_auto_ams_mapping(self.s.ams_slots, self.s.filament_mode)
        features = self.s.features
        chosen = self.print_options.resolve_options(features, options)

        def flag(key: str) -> int:
            return 1 if chosen.get(key) else 0

        folder, _, remote_name = rel.rpartition("/")
        payload = {
            "taskid": "-1",
            "url": "",
            "filename": remote_name,
            "md5": "",
            "filepath": "/" + folder if folder else "/",
            "filetype": 1,
            "project_type": 1,
            "filesize": size,
            "ams_settings": {"use_ams": len(mapping) > 0, "ams_box_mapping": mapping},
            "task_settings": {
                "auto_leveling": flag("auto_leveling"),
                "vibration_compensation": flag("vibration_compensation"),
                "flow_calibration": flag("flow_calibration"),
                "dry_mode": 0,
                "ai_settings": {"status": flag("ai_detection"), "count": 0, "type": 1},
                "timelapse": {"status": flag("timelapse"), "count": 0, "type": 64},
                "drying_settings": {"status": 0, "target_temp": 0, "duration": 0, "remain_time": 0},
                "model_objects_skip_parts": [],
            },
        }
        log.info(
            "[%s] print/start %s (ams slots=%d, options=%s)",
            self.config.id,
            rel,
            len(mapping),
            {k: v for k, v in chosen.items() if v},
        )
        previous_local = self._active_local_ui
        self._active_local_ui = rel
        try:
            result = await self.client.start_print(payload)
        except KobraMqttError as e:
            self._active_local_ui = previous_local
            log.warning("[%s] print/start %s failed: %s", self.config.id, rel, e)
            raise BridgeError(str(e)) from e
        except Exception:
            self._active_local_ui = previous_local
            raise
        if result is None:
            self._active_local_ui = previous_local
            raise BridgeError("No response from printer to print/start")
        if result.get("state") == "failed" or (
            result.get("code") is not None and int(_num(result.get("code"), 0)) not in (0, 200)
        ):
            self._active_local_ui = previous_local
            raise BridgeError(
                f"Printer refused print/start (code {result.get('code')}): {result.get('msg') or ''}".strip()
            )
        self.s.filename = rel
        self.s.file_ready = ""
        self.s.skipped_objects = []
        self.s.current_object = ""
        try:
            self.s.print_objects = list(self.gcode.metadata(rel).get("objects") or [])
        except Exception:  # noqa: BLE001
            self.s.print_objects = list(self._file_objects.get(rel.strip("/"), []))
        self.client.send("skip", "query_obj")
        taskid = ((result.get("data") or {}).get("taskid")) if isinstance(result.get("data"), dict) else None
        if taskid is not None:
            self.s.task_id = str(taskid)
        self.s.error_code = 0
        self.s.pause_msg = ""
        try:
            meta = self.gcode.metadata(rel)
            self.s.slicer_time_sec = float(meta.get("estimated_time") or 0)
        except Exception:  # noqa: BLE001
            self.s.slicer_time_sec = 0.0
        self.jobs.begin(rel, self.s.slicer_time_sec or None)
        self._notify()

    # -- file helpers for Moonraker -----------------------------------
    def file_metadata(self, filename: str) -> dict[str, Any]:
        meta = self.gcode.metadata(filename)
        if not meta.get("thumbnails"):
            b64 = self._printer_thumbs.get(filename) or (
                self.s.thumbnail if filename == self.s.filename else ""
            )
            if not b64:
                cached_png = self.gcode.thumbnail_for(sanitize_relpath(filename))
                if cached_png:
                    b64 = base64.b64encode(cached_png).decode("ascii")
            if b64:
                meta["thumbnails"] = self._thumbnail_descriptor(
                    sanitize_relpath(filename), b64
                )
        return meta

    def synthetic_file_metadata(self, filename: str) -> dict[str, Any]:
        """Metadata placeholder for files known to the printer but not in our library."""
        b64 = self._printer_thumbs.get(filename) or (
            self.s.thumbnail if filename == self.s.filename else ""
        )
        thumbs = (
            self._thumbnail_descriptor(sanitize_relpath(filename), b64) if b64 else []
        )
        return {
            "filename": filename,
            "size": 1,
            "modified": time.time(),
            "created": time.time(),
            "estimated_time": self.s.slicer_time_sec or None,
            "layer_height": None,
            "first_layer_height": None,
            "layer_count": self.s.total_layers or None,
            "object_height": None,
            "filament_total": None,
            "filament_weight_total": None,
            "filaments": [],
            "objects": list(self.s.skipped_objects),
            "thumbnails": thumbs,
        }

    def file_thumbnail(self, filename: str) -> bytes | None:
        b64 = self._printer_thumbs.get(filename) or (
            self.s.thumbnail if filename == self.s.filename else ""
        )
        if b64 and not self.gcode.thumbnail_for(filename):
            self._cache_thumbnail(filename, b64)
        return self.gcode.thumbnail_for(filename)

    # ------------------------------------------------------------------
    # Moonraker data model
    # ------------------------------------------------------------------
    def volume(self) -> dict[str, float]:
        lim = self.limits
        return {"x": float(lim.x_max), "y": float(lim.y_max), "z": float(lim.z_max)}

    def _calibration_macros(self) -> list[tuple[str, str, bool, str]]:
        """Native gcode_macro controls: (name, description, enabled, option id)."""
        public = self.print_options.public(self.s.features)
        toggles = self.print_options.toggles()
        out: list[tuple[str, str, bool, str]] = []
        for opt in public.get("options") or []:
            if not opt.get("supported"):
                continue
            oid = str(opt.get("id"))
            name = OPTION_MACRO_NAMES.get(oid)
            if not name:
                continue
            label = str(opt.get("label") or oid)
            out.append(
                (
                    name,
                    f"Toggle {label} for the next print (VALUE=0|1)",
                    bool(toggles.get(oid)),
                    oid,
                )
            )
        out.append(
            (
                MODE_MACRO_NAME,
                "Print options mode: VALUE=0 Auto, VALUE=1 Menu",
                self.print_options.mode == "menu",
                "mode",
            )
        )
        return out

    @staticmethod
    def _macro_gcode(name: str, oid: str) -> str:
        """Klipper-style macro template so Mainsail/Fluidd show a 0/1 param arrow."""
        default = 0 if oid == "mode" else (1 if DEFAULT_TOGGLES.get(oid) else 0)
        return f"{name} VALUE={{ params.VALUE|default({default}) }}"

    def _gcode_object(self) -> dict[str, Any]:
        commands: dict[str, Any] = {}
        for name, desc, _on, _oid in self._calibration_macros():
            commands[name] = {"help": desc}
        commands[PA_AUTO_MACRO_NAME] = {
            "help": "Clear manual Pressure Advance and return to Auto"
        }
        for name in ("PAUSE", "RESUME", "CANCEL_PRINT", "TIMELAPSE_TAKE_FRAME"):
            commands.setdefault(name, {"help": "G-Code macro"})
        return {"commands": commands}

    def configfile_cfg(self) -> dict[str, Any]:
        lim = self.limits
        cfg: dict[str, Any] = {
            "extruder": self._extruder_cfg(lim),
            "heater_bed": {
                "min_temp": _fmt_limit(lim.bed_min),
                "max_temp": _fmt_limit(lim.bed_max),
            },
            "printer": {
                "kinematics": lim.kinematics,
                "max_velocity": _fmt_limit(lim.max_velocity),
                "max_accel": _fmt_limit(lim.max_accel),
                "max_z_velocity": _fmt_limit(lim.max_z_velocity),
                "max_z_accel": _fmt_limit(lim.max_z_accel),
            },
            "stepper_x": {
                "position_min": _fmt_limit(lim.x_min),
                "position_max": _fmt_limit(lim.x_max),
            },
            "stepper_y": {
                "position_min": _fmt_limit(lim.y_min),
                "position_max": _fmt_limit(lim.y_max),
            },
            "stepper_z": {
                "position_min": _fmt_limit(lim.z_min),
                "position_max": _fmt_limit(lim.z_max),
            },
            "fan": {},
            f"output_pin {LIGHT_PIN_NAME}": {
                "pwm": False,
                "value": self.light_pin_value(),
            },
            **{
                f"gcode_macro {name.lower()}": {
                    "description": desc,
                    "gcode": self._macro_gcode(name, _oid),
                }
                for name, desc, _on, _oid in self._calibration_macros()
            },
            f"gcode_macro {PA_AUTO_MACRO_NAME.lower()}": {
                "description": "Clear manual Pressure Advance and return to Auto",
                "gcode": "",
            },
            "virtual_sdcard": {"path": "~/gcode_files"},
            "pause_resume": {},
            "display_status": {},
            "idle_timeout": {"timeout": "600"},
            "exclude_object": {},
            "gcode_macro PAUSE": {},
            "gcode_macro RESUME": {},
            "gcode_macro CANCEL_PRINT": {},
            "gcode_macro _OBICO_LAYER_CHANGE": {},
            "gcode_macro TIMELAPSE_TAKE_FRAME": {},
        }
        return {"config": cfg, "settings": cfg, "save_config_pending": False, "warnings": []}

    def _extruder_cfg(self, lim: PrinterLimits) -> dict[str, Any]:
        cfg: dict[str, Any] = {
            "min_temp": _fmt_limit(lim.nozzle_min),
            "max_temp": _fmt_limit(lim.nozzle_max),
            "min_extrude_temp": "170",
            "nozzle_diameter": f"{lim.nozzle_diameter:.3f}",
            "filament_diameter": "1.750",
            "max_extrude_only_distance": "500",
        }
        pa = self._pa_manual_value()
        if pa is not None:
            cfg["pressure_advance"] = f"{pa:.6f}"
            cfg["pressure_advance_smooth_time"] = f"{self.s.pressure_advance_smooth_time:.6f}"
        return cfg

    def _mmu_object(self) -> dict[str, Any]:
        slots = sorted(self.s.ams_slots, key=lambda x: int(x.get("global_index", 0)))
        if not slots:
            return {}
        gate_status: list[int] = []
        gate_material: list[str] = []
        gate_color: list[str] = []
        gate_temp: list[int] = []
        gate_rgb: list[list[float]] = []
        gate_name: list[str] = []
        gate_spool_id: list[int] = []
        gate_speed: list[int] = []
        for slot in slots:
            gate = int(slot.get("global_index", 0))
            eff = self._effective_gate(gate, slot)
            status = int(eff.get("status", 0))
            material = str(eff.get("material") or "")
            color = str(eff.get("color") or "").upper() if eff.get("color") else ""
            rgb = list(eff.get("color_rgb") or [0, 0, 0])
            gate_status.append(status)
            gate_material.append(material)
            gate_color.append(color)
            gate_rgb.append([round(v / 255.0, 3) for v in rgb])
            gate_temp.append(int(eff.get("temp", 0)))
            gate_name.append(str(eff.get("name") or ""))
            gate_spool_id.append(int(eff.get("spool_id", -1)))
            gate_speed.append(int(eff.get("speed_override", 100)))
        loaded = int(self.s.ams_loaded_slot)
        selected = int(self.s.ams_selected_gate)
        if selected >= 0 and not any(
            int(s.get("global_index", 0)) == selected for s in slots
        ):
            selected = -1
        gate = loaded if loaded >= 0 else selected
        active = next(
            (i for i, s in enumerate(slots) if int(s.get("global_index", 0)) == gate),
            -1,
        )
        filament_pos = 10 if loaded >= 0 else 0
        action = self.s.ams_action or ("Idle")
        return {
            "num_gates": len(slots),
            "enabled": True,
            "gate_status": gate_status,
            "gate_material": gate_material,
            "gate_color": gate_color,
            "gate_temperature": gate_temp,
            "gate_color_rgb": gate_rgb,
            "gate_filament_name": gate_name,
            "gate_spool_id": gate_spool_id,
            "gate_speed_override": gate_speed,
            "endless_spool_groups": list(range(len(slots))),
            "ttg_map": list(range(len(slots))),
            "tool": gate if gate >= 0 else 0,
            "gate": gate,
            "unit": 0,
            "filament_pos": filament_pos,
            "filament": "Loaded" if loaded >= 0 else "Unloaded",
            "action": action,
            "print_state": "printing" if self.s.print_state == "printing" else "idle",
            "has_bypass": False,
            "is_locked": False,
            "is_paused": False,
            "is_in_print": self.s.print_state == "printing",
        }

    def _mmu_machine_object(self) -> dict[str, Any]:
        slots = self.s.ams_slots
        if not slots:
            return {}
        return {
            "num_units": 1,
            "unit_0": {
                "name": "ACE" if any(int(s.get("box_id", -1)) >= 0 for s in slots) else "Toolhead",
                "vendor": "Anycubic",
                "version": "1.0",
                "num_gates": len(slots),
                "first_gate": 0,
                "has_bypass": True,
                "can_crossload": True,
            },
        }

    def printer_objects(self) -> dict[str, Any]:
        s = self.s
        pos = [
            s.position["x"] if s.position else 0.0,
            s.position["y"] if s.position else 0.0,
            s.position["z"] if s.position else s.z_mm,
            0.0,
        ]
        lim = self.limits
        totals = self.jobs.totals()
        self.s.print_percent_from_slicer = s.progress
        extruder_obj: dict[str, Any] = {
            "temperature": s.nozzle_temp,
            "target": s.nozzle_target,
            "can_extrude": s.nozzle_temp >= 170,
        }
        if s.nozzle_power is not None:
            extruder_obj["power"] = round(s.nozzle_power, 4)
        pa_manual = self._pa_manual_value()
        if pa_manual is not None:
            extruder_obj["pressure_advance"] = pa_manual
            extruder_obj["smooth_time"] = s.pressure_advance_smooth_time
        heater_bed_obj: dict[str, Any] = {
            "temperature": s.bed_temp,
            "target": s.bed_target,
        }
        if s.bed_power is not None:
            heater_bed_obj["power"] = round(s.bed_power, 4)
        return {
            "extruder": extruder_obj,
            "heater_bed": heater_bed_obj,
            "print_stats": {
                "state": s.print_state,
                "filename": s.filename,
                "total_duration": s.print_duration_sec,
                "print_duration": s.print_duration_sec,
                "filament_used": float(
                    (self.jobs.active_job() or {}).get("filament_used", 0.0)
                ),
                "message": s.pause_msg if s.print_state == "paused" else "",
                "info": {"current_layer": s.curr_layer, "total_layer": s.total_layers},
            },
            "display_status": {
                "progress": s.progress,
                "message": s.pause_msg if s.print_state == "paused" else "",
            },
            "virtual_sdcard": {
                "progress": s.progress,
                "is_active": s.print_state == "printing",
                "file_path": s.filename,
                "file_position": int(s.progress * 1_000_000),
            },
            "toolhead": {
                "position": pos,
                "homed_axes": "xyz" if s.position is not None else "",
                "axis_minimum": [lim.x_min, lim.y_min, lim.z_min, 0.0],
                "axis_maximum": [lim.x_max, lim.y_max, lim.z_max, 0.0],
                "print_time": s.print_duration_sec,
                "estimated_print_time": s.print_duration_sec,
            },
            "mmu": self._mmu_object(),
            "mmu_machine": self._mmu_machine_object(),
            "heaters": {
                "available_heaters": ["extruder", "heater_bed"],
                "available_sensors": ["extruder", "heater_bed"],
                "available_monitors": [],
            },
            "webhooks": {"state": "ready", "state_message": "Printer is ready"},
            "gcode_move": {
                "speed_factor": SPEED_FACTORS.get(s.print_speed_mode, 1.0),
                "extrude_factor": 1.0,
                "speed": 0.0,
                "gcode_position": pos,
                "absolute_coordinates": True,
                "absolute_extrude": True,
                "homing_origin": [0.0, 0.0, 0.0, 0.0],
                "position": pos,
            },
            "motion_report": {
                "live_position": pos,
                "live_velocity": 0.0,
                "live_extruder_velocity": 0.0,
            },
            "fan": {"speed": s.fan_speed_pct / 100.0, "rpm": None},
            f"output_pin {LIGHT_PIN_NAME}": {"value": self.light_pin_value()},
            **{
                f"gcode_macro {name}": {"active": bool(enabled)}
                for name, _desc, enabled, _oid in self._calibration_macros()
            },
            "gcode": self._gcode_object(),
            "pause_resume": {"is_paused": s.print_state == "paused"},
            "exclude_object": {
                "objects": [
                    {"name": name, "center": [0.0, 0.0], "polygon": []}
                    for name in s.print_objects
                ],
                "current_object": s.current_object,
                "excluded_objects": list(s.skipped_objects),
            },
            "idle_timeout": {
                "state": "Printing" if s.print_state == "printing" else "Idle",
                "printing_time": s.print_duration_sec,
            },
            "history": {"job_totals": totals, "current_job": None},
            "gcode_macro _OBICO_LAYER_CHANGE": {
                "current_layer": s.curr_layer,
                "first_layer_scanning": False,
                "first_layer_scan_enabled": False,
            },
            "gcode_macro TIMELAPSE_TAKE_FRAME": {"is_paused": False},
            "gcode_macro PAUSE": {},
            "gcode_macro RESUME": {},
            "gcode_macro CANCEL_PRINT": {},
            "configfile": self.configfile_cfg(),
        }

    def live_objects(self) -> dict[str, Any]:
        static = {"configfile", "webhooks", "heaters", "history", "gcode"}
        return {k: v for k, v in self.printer_objects().items() if k not in static}

    def server_info(
        self, ws_count: int = 0, extra_components: list[str] | None = None
    ) -> dict[str, Any]:
        components = [
            "file_manager",
            "job_state",
            "job_queue",
            "virtual_sdcard",
            "history",
            "database",
            "announcements",
            "webcam",
            "machine",
        ]
        for name in extra_components or []:
            if name not in components:
                components.append(name)
        return {
            "klippy_connected": True,
            "klippy_state": "ready",
            "components": components,
            "failed_components": [],
            "registered_directories": ["gcodes", "config"],
            "warnings": [],
            "websocket_count": ws_count,
            "moonraker_version": "v0.9.3-1",
            "api_version": [1, 3, 0],
            "api_version_string": "1.3.0",
        }

    def printer_info(self) -> dict[str, Any]:
        return {
            "state": "ready",
            "state_message": "Printer is ready",
            "hostname": "kobra-x-mainsail-and-fluidd",
            "klipper_path": "/home/pi/klipper",
            "python_path": "/home/pi/klippy-env/bin/python",
            "log_file": "/tmp/klippy.log",
            "config_file": str(self._printer_cfg_path),
            "software_version": "v0.12.0-1",
            "cpu_info": self.s.printer_name,
        }

    def system_info(self) -> dict[str, Any]:
        spec = self.config.spec
        return {
            "system_info": {
                "cpu_info": {
                    "cpu_count": 4,
                    "bits": "64bit",
                    "processor": "armv7l",
                    "cpu_desc": f"Anycubic {spec.name} Bridge",
                    "serial_number": "",
                    "hardware_desc": "",
                    "model": f"{spec.name} Bridge",
                    "total_memory": 524288,
                    "memory_units": "kB",
                },
                "sd_info": {},
                "distribution": {
                    "name": "Linux",
                    "id": "linux",
                    "version": "1.0",
                    "version_parts": {},
                    "like": "",
                    "codename": "",
                },
                "available_services": [],
                "service_state": {},
                "python": {"version": [3, 12, 0], "version_string": "python"},
                "network": {},
                "canbus": {},
            }
        }

    def server_config(self) -> dict[str, Any]:
        cfg = self.configfile_cfg()["config"]
        return {"config": cfg, "orig": cfg, "files": []}

    def webcams(self, base_url: str) -> dict[str, Any]:
        # Absolute URLs on the origin the browser used to load the UI: Mainsail's
        # fetch-based MJPEG worker requires same-origin, and its relative URL
        # handling drops non-default ports such as 7125.
        return {
            "webcams": [
                {
                    "name": "Kobra Camera",
                    "location": "printer",
                    "service": "mjpegstreamer",
                    "enabled": True,
                    "stream_url": f"{base_url.rstrip('/')}/camera/stream",
                    "snapshot_url": f"{base_url.rstrip('/')}/camera/snapshot",
                    "flip_horizontal": False,
                    "flip_vertical": False,
                    "rotation": 0,
                    "target_fps": 10,
                    "target_fps_idle": 2,
                    "aspect_ratio": "16:9",
                    "extra_data": {},
                }
            ]
        }

    def lane_data(self) -> dict[str, Any]:
        slots = sorted(self.s.ams_slots, key=lambda x: int(x.get("global_index", 0)))
        if not slots:
            return {"ams": [], "ams_exist_bits": "0", "tray_exist_bits": "0"}
        ams_count = math.ceil(len(slots) / 4)
        ams_bits = 0
        tray_bits = 0
        ams: list[dict[str, Any]] = []
        for ams_id in range(ams_count):
            ams_bits |= 1 << ams_id
            tray: list[dict[str, Any]] = []
            for slot_id in range(4):
                idx = ams_id * 4 + slot_id
                if idx >= len(slots):
                    break
                slot = slots[idx]
                if int(slot.get("status", 0)) == SLOT_STATUS_OCCUPIED:
                    tray_bits |= 1 << idx
                    material = str(slot.get("type") or "PLA")
                    name = f"Generic {material}"
                    tray.append(
                        {
                            "id": str(slot_id),
                            "tag_uid": "0000000000000000",
                            "tray_info_idx": "OGFL99",
                            "tray_type": material,
                            "tray_color": _hex(slot.get("color")) + "FF",
                            "tray_sub_brands": "Generic",
                            "name": name,
                            "vendor_name": "Generic",
                            "filament_id": "OGFL99",
                            "filament_vendor": "Generic",
                            "filament_name": name,
                            "preset": name,
                        }
                    )
                else:
                    tray.append(
                        {
                            "id": str(slot_id),
                            "tag_uid": "0000000000000000",
                            "tray_info_idx": "",
                            "tray_type": "",
                            "tray_color": "00000000",
                            "tray_slot_placeholder": "1",
                        }
                    )
            ams.append({"id": str(ams_id), "info": "0002", "tray": tray})
        return {
            "ams": ams,
            "ams_exist_bits": format(ams_bits, "X"),
            "tray_exist_bits": format(tray_bits, "X"),
        }

    def temperature_store(self) -> dict[str, Any]:
        hist = list(self.s.temp_history)
        ext: dict[str, Any] = {
            "temperatures": [round(t[1], 2) for t in hist],
            "targets": [round(self.s.nozzle_target, 2) for _ in hist],
        }
        bed: dict[str, Any] = {
            "temperatures": [round(t[2], 2) for t in hist],
            "targets": [round(self.s.bed_target, 2) for _ in hist],
        }
        # Only include duty/power series when the printer actually reports it.
        if any(len(t) > 3 and t[3] is not None for t in hist):
            ext["powers"] = [
                round(t[3], 4) if len(t) > 3 and t[3] is not None else 0.0 for t in hist
            ]
        if any(len(t) > 4 and t[4] is not None for t in hist):
            bed["powers"] = [
                round(t[4], 4) if len(t) > 4 and t[4] is not None else 0.0 for t in hist
            ]
        return {"extruder": ext, "heater_bed": bed}

    def public_base(self, port: int) -> str:
        return f"http://{local_ip_for(self.config.ip)}:{port}"


def _num(value: Any, default: float) -> float:
    try:
        n = float(value)
        return n if math.isfinite(n) else default
    except (TypeError, ValueError):
        return default


def _fmt_limit(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return f"{value:g}"


def _to_float(value: Any) -> float | None:
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError):
        return None


def _first_number(args: str, letter: str) -> float | None:
    m = re.search(rf"(?:^|\s){letter}(-?\d+(?:\.\d+)?)", args.upper())
    return float(m.group(1)) if m else None


def read_features(raw: Any) -> dict[str, bool] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, bool] = {}
    for k, v in raw.items():
        if v is True or v == 1:
            out[str(k)] = True
        elif v is False or v == 0:
            out[str(k)] = False
    return out


def _is_preparing(kobra_state: str, curr_layer: int = 0) -> bool:
    return kobra_state in PREPARING_KOBRA_STATES and curr_layer <= 0
