"""G-code storage and metadata parsing (Moonraker-compatible).

Parsing follows the same conventions as OrcaSlicer / PrusaSlicer G-code headers:
estimated time, layer heights, layer count, filament usage, embedded PNG
thumbnails and EXCLUDE_OBJECT_DEFINE object names.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any

ALLOWED_EXTENSIONS = (".gcode", ".bgcode")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class GcodeError(RuntimeError):
    pass


def is_allowed_filename(name: str) -> bool:
    return name.lower().endswith(ALLOWED_EXTENSIONS)


def sanitize_relpath(name: str) -> str:
    """Normalise a user provided path inside the gcodes root (no traversal)."""
    raw = name.replace("\\", "/").strip()
    parts: list[str] = []
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise GcodeError("Invalid path")
        parts.append(part)
    if not parts:
        raise GcodeError("Empty filename")
    return "/".join(parts)


def _head_and_tail(data: bytes, head: int, tail: int) -> str:
    h = data[: min(head, len(data))].decode("utf-8", "replace")
    t = data[-tail:].decode("utf-8", "replace") if len(data) > tail else ""
    return h + "\n" + t


def parse_estimated_time(data: bytes) -> int:
    text = _head_and_tail(data, 16384, 65536)
    m = re.search(r";[ \t]*total estimated time:[ \t]*(.*)", text) or re.search(
        r";[ \t]*estimated printing time \(normal mode\)[ \t]*=[ \t]*(.*)", text
    )
    if not m:
        return 0
    secs = 0
    for num, unit in re.findall(r"(\d+)\s*([hms])", m.group(1)):
        v = int(num)
        if unit == "h":
            secs += v * 3600
        elif unit == "m":
            secs += v * 60
        else:
            secs += v
    return secs


def parse_layer_heights(data: bytes) -> tuple[float, float]:
    text = _head_and_tail(data, 131072, 65536)

    def grab(pattern: str) -> float:
        m = re.search(pattern, text)
        if not m:
            return 0.0
        try:
            v = float(m.group(1))
            return v if math.isfinite(v) else 0.0
        except ValueError:
            return 0.0

    layer_height = grab(r";[ \t]*layer_height[ \t]*=[ \t]*([0-9.]+)")
    first_layer_height = (
        grab(r";[ \t]*initial_layer_print_height[ \t]*=[ \t]*([0-9.]+)")
        or grab(r";[ \t]*first_layer_height[ \t]*=[ \t]*([0-9.]+)")
        or layer_height
    )
    return layer_height, first_layer_height


def parse_layer_count(data: bytes) -> int:
    text = _head_and_tail(data, 262144, 131072)
    for pattern in (
        r";[ \t]*total layer number[ \t]*[:=][ \t]*(\d+)",
        r";[ \t]*layer_count[ \t]*[:=][ \t]*(\d+)",
        r";[ \t]*total_layers[ \t]*[:=][ \t]*(\d+)",
    ):
        m = re.search(pattern, text)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                pass
    # Fallback: count layer changes (scan the whole file, cached by the store).
    return len(re.findall(rb"(?m)^;[ \t]*LAYER_CHANGE[ \t]*\r?$", data))


def extract_thumbnail(data: bytes) -> str:
    begin = b"; thumbnail begin"
    end_marker = b"; thumbnail end"
    best = ""
    pos = 0
    while True:
        start = data.find(begin, pos)
        if start == -1:
            break
        line_end = data.find(b"\n", start)
        if line_end == -1:
            break
        end = data.find(end_marker, line_end)
        if end == -1:
            break
        lines = data[line_end + 1 : end].decode("ascii", "ignore").split("\n")
        block = "".join(
            (line[2:] if line.startswith("; ") else line).strip() for line in lines
        )
        if len(block) > len(best):
            best = block
        pos = end + len(end_marker)
    return best


def _split_list(raw: str, sep: str) -> list[str]:
    return [s.strip() for s in raw.split(sep) if s.strip()]


def _number_list(raw: str) -> list[float]:
    out: list[float] = []
    for s in re.split(r"[;,]", raw):
        s = s.strip()
        if not s:
            continue
        try:
            out.append(float(s))
        except ValueError:
            pass
    return out


def extract_filament_info(data: bytes) -> list[dict[str, Any]]:
    header = _head_and_tail(data, 131072, 131072)
    colors: list[str] = []
    materials: list[str] = []
    paint_hint = 0
    tool_order: list[int] = []
    used_mm: list[float] = []
    used_g: list[float] = []
    densities: list[float] = []
    diameters: list[float] = []

    for line in header.split("\n"):
        if re.match(r"^\s*;\s*filament_colour\s*=", line):
            colors = [c.lstrip("#") for c in _split_list(line.split("=", 1)[1], ";")]
        elif re.match(r"^\s*;\s*filament_multi_colour\s*=", line) and not colors:
            colors = [c.lstrip("#") for c in _split_list(line.split("=", 1)[1], ";")]
        elif re.match(r"^\s*;\s*filament_type\s*=", line):
            materials = [s.strip() for s in re.split(r"[;,]", line.split("=", 1)[1]) if s.strip()]
            paint_hint = max(paint_hint, len(materials))
        elif re.match(r"^\s*;\s*filament used \[mm\]\s*=", line):
            used_mm = _number_list(line.split("=", 1)[1])
        elif re.match(r"^\s*;\s*filament used \[g\]\s*=", line):
            used_g = _number_list(line.split("=", 1)[1])
        elif re.match(r"^\s*;\s*filament_(density|diameter)\s*[:=]", line):
            parts = _number_list(line.split(":", 1)[-1].split("=", 1)[-1])
            paint_hint = max(paint_hint, len(parts))
            if "filament_density" in line:
                densities = parts
            else:
                diameters = parts
        elif re.match(r"^\s*;\s*filament\s*:", line):
            tool_order = []
            for p in line.split(":", 1)[1].split(","):
                try:
                    tool_order.append(int(p.strip()))
                except ValueError:
                    pass

    total = max(len(colors), len(materials), paint_hint, max(tool_order, default=0))
    if total <= 0:
        return []
    colors += ["FFFFFF"] * (total - len(colors))
    materials += ["PLA"] * (total - len(materials))

    used_body = {int(m.group(1)) for m in re.finditer(rb"(?m)^[ \t]*T(\d+)\b", data)}
    used_header = {max(0, n - 1) for n in tool_order}

    result: list[dict[str, Any]] = []
    for i in range(total):
        hex_color = colors[i] or "FFFFFF"
        is_used = (i in used_body) if used_body else ((i in used_header) if used_header else True)
        item: dict[str, Any] = {
            "slotIndex": i,
            "colorHex": "#" + hex_color.upper(),
            "material": materials[i] or "PLA",
            "isUsed": is_used,
            "usedMm": used_mm[i] if i < len(used_mm) else None,
            "usedG": None,
        }
        if len(used_g) == len(used_mm) and i < len(used_g):
            item["usedG"] = used_g[i]
        elif i < len(used_mm):
            density = densities[i] if i < len(densities) else (densities[0] if densities else 0)
            diameter = diameters[i] if i < len(diameters) else (diameters[0] if diameters else 0)
            if density > 0 and diameter > 0:
                grams = used_mm[i] * math.pi * (diameter / 2) ** 2 * density / 1000
                item["usedG"] = round(grams, 2)
        result.append(item)
    return result


def extract_pressure_advance(data: bytes) -> dict[str, Any] | None:
    """Find the pressure advance written by the slicer or G-code.

    OrcaSlicer-KX stores the filament PA in the header
    (``; pressure_advance = 0.036``) and emits
    ``SET_PRESSURE_ADVANCE ADVANCE=0.036`` in the filament start G-code;
    PrusaSlicer-style files may use ``M900 K0.036``. The returned value is
    the last explicit command in the file if there is one, otherwise the
    header value when ``enable_pressure_advance`` is not disabled.
    """
    head_text = data[: min(len(data), 1024 * 1024)].decode("utf-8", "replace")
    tail_text = data[-min(len(data), 512 * 1024) :].decode("utf-8", "replace") if len(data) > 1024 * 1024 else ""
    text = head_text + "\n" + tail_text

    out: dict[str, Any] = {}
    enabled = True
    m = re.search(r"(?m)^;[ \t]*enable_pressure_advance[ \t]*=[ \t]*([^\s;]+)", head_text)
    if m and m.group(1).strip().lower() in ("0", "false", "no", "off"):
        enabled = False

    def set_values(raw: str, source: str) -> None:
        nums = _number_list(raw)
        if not nums:
            return
        val = next((n for n in nums if n > 0), nums[0])
        if math.isfinite(val):
            out["value"] = round(val, 6)
            out["source"] = source

    # Header comments (a single value or one per filament).
    for m in re.finditer(r"(?m)^;[ \t]*pressure_advance[ \t]*=[ \t]*([^\r\n]+)", head_text):
        if enabled:
            set_values(m.group(1), "slicer")
    for m in re.finditer(
        r"(?m)^;[ \t]*pressure_advance_smooth_time[ \t]*=[ \t]*([0-9.]+)", head_text
    ):
        try:
            out["smooth_time"] = round(float(m.group(1)), 6)
        except ValueError:
            pass

    # Explicit commands override the header value.
    cmd_source = "gcode"
    for m in re.finditer(r"(?im)SET_PRESSURE_ADVANCE\b([^\r\n]*)", text):
        args = m.group(1)
        adv = re.search(r"\bADVANCE=(-?[0-9.]+)", args, re.IGNORECASE)
        smooth = re.search(r"\bSMOOTH_TIME=(-?[0-9.]+)", args, re.IGNORECASE)
        if adv:
            try:
                v = float(adv.group(1))
                if math.isfinite(v):
                    out["value"] = round(v, 6)
                    out["source"] = cmd_source
            except ValueError:
                pass
        if smooth:
            try:
                s = float(smooth.group(1))
                if math.isfinite(s):
                    out["smooth_time"] = round(s, 6)
            except ValueError:
                pass
    for m in re.finditer(r"(?im)(?:^|[\s;])M900\b([^\r\n]*)", text):
        k = re.search(r"\bK(-?[0-9.]+)", m.group(1), re.IGNORECASE)
        if k:
            try:
                v = float(k.group(1))
                if math.isfinite(v):
                    out["value"] = round(v, 6)
                    out["source"] = cmd_source
            except ValueError:
                pass

    if "value" not in out:
        return None
    return out


def extract_object_names(data: bytes) -> list[str]:
    text = _head_and_tail(data, 2 * 1024 * 1024, 256 * 1024)
    return sorted(set(re.findall(r"(?m)^EXCLUDE_OBJECT_DEFINE\s+NAME=(\S+)", text)))


def parse_gcode_metadata(data: bytes) -> dict[str, Any]:
    layer_height, first_layer_height = parse_layer_heights(data)
    layer_count = parse_layer_count(data)
    est = parse_estimated_time(data)
    filaments = extract_filament_info(data)
    objects = extract_object_names(data)
    thumb_b64 = extract_thumbnail(data)
    pa = extract_pressure_advance(data)
    total_mm = sum(f["usedMm"] or 0 for f in filaments)
    total_g = sum(f["usedG"] or 0 for f in filaments)
    object_height = (
        round(first_layer_height + max(0, layer_count - 1) * layer_height, 3)
        if layer_height and layer_count
        else 0
    )
    return {
        "estimated_time": est or None,
        "layer_height": layer_height or None,
        "first_layer_height": first_layer_height or None,
        "layer_count": layer_count or None,
        "object_height": object_height or None,
        "filament_total": round(total_mm, 1) if total_mm else None,
        "filament_weight_total": round(total_g, 2) if total_g else None,
        "filaments": filaments,
        "objects": objects,
        "thumbnail_b64": thumb_b64,
        "pressure_advance": (pa or {}).get("value"),
        "pressure_advance_smooth_time": (pa or {}).get("smooth_time"),
        "pressure_advance_source": (pa or {}).get("source"),
    }


def png_info(png: bytes) -> tuple[int, int] | None:
    if len(png) < 24 or not png.startswith(PNG_SIGNATURE):
        return None
    width = int.from_bytes(png[16:20], "big")
    height = int.from_bytes(png[20:24], "big")
    return width, height


def thumb_name(filename: str) -> str:
    return base64.urlsafe_b64encode(filename.encode("utf-8")).decode("ascii").rstrip("=") + ".png"


def thumb_filename_from_url(name: str) -> str:
    raw = name[:-4] if name.lower().endswith(".png") else name
    pad = "=" * (-len(raw) % 4)
    return base64.urlsafe_b64decode(raw + pad).decode("utf-8")


class GcodeStore:
    """Local G-code library shared by the bridge and served to the UI."""

    def __init__(self, root: Path, store_id: str = "default"):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.thumbs_dir = self.root / ".thumbs"
        self.thumbs_dir.mkdir(exist_ok=True)
        self._meta_cache: dict[str, tuple[float, int, dict[str, Any]]] = {}
        self._hash_cache: dict[str, tuple[float, int, str]] = {}

    # -- paths ---------------------------------------------------------
    def path_for(self, filename: str) -> Path:
        rel = sanitize_relpath(filename)
        p = (self.root / rel).resolve()
        try:
            p.relative_to(self.root.resolve())
        except ValueError as e:
            raise GcodeError("Invalid path") from e
        return p

    # -- CRUD ----------------------------------------------------------
    def save(self, filename: str, data: bytes) -> str:
        rel = sanitize_relpath(filename)
        if not is_allowed_filename(rel):
            raise GcodeError("Only G-code files are allowed (.gcode, .bgcode)")
        path = self.path_for(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".part")
        tmp.write_bytes(data)
        os.replace(tmp, path)
        self._meta_cache.pop(rel, None)
        self._hash_cache.pop(rel, None)
        return rel

    def exists(self, filename: str) -> bool:
        try:
            return self.path_for(filename).is_file()
        except GcodeError:
            return False

    def read_data(self, filename: str) -> bytes:
        return self.path_for(filename).read_bytes()

    def size(self, filename: str) -> int:
        return self.path_for(filename).stat().st_size

    def md5(self, filename: str) -> str:
        rel = sanitize_relpath(filename)
        path = self.path_for(rel)
        st = path.stat()
        cached = self._hash_cache.get(rel)
        if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
            return cached[2]
        h = hashlib.md5()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        digest = h.hexdigest()
        self._hash_cache[rel] = (st.st_mtime, st.st_size, digest)
        return digest

    def delete(self, filename: str) -> None:
        rel = sanitize_relpath(filename)
        path = self.path_for(rel)
        if not path.is_file():
            raise GcodeError("File not found")
        path.unlink()
        self._meta_cache.pop(rel, None)
        self._hash_cache.pop(rel, None)
        thumb = self.thumbs_dir / thumb_name(rel)
        try:
            thumb.unlink()
        except FileNotFoundError:
            pass

    def list(self, root: str = "gcodes") -> list[dict[str, Any]]:
        if root != "gcodes":
            return []
        out: list[dict[str, Any]] = []
        for path in sorted(self.root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(self.root).as_posix()
            if rel.startswith("."):
                continue
            if not is_allowed_filename(rel):
                continue
            st = path.stat()
            out.append(
                {
                    "path": rel,
                    "modified": st.st_mtime,
                    "size": st.st_size,
                    "permissions": "rw",
                    "type": "file",
                    "root": "gcodes",
                }
            )
        return out

    def metadata(self, filename: str) -> dict[str, Any]:
        rel = sanitize_relpath(filename)
        path = self.path_for(rel)
        if not path.is_file():
            raise GcodeError("File not found")
        st = path.stat()
        cached = self._meta_cache.get(rel)
        if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
            meta = dict(cached[2])
        else:
            data = path.read_bytes()
            parsed = parse_gcode_metadata(data)
            meta = {
                "filename": rel,
                "size": st.st_size,
                "modified": st.st_mtime,
                "created": st.st_ctime,
                "estimated_time": parsed["estimated_time"],
                "layer_height": parsed["layer_height"],
                "first_layer_height": parsed["first_layer_height"],
                "layer_count": parsed["layer_count"],
                "object_height": parsed["object_height"],
                "filament_total": parsed["filament_total"],
                "filament_weight_total": parsed["filament_weight_total"],
                "filaments": parsed["filaments"],
                "objects": parsed["objects"],
                "pressure_advance": parsed.get("pressure_advance"),
                "pressure_advance_smooth_time": parsed.get("pressure_advance_smooth_time"),
                "thumbnails": [],
            }
            thumb_b64 = parsed["thumbnail_b64"]
            if thumb_b64:
                try:
                    png = base64.b64decode(thumb_b64, validate=False)
                except Exception:  # noqa: BLE001
                    png = b""
                info = png_info(png)
                if info:
                    w, h = info
                    tname = thumb_name(rel)
                    (self.thumbs_dir / tname).write_bytes(png)
                    meta["thumbnails"] = [
                        {
                            "width": w,
                            "height": h,
                            "size": len(png),
                            "relative_path": f".thumbs/{tname}",
                        }
                    ]
            self._meta_cache[rel] = (st.st_mtime, st.st_size, meta)
        meta["filename"] = rel
        meta["size"] = st.st_size
        meta["modified"] = st.st_mtime
        return meta

    def thumbnail(self, encoded_name: str) -> bytes | None:
        name = encoded_name if encoded_name.lower().endswith(".png") else encoded_name + ".png"
        safe = os.path.basename(name)
        p = self.thumbs_dir / safe
        if not p.is_file():
            return None
        return p.read_bytes()

    def thumbnail_for(self, filename: str) -> bytes | None:
        return self.thumbnail(thumb_name(filename))
