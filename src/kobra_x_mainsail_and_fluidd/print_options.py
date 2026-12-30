"""Persistent per-printer print options (Kobra calibrations) and PA state.

The bridge exposes these options through its injected web UI overlay and uses
them to build the ``task_settings`` block of ``print/start``:

* ``auto`` mode: the toggles stored here are applied to every print start.
* ``menu`` mode: the overlayed UI asks for the options before each print from
  the web interface; API/OrcaSlicer starts still use the stored toggles.

The pressure advance value is best-effort: the Kobra LAN protocol does not
report a PA value, so the bridge learns it from the sliced G-code
(``SET_PRESSURE_ADVANCE`` / ``; pressure_advance = ...``), from a manual
Moonraker command, or from any report that happens to carry one.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

# Descriptor list in display order. ``feature`` is the key in the printer's
# ``info/report features`` map that gates the option. A missing feature map
# (printer has not reported features yet) leaves the option available.
PRINT_OPTION_DEFS: list[dict[str, Any]] = [
    {
        "id": "auto_leveling",
        "label": "Bed Mesh",
        "description": "Автоуровень стола (auto leveling)",
        "feature": "auto_leveling_support",
        "default": True,
    },
    {
        "id": "vibration_compensation",
        "label": "Shapers",
        "description": "Компенсация резонансов (input shapers)",
        "feature": "vibration_compensation_support",
        "default": False,
    },
    {
        "id": "flow_calibration",
        "label": "Calibrate PA",
        "description": "Калибровка потока / Pressure Advance",
        "feature": "flow_calibration_support",
        "default": True,
    },
    {
        "id": "timelapse",
        "label": "Timelapse",
        "description": "Таймлапс печати",
        "feature": "camera_timelapse_support",
        "default": False,
    },
    {
        "id": "ai_detection",
        "label": "AI Detect",
        "description": "AI-контроль дефектов печати",
        "feature": "ai_detection_support",
        "alt_features": ["failure_detection_support"],
        "default": False,
    },
]

OPTION_IDS = [d["id"] for d in PRINT_OPTION_DEFS]
DEFAULT_TOGGLES: dict[str, bool] = {d["id"]: bool(d["default"]) for d in PRINT_OPTION_DEFS}
DEFAULT_SMOOTH_TIME = 0.04

# Native Klipper gcode_macro controls shown in the Macros panel of Mainsail
# and Fluidd (the light stays a regular output_pin toggle). Running a macro
# toggles the stored option for the next print (or switches Auto/Menu mode).
OPTION_MACRO_NAMES: dict[str, str] = {
    "auto_leveling": "KOBRA_BED_MESH",
    "vibration_compensation": "KOBRA_SHAPERS",
    "flow_calibration": "KOBRA_CALIBRATE_PA",
    "timelapse": "KOBRA_TIMELAPSE",
    "ai_detection": "KOBRA_AI_DETECT",
}
MODE_MACRO_NAME = "KOBRA_MENU_MODE"
PA_AUTO_MACRO_NAME = "KOBRA_PA_AUTO"
OPTION_MACRO_TO_ID: dict[str, str] = {name: oid for oid, name in OPTION_MACRO_NAMES.items()}


def _flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return False


class PrintOptionsStore:
    """Small JSON store shared by the bridge and the Moonraker web server."""

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data: dict[str, Any] = self._defaults()
        self._load()

    @staticmethod
    def _defaults() -> dict[str, Any]:
        return {
            "mode": "auto",
            "toggles": dict(DEFAULT_TOGGLES),
            "pa": {
                "mode": "auto",
                "value": None,
                "auto_value": None,
                "auto_source": "",
                "smooth_time": DEFAULT_SMOOTH_TIME,
                "source": "",
                "updated": 0.0,
            },
        }

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return
        if not isinstance(raw, dict):
            return
        if raw.get("mode") in ("auto", "menu"):
            self.data["mode"] = raw["mode"]
        toggles = raw.get("toggles")
        if isinstance(toggles, dict):
            for key in OPTION_IDS:
                if key in toggles:
                    self.data["toggles"][key] = _flag(toggles[key])
        pa = raw.get("pa")
        if isinstance(pa, dict):
            def _f(v):
                try:
                    return float(v) if v is not None else None
                except (TypeError, ValueError):
                    return None

            value = _f(pa.get("value"))
            auto_value = _f(pa.get("auto_value"))
            smooth = _f(pa.get("smooth_time"))
            if smooth is None:
                smooth = DEFAULT_SMOOTH_TIME
            source = str(pa.get("source") or "")
            mode = str(pa.get("mode") or "")
            if mode not in ("auto", "manual"):
                # Old format had only value/source: only a user value is manual.
                if source == "user" and value is not None:
                    mode = "manual"
                else:
                    mode = "auto"
                    if auto_value is None and value is not None:
                        auto_value = value
                    value = None
            if mode == "auto":
                value = None
            self.data["pa"] = {
                "mode": mode,
                "value": value,
                "auto_value": auto_value,
                "auto_source": str(pa.get("auto_source") or ""),
                "smooth_time": smooth,
                "source": source,
                "updated": float(pa.get("updated") or 0.0),
            }

    def save(self) -> None:
        fd, tmp = tempfile.mkstemp(prefix=".print-options-", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, self.path)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass

    # -- toggles / mode ------------------------------------------------
    @property
    def mode(self) -> str:
        return str(self.data.get("mode") or "auto")

    def toggles(self) -> dict[str, bool]:
        return {k: bool(self.data["toggles"].get(k, DEFAULT_TOGGLES[k])) for k in OPTION_IDS}

    def update(self, payload: dict[str, Any]) -> dict[str, Any]:
        changed = False
        mode = payload.get("mode")
        if mode in ("auto", "menu") and mode != self.data.get("mode"):
            self.data["mode"] = mode
            changed = True
        toggles = payload.get("toggles")
        if isinstance(toggles, dict):
            for key in OPTION_IDS:
                if key in toggles:
                    val = _flag(toggles[key])
                    if self.data["toggles"].get(key) != val:
                        self.data["toggles"][key] = val
                        changed = True
        if changed:
            self.save()
        return self.public()

    def resolve_options(
        self,
        features: dict[str, bool] | None,
        overrides: dict[str, Any] | None = None,
    ) -> dict[str, bool]:
        """Effective 0/1 flags for ``print/start``, gated by printer features."""
        stored = self.toggles()
        chosen: dict[str, bool] = {}
        for key in OPTION_IDS:
            if isinstance(overrides, dict) and key in overrides:
                chosen[key] = _flag(overrides[key])
            else:
                chosen[key] = stored[key]
        if features is not None:
            for definition in PRINT_OPTION_DEFS:
                key = definition["id"]
                if not self._supported(definition, features):
                    chosen[key] = False
        return chosen

    @staticmethod
    def _supported(definition: dict[str, Any], features: dict[str, bool]) -> bool:
        primary = definition.get("feature")
        if primary and features.get(primary) is True:
            return True
        for alt in definition.get("alt_features") or []:
            if features.get(alt) is True:
                return True
        # If features exist but do not mention this option at all, keep it
        # hidden when the printer advertises a feature list. The three core
        # calibration flags are explicit on every Kobra firmware seen.
        return False

    def public(self, features: dict[str, bool] | None = None) -> dict[str, Any]:
        toggles = self.toggles()
        options: list[dict[str, Any]] = []
        for definition in PRINT_OPTION_DEFS:
            supported = True if features is None else self._supported(definition, features)
            options.append(
                {
                    "id": definition["id"],
                    "label": definition["label"],
                    "description": definition["description"],
                    "supported": supported,
                    "enabled": toggles[definition["id"]],
                }
            )
        pa = dict(self.data.get("pa") or {})
        return {
            "mode": self.mode,
            "toggles": toggles,
            "options": options,
            "pa": pa,
        }

    # -- pressure advance ---------------------------------------------
    def pa(self) -> dict[str, Any]:
        return dict(self.data.get("pa") or {})

    def set_pa(
        self,
        value: float | None,
        *,
        source: str = "",
        smooth_time: float | None = None,
        clear: bool = False,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Store pressure advance information.

        Only a value set by the user (source ``user``) is treated as a manual
        PA value. Values discovered in sliced G-code or printer reports are
        automatic: they are kept for diagnostics but the UI shows ``Auto``.
        """
        pa = self.data.setdefault(
            "pa",
            {
                "mode": "auto",
                "value": None,
                "auto_value": None,
                "auto_source": "",
                "smooth_time": DEFAULT_SMOOTH_TIME,
                "source": "",
                "updated": 0.0,
            },
        )
        if clear:
            pa["mode"] = "auto"
            pa["value"] = None
            pa["source"] = ""
            pa["updated"] = time.time()
        elif value is not None:
            try:
                v = float(value)
            except (TypeError, ValueError):
                v = None
            if v is not None and v == v:  # finite (NaN check)
                v = round(v, 6)
                if source == "user":
                    pa["mode"] = "manual"
                    pa["value"] = v
                    pa["source"] = "user"
                    pa["updated"] = time.time()
                else:
                    pa["auto_value"] = v
                    pa["auto_source"] = source or pa.get("auto_source") or ""
                    if pa.get("mode") != "manual":
                        pa["mode"] = "auto"
                        pa["value"] = None
                        pa["source"] = source or "auto"
                        pa["updated"] = time.time()
        if smooth_time is not None:
            try:
                s = float(smooth_time)
            except (TypeError, ValueError):
                s = None
            if s is not None and s == s:
                pa["smooth_time"] = round(s, 6)
        if persist:
            self.save()
        return dict(pa)

    def clear_pa(self) -> dict[str, Any]:
        return self.set_pa(None, source="user", clear=True)
