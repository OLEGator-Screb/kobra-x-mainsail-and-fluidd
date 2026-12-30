"""Klipper-style printer.cfg parsing and hard limits enforced by the bridge.

The file lives next to the bridge configuration at
``~/.config/kobra-x-mainsail-and-fluidd/printers/<printer-id>/printer.cfg``.  It uses the
familiar Klipper section/key syntax so limits are easy to find and edit:

    [stepper_x]
    position_min: 0
    position_max: 260

    [extruder]
    max_temp: 300

    [heater_bed]
    max_temp: 100

The bridge rejects any manual move or heater target outside these values
(console, Mainsail/Fluidd controls, OrcaSlicer API) and reports the same
limits back through Moonraker's ``configfile`` object.
"""

from __future__ import annotations

import math
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .config import PrinterSpec


@dataclass(frozen=True)
class PrinterLimits:
    kinematics: str = "corexy"
    x_min: float = 0.0
    x_max: float = 250.0
    y_min: float = 0.0
    y_max: float = 250.0
    z_min: float = 0.0
    z_max: float = 250.0
    nozzle_min: float = 0.0
    nozzle_max: float = 300.0
    bed_min: float = 0.0
    bed_max: float = 110.0
    nozzle_diameter: float = 0.4
    max_velocity: float = 500.0
    max_accel: float = 20000.0
    max_z_velocity: float = 20.0
    max_z_accel: float = 500.0
    warnings: tuple[str, ...] = field(default_factory=tuple, compare=False)

    @classmethod
    def from_spec(cls, spec: PrinterSpec) -> "PrinterLimits":
        return cls(
            x_max=float(spec.build_x),
            y_max=float(spec.build_y),
            z_max=float(spec.build_z),
            nozzle_max=float(spec.max_nozzle_c),
            bed_max=float(spec.max_bed_c),
            nozzle_diameter=float(spec.default_nozzle_mm),
        )

    def axis(self, letter: str) -> tuple[float, float]:
        axis = letter.strip().lower()
        if axis == "x":
            return self.x_min, self.x_max
        if axis == "y":
            return self.y_min, self.y_max
        if axis == "z":
            return self.z_min, self.z_max
        raise ValueError(f"Unknown axis: {letter}")


