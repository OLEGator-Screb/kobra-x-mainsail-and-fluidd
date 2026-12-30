"""High-level operations shared by the CLI and the TUI."""

from __future__ import annotations

import json
import urllib.request
from typing import Callable

from .config import (
    Config,
    PrinterConfig,
    load_config,
    printer_cfg_path,
    remove_printer,
    save_config,
    specs_for,
)
from .credentials import fetch_printer_credentials
from .limits import ensure_printer_cfg
from .printer import local_ip_for
from .service import is_running, restart_background
from .ui_install import UI_SOURCES


class OperationError(RuntimeError):
    pass


def _as_port(value: object) -> int:
    try:
        port = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise OperationError(f"Invalid port: {value!r}") from None
    if port < 1 or port > 65535:
        raise OperationError("Port must be between 1 and 65535")
    return port


def _ui_port_value(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _check_port_free(cfg: Config, port: int, *, skip: PrinterConfig | None = None) -> None:
    for other in cfg.printers:
        if other is skip:
            continue
        if int(other.port) == port:
            raise OperationError(f"Port {port} is already used by {other.name} (bridge port)")
        for ui, raw in (other.ui_ports or {}).items():
            if _ui_port_value(raw) == port:
                raise OperationError(f"Port {port} is already used by {other.name} ({ui})")


def set_printer_port(key: str, port: object) -> PrinterConfig:
    """Change the primary Moonraker + web UI port of a printer."""
    port_num = _as_port(port)
    cfg = load_config()
    p = cfg.find_printer(key)
    if not p:
        raise OperationError(f"Printer '{key}' not found")
    _check_port_free(cfg, port_num, skip=p)
    if int(p.port) != port_num:
        p.port = port_num
        save_config(cfg)
    return p


def set_printer_ui_port(key: str, ui: str, port: object | None) -> PrinterConfig:
    """Give a UI (mainsail/fluidd) its own port for a printer, or clear it.

    A port equal to the printer's primary bridge port pins that UI to the
    primary port; other ports serve that UI (plus the Moonraker API) alongside.
    """
    if ui not in UI_SOURCES:
        raise OperationError(f"Unknown UI: {ui}; expected mainsail or fluidd")
    cfg = load_config()
    p = cfg.find_printer(key)
    if not p:
        raise OperationError(f"Printer '{key}' not found")
    ui_ports = dict(p.ui_ports or {})
    if port is None or (isinstance(port, str) and port.strip().lower() in ("", "off", "none", "clear")):
        if ui in ui_ports:
            ui_ports.pop(ui, None)
            p.ui_ports = ui_ports
            save_config(cfg)
        return p
    port_num = _as_port(port)
    _check_port_free(cfg, port_num, skip=p)
    for other_ui, raw in ui_ports.items():
        if other_ui != ui and _ui_port_value(raw) == port_num:
            raise OperationError(f"Port {port_num} is already assigned to {other_ui} for {p.name}")
    if ui_ports.get(ui) != port_num:
        ui_ports[ui] = port_num
        p.ui_ports = ui_ports
        save_config(cfg)
    return p


def add_printer_from_ip(
    ip: str,
    http_port: int = 18910,
    mqtt_port: int = 9883,
    name: str | None = None,
    progress: Callable[[str], None] | None = None,
    bridge_port: int | None = None,
) -> PrinterConfig:
    ip = ip.strip()
    if not ip:
        raise OperationError("IP address is required")
    cfg = load_config()
    existing = next(
        (p for p in cfg.printers if p.ip == ip and p.http_port == http_port and p.mqtt_port == mqtt_port),
        None,
    )
    if existing:
        raise OperationError(
            f"A printer with IP {ip} (HTTP {http_port}, MQTT {mqtt_port}) already exists "
            f"({existing.name}, id={existing.id}). Remove it first."
        )
    chosen_port = cfg.next_port()
    if bridge_port is not None:
        chosen_port = _as_port(bridge_port)
        _check_port_free(cfg, chosen_port)
    if progress:
        progress(f"Probing {ip}:{http_port} (enable LAN mode on the printer)…")
    creds = fetch_printer_credentials(ip, port=http_port)
    spec = specs_for(creds.mode_id)
    display_name = name or creds.model or f"Anycubic {spec.name}"
    if not creds.model and spec.name:
        display_name = name or f"Anycubic {spec.name}"
    base_id = f"{spec.name.lower().replace(' ', '-')}-{ip.replace('.', '-')}"
    printer = PrinterConfig(
        id=cfg.unique_id(base_id),
        name=display_name,
        ip=ip,
        port=chosen_port,
        username=creds.username,
        password=creds.password,
        device_id=creds.device_id,
        mode_id=creds.mode_id,
        model=creds.model,
        mqtt_port=mqtt_port,
        http_port=http_port,
    )
    cfg.printers.append(printer)
    save_config(cfg)
    try:
        ensure_printer_cfg(printer_cfg_path(printer.id), spec)
    except OSError:
        pass
    return printer


def remove_printer_by_key(key: str) -> PrinterConfig:
    cfg = load_config()
    p = cfg.find_printer(key)
    if not p:
        raise OperationError(f"Printer '{key}' not found")
    remove_printer(cfg, key)
    return p


def rename_printer(key: str, new_name: str) -> PrinterConfig:
    new_name = new_name.strip()
    if not new_name:
        raise OperationError("Name cannot be empty")
    cfg = load_config()
    p = cfg.find_printer(key)
    if not p:
        raise OperationError(f"Printer '{key}' not found")
    p.name = new_name
    save_config(cfg)
    return p


def restart_if_running() -> str | None:
    if not is_running():
        return None
    ok, msg = restart_background()
    return f"Service restarted: {msg}" if ok else f"Service restart failed: {msg}"


def printer_live_summary(port: int, timeout: float = 1.5) -> str:
    """Query the local Moonraker bridge for a one-line printer status."""
    url = (
        f"http://127.0.0.1:{port}/printer/objects/query"
        "?print_stats&display_status&extruder&heater_bed"
    )
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        status = (body.get("result") or {}).get("status") or {}
    except Exception:  # noqa: BLE001
        return "bridge unreachable"
    ps = status.get("print_stats") or {}
    disp = status.get("display_status") or {}
    ext = status.get("extruder") or {}
    bed = status.get("heater_bed") or {}
    state = ps.get("state", "?")
    parts = [str(state)]
    if state in ("printing", "paused"):
        pct = float(disp.get("progress") or 0) * 100
        fname = ps.get("filename") or ""
        parts.append(f"{pct:.0f}%")
        if fname:
            parts.append(fname)
    parts.append(f"N {float(ext.get('temperature') or 0):.0f}/{float(ext.get('target') or 0):.0f}°C")
    parts.append(f"B {float(bed.get('temperature') or 0):.0f}/{float(bed.get('target') or 0):.0f}°C")
    return " | ".join(parts)


def urls_for(printer: PrinterConfig, active_ui: str) -> dict[str, str]:
    host_ip = local_ip_for(printer.ip)
    base = f"http://{host_ip}:{printer.port}"
    return {
        "moonraker": base,
        "ui": f"{base}/",
        "ui_local": f"http://localhost:{printer.port}/",
        "ui_name": active_ui.capitalize(),
        "printer_ip": printer.ip,
    }


def ui_endpoints_for(printer: PrinterConfig, active_ui: str) -> list[dict[str, object]]:
    """All web UI URLs of a printer: primary port plus dedicated UI ports."""
    host_ip = local_ip_for(printer.ip)
    primary = int(printer.port)
    ui_ports: dict[str, int] = {}
    for ui, raw in (printer.ui_ports or {}).items():
        port = _ui_port_value(raw)
        if port is not None and ui in UI_SOURCES:
            ui_ports[str(ui)] = port
    pinned = next((ui for ui, port in ui_ports.items() if port == primary), None)
    shown = pinned or active_ui
    endpoints: list[dict[str, object]] = [
        {
            "ui": shown,
            "title": UI_SOURCES.get(shown, {}).get("title", shown.capitalize()),
            "port": primary,
            "primary": True,
            "pinned": pinned is not None,
            "url": f"http://{host_ip}:{primary}/",
            "local": f"http://localhost:{primary}/",
        }
    ]
    seen = {primary}
    for ui, port in ui_ports.items():
        if port in seen:
            continue
        seen.add(port)
        endpoints.append(
            {
                "ui": ui,
                "title": UI_SOURCES[ui]["title"],
                "port": port,
                "primary": False,
                "pinned": True,
                "url": f"http://{host_ip}:{port}/",
                "local": f"http://localhost:{port}/",
            }
        )
    return endpoints


def _query_print_state(port: int, timeout: float = 1.5) -> str | None:
    url = f"http://127.0.0.1:{port}/printer/objects/query?print_stats"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        status = ((body.get("result") or {}).get("status") or {}).get("print_stats") or {}
        return str(status.get("state") or "")
    except Exception:  # noqa: BLE001
        return None


def any_printer_busy(timeout: float = 1.5) -> str | None:
    """Name of a printer that is currently printing or paused, if any."""
    if not is_running():
        return None
    cfg = load_config()
    for p in cfg.printers:
        if _query_print_state(p.port, timeout) in ("printing", "paused"):
            return p.name
    return None


def ensure_not_printing() -> None:
    """Refuse operations that restart the bridge while a print is running."""
    busy = any_printer_busy()
    if busy:
        raise OperationError(
            f"Printer '{busy}' is printing; changing ports restarts the bridge. "
            "Try again after the print finishes."
        )
