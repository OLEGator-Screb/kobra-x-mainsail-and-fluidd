"""Configuration, paths, printer specs and persistence for Kobra X Mainsail and Fluidd."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

def home_dir() -> Path:
    return Path.home()


def config_path() -> Path:
    override = os.environ.get("KOBRA_CONFIG")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME")
    if base:
        return Path(base).expanduser() / "kobra-x-mainsail-and-fluidd" / "config.json"
    return home_dir() / ".config" / "kobra-x-mainsail-and-fluidd" / "config.json"


def config_dir() -> Path:
    return config_path().parent


def printer_cfg_path(printer_id: str) -> Path:
    """Klipper-style per-printer limit file (``printer.cfg``)."""
    return config_dir() / "printers" / printer_id / "printer.cfg"


def moonraker_conf_path(printer_id: str) -> Path:
    """Per-printer ``moonraker.conf`` for emulated components (Spoolman, Telegram)."""
    return config_dir() / "printers" / printer_id / "moonraker.conf"


def telegram_conf_path(printer_id: str) -> Path:
    """Optional per-printer ``telegram.conf`` for upstream moonraker-telegram-bot.

    When present (a regular file or a symlink to the bot's config), it is exposed in
    the Mainsail/Fluidd Config Files editor next to ``printer.cfg`` and ``moonraker.conf``.
    """
    return config_dir() / "printers" / printer_id / "telegram.conf"


def data_dir() -> Path:
    override = os.environ.get("KOBRA_DATA_DIR")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_DATA_HOME")
    if base:
        return Path(base).expanduser() / "kobra-x-mainsail-and-fluidd"
    return home_dir() / ".local" / "share" / "kobra-x-mainsail-and-fluidd"


def ui_dir() -> Path:
    return data_dir() / "ui"


def gcodes_dir() -> Path:
    return data_dir() / "gcodes"


def log_path() -> Path:
    return data_dir() / "bridge.log"


def pid_path() -> Path:
    return data_dir() / "bridge.pid"


def certs_dir() -> Path:
    override = os.environ.get("KOBRA_CERTS_DIR")
    if override:
        return Path(override).expanduser()
    return Path(__file__).resolve().parent / "certs"


# ---------------------------------------------------------------------------
# Printer specs (same modeIds as Anycubic Kobra LAN protocol)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PrinterSpec:
    mode_id: str
    name: str
    build_x: int
    build_y: int
    build_z: int
    max_nozzle_c: int = 300
    max_bed_c: int = 110
    default_nozzle_mm: float = 0.4
    pause_gcode: str = "M600"
    ace: str = "optional"  # builtin | optional | none


PRINTER_SPECS: dict[str, PrinterSpec] = {
    s.mode_id: s
    for s in [
        PrinterSpec("20024", "Kobra 3", 250, 250, 260, 300, 110, 0.4, "M601", "optional"),
        PrinterSpec("20025", "Kobra S1", 250, 250, 250, 320, 120, 0.4, "M601", "optional"),
        PrinterSpec("20026", "Kobra 3 Max", 420, 420, 500, 300, 90, 0.4, "M601", "optional"),
        PrinterSpec("20027", "Kobra 3 V2", 255, 255, 260, 300, 110, 0.4, "M600", "optional"),
        PrinterSpec("20028", "Kobra 4", 260, 260, 260, 300, 100, 0.4, "M600", "optional"),
        PrinterSpec("20029", "Kobra S1 Max", 350, 350, 350, 350, 120, 0.4, "M600", "optional"),
        PrinterSpec("20030", "Kobra X", 260, 260, 260, 300, 100, 0.4, "M600", "builtin"),
    ]
}

DEFAULT_SPEC = PrinterSpec("", "Anycubic Kobra", 250, 250, 250)


def specs_for(mode_id: str | None) -> PrinterSpec:
    return PRINTER_SPECS.get(str(mode_id or ""), DEFAULT_SPEC)


# ---------------------------------------------------------------------------
# Config file
# ---------------------------------------------------------------------------

DEFAULT_PORT = 7125


@dataclass
class PrinterConfig:
    id: str
    name: str
    ip: str
    port: int
    username: str = ""
    password: str = ""
    device_id: str = ""
    mode_id: str = ""
    model: str = ""
    mqtt_port: int = 9883
    http_port: int = 18910
    poll_interval: float = 1.5
    # Optional per-UI dedicated ports for this printer (e.g. {"fluidd": 7126}).
    # A port equal to ``port`` pins that UI to the primary bridge port.
    ui_ports: dict[str, int] = field(default_factory=dict)

    @property
    def spec(self) -> PrinterSpec:
        return specs_for(self.mode_id)

    def public_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["password"] = "***" if self.password else ""
        d["username"] = "***" if self.username else ""
        return d


@dataclass
class Config:
    ui: str = "mainsail"
    ui_versions: dict[str, str] = field(default_factory=dict)
    printers: list[PrinterConfig] = field(default_factory=list)

    def find_printer(self, key: str) -> PrinterConfig | None:
        needle = key.strip().lower()
        for p in self.printers:
            if p.id.lower() == needle or p.name.lower() == needle or p.ip == key.strip():
                return p
        return None

    def next_port(self, start: int = DEFAULT_PORT) -> int:
        used = {p.port for p in self.printers}
        for p in self.printers:
            for value in (p.ui_ports or {}).values():
                try:
                    used.add(int(value))
                except (TypeError, ValueError):
                    pass
        port = start
        while port in used:
            port += 1
        return port

    def unique_id(self, base: str) -> str:
        raw = "".join(c.lower() if c.isalnum() else "-" for c in base).strip("-")
        raw = "-".join(filter(None, raw.split("-"))) or "printer"
        used = {p.id for p in self.printers}
        if raw not in used:
            return raw
        n = 2
        while f"{raw}-{n}" in used:
            n += 1
        return f"{raw}-{n}"


def load_config() -> Config:
    path = config_path()
    if not path.exists():
        return Config()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise RuntimeError(f"Cannot read config {path}: {e}") from e
    printers = [PrinterConfig(**p) for p in raw.get("printers", [])]
    return Config(
        ui=raw.get("ui", "mainsail"),
        ui_versions=dict(raw.get("ui_versions", {})),
        printers=printers,
    )


def save_config(cfg: Config) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "ui": cfg.ui,
        "ui_versions": cfg.ui_versions,
        "printers": [asdict(p) for p in cfg.printers],
    }
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=".config-", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def add_printer(cfg: Config, printer: PrinterConfig) -> None:
    cfg.printers.append(printer)
    save_config(cfg)


def remove_printer(cfg: Config, key: str) -> PrinterConfig | None:
    p = cfg.find_printer(key)
    if not p:
        return None
    cfg.printers.remove(p)
    save_config(cfg)
    return p


def active_ui_dir(ui: str | None = None) -> Path:
    cfg_ui = ui
    if cfg_ui is None:
        try:
            cfg_ui = load_config().ui
        except Exception:
            cfg_ui = "mainsail"
    return ui_dir() / (cfg_ui or "mainsail")