def _fmt(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return f"{value:g}"


def render_default_printer_cfg(spec: PrinterSpec) -> str:
    """Default printer.cfg generated from the detected printer model."""
    return f"""# Kobra X Mainsail and Fluidd printer.cfg — hard limits for {spec.name}
#
# The bridge enforces these limits for every manual command sent from
# Mainsail/Fluidd, the console, OrcaSlicer or the HTTP API:
#   - moves outside position_min..position_max are rejected before they
#     reach the printer ("Move out of range");
#   - heater targets above max_temp are rejected ("exceeds max_temp").
# Edit and save the file: changes are picked up automatically, no restart
# of kobra-x-mainsail-and-fluidd is needed.

[printer]
kinematics: corexy
max_velocity: 500
max_accel: 20000
max_z_velocity: 20
max_z_accel: 500

[stepper_x]
position_min: 0
position_max: {_fmt(float(spec.build_x))}

[stepper_y]
position_min: 0
position_max: {_fmt(float(spec.build_y))}

[stepper_z]
position_min: 0
position_max: {_fmt(float(spec.build_z))}

[extruder]
min_temp: 0
max_temp: {_fmt(float(spec.max_nozzle_c))}
nozzle_diameter: {float(spec.default_nozzle_mm):.3f}

[heater_bed]
min_temp: 0
max_temp: {_fmt(float(spec.max_bed_c))}
"""


def ensure_printer_cfg(path: Path, spec: PrinterSpec) -> bool:
    """Create the default printer.cfg if missing. Returns True when created."""
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".printer-cfg-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(render_default_printer_cfg(spec))
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
    return True


def _parse_sections(text: str) -> dict[str, dict[str, str]]:
    sections: dict[str, dict[str, str]] = {}
    current: str | None = None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip().lower()
            sections.setdefault(current, {})
            continue
        if current is None:
            continue
        if ":" in line:
            key, value = line.split(":", 1)
        elif "=" in line:
            key, value = line.split("=", 1)
        else:
            continue
        sections[current][key.strip().lower()] = value.strip().strip("\"'")
    return sections


def parse_printer_cfg(text: str, spec: PrinterSpec | None = None) -> PrinterLimits:
    """Parse printer.cfg text. Invalid values fall back to the model defaults."""
    defaults = PrinterLimits.from_spec(spec) if spec is not None else PrinterLimits()
    sections = _parse_sections(text)
    warnings: list[str] = []

    def number(section: str, key: str, default: float) -> float:
        sec = sections.get(section) or {}
        if key not in sec:
            return float(default)
        raw = sec[key]
        try:
            value = float(raw)
        except (TypeError, ValueError):
            warnings.append(f"[{section}] {key}: '{raw}' is not a number; using {_fmt(default)}")
            return float(default)
        if not math.isfinite(value):
            warnings.append(f"[{section}] {key}: '{raw}' is not finite; using {_fmt(default)}")
            return float(default)
        return value

    def text_value(section: str, key: str, default: str) -> str:
        sec = sections.get(section) or {}
        raw = str(sec.get(key, "")).strip().lower()
        return raw or default

    def axis_bounds(section: str, lo_default: float, hi_default: float) -> tuple[float, float]:
        lo = number(section, "position_min", lo_default)
        hi = number(section, "position_max", hi_default)
        if hi <= lo:
            warnings.append(
                f"[{section}] position_max ({_fmt(hi)}) must be greater than "
                f"position_min ({_fmt(lo)}); using {_fmt(lo_default)}..{_fmt(hi_default)}"
            )
            return float(lo_default), float(hi_default)
        return lo, hi

    def temp_bounds(section: str, lo_default: float, hi_default: float) -> tuple[float, float]:
        lo = number(section, "min_temp", lo_default)
        hi = number(section, "max_temp", hi_default)
        if hi <= lo:
            warnings.append(
                f"[{section}] max_temp ({_fmt(hi)}) must be greater than "
                f"min_temp ({_fmt(lo)}); using {_fmt(lo_default)}..{_fmt(hi_default)}"
            )
            return float(lo_default), float(hi_default)
        return lo, hi

    def positive(section: str, key: str, default: float) -> float:
        value = number(section, key, default)
        if value <= 0:
            warnings.append(f"[{section}] {key}: {_fmt(value)} must be positive; using {_fmt(default)}")
            return float(default)
        return value

    x_min, x_max = axis_bounds("stepper_x", defaults.x_min, defaults.x_max)
    y_min, y_max = axis_bounds("stepper_y", defaults.y_min, defaults.y_max)
    z_min, z_max = axis_bounds("stepper_z", defaults.z_min, defaults.z_max)
    nozzle_min, nozzle_max = temp_bounds("extruder", defaults.nozzle_min, defaults.nozzle_max)
    bed_min, bed_max = temp_bounds("heater_bed", defaults.bed_min, defaults.bed_max)

    return PrinterLimits(
        kinematics=text_value("printer", "kinematics", defaults.kinematics),
        x_min=x_min,
        x_max=x_max,
        y_min=y_min,
        y_max=y_max,
        z_min=z_min,
        z_max=z_max,
        nozzle_min=nozzle_min,
        nozzle_max=nozzle_max,
        bed_min=bed_min,
        bed_max=bed_max,
        nozzle_diameter=positive("extruder", "nozzle_diameter", defaults.nozzle_diameter),
        max_velocity=positive("printer", "max_velocity", defaults.max_velocity),
        max_accel=positive("printer", "max_accel", defaults.max_accel),
        max_z_velocity=positive("printer", "max_z_velocity", defaults.max_z_velocity),
        max_z_accel=positive("printer", "max_z_accel", defaults.max_z_accel),
        warnings=tuple(warnings),
    )


def load_printer_limits(path: Path, spec: PrinterSpec | None = None) -> PrinterLimits:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        defaults = PrinterLimits.from_spec(spec) if spec is not None else PrinterLimits()
        return PrinterLimits(**{**defaults.__dict__, "warnings": (f"Cannot read {path}: {e}",)})
    return parse_printer_cfg(text, spec)
