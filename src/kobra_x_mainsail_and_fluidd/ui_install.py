"""Install / update Mainsail and Fluidd from their original GitHub releases."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import __version__
from .config import Config, load_config, save_config, ui_dir

UI_SOURCES: dict[str, dict[str, str]] = {
    "mainsail": {
        "repo": "mainsail-crew/mainsail",
        "asset": "mainsail.zip",
        "title": "Mainsail",
    },
    "fluidd": {
        "repo": "fluidd-core/fluidd",
        "asset": "fluidd.zip",
        "title": "Fluidd",
    },
}


class UiInstallError(RuntimeError):
    pass


@dataclass
class ReleaseInfo:
    ui: str
    tag: str
    url: str
    size: int | None = None


def _http_get_json(url: str, timeout: float = 15.0) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"kobra-x-mainsail-and-fluidd/{__version__}",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def latest_release(ui: str, timeout: float = 15.0) -> ReleaseInfo:
    if ui not in UI_SOURCES:
        raise UiInstallError(f"Unknown UI: {ui}")
    src = UI_SOURCES[ui]
    tag = ""
    url = f"https://github.com/{src['repo']}/releases/latest/download/{src['asset']}"
    size: int | None = None
    try:
        data = _http_get_json(f"https://api.github.com/repos/{src['repo']}/releases/latest", timeout)
        tag = str(data.get("tag_name") or "")
        for asset in data.get("assets") or []:
            if asset.get("name") == src["asset"] and asset.get("browser_download_url"):
                url = str(asset["browser_download_url"])
                size = int(asset.get("size") or 0) or None
                break
    except Exception:  # noqa: BLE001
        # GitHub API can be rate-limited without auth; the release download URL works.
        pass
    if not tag:
        tag = "latest"
    return ReleaseInfo(ui=ui, tag=tag, url=url, size=size)


def download(url: str, dest: Path, progress: Callable[[int, int | None], None] | None = None) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": f"kobra-x-mainsail-and-fluidd/{__version__}"})
    try:
        with urllib.request.urlopen(req, timeout=60.0) as resp:
            total_header = resp.headers.get("Content-Length")
            total = int(total_header) if total_header and total_header.isdigit() else None
            done = 0
            with dest.open("wb") as f:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done, total)
    except urllib.error.URLError as e:
        raise UiInstallError(f"Download failed: {e}") from e


def _extract_zip(zip_path: Path, dest: Path) -> None:
    try:
        with zipfile.ZipFile(zip_path) as zf:
            bad = zf.testzip()
            if bad is not None:
                raise UiInstallError(f"Corrupted archive member: {bad}")
            zf.extractall(dest)
    except zipfile.BadZipFile as e:
        raise UiInstallError(f"Downloaded file is not a valid ZIP: {e}") from e


def _find_web_root(extracted: Path) -> Path:
    if (extracted / "index.html").is_file():
        return extracted
    children = [p for p in extracted.iterdir() if p.is_dir()]
    for child in children:
        if (child / "index.html").is_file():
            return child
    raise UiInstallError("Archive does not contain index.html")


def install_ui(
    ui: str,
    version: str | None = None,
    progress: Callable[[str], None] | None = None,
) -> ReleaseInfo:
    """Download and install Mainsail/Fluidd from its original repository."""
    if ui not in UI_SOURCES:
        raise UiInstallError(f"Unknown UI: {ui}; expected mainsail or fluidd")

    def say(msg: str) -> None:
        if progress:
            progress(msg)

    rel = latest_release(ui)
    if version and version not in ("latest", rel.tag):
        src = UI_SOURCES[ui]
        tag = version if version.startswith("v") else f"v{version}"
        url = f"https://github.com/{src['repo']}/releases/download/{tag}/{src['asset']}"
        rel = ReleaseInfo(ui=ui, tag=tag, url=url, size=None)

    target = ui_dir() / ui
    ui_dir().mkdir(parents=True, exist_ok=True)
    say(f"Downloading {UI_SOURCES[ui]['title']} {rel.tag} from {rel.url}")
    with tempfile.TemporaryDirectory(prefix=f".{ui}-", dir=str(ui_dir())) as tmp_name:
        tmp = Path(tmp_name)
        archive = tmp / f"{ui}.zip"
        last = {"pct": -1}

        def on_progress(done: int, total: int | None) -> None:
            if total:
                pct = int(done * 100 / total)
                if pct >= last["pct"] + 10:
                    last["pct"] = pct
                    say(f"  {pct}% ({done // 1024} KiB / {total // 1024} KiB)")
            elif done and done // (1024 * 1024) != last["pct"]:
                last["pct"] = done // (1024 * 1024)
                say(f"  {done // 1024} KiB")

        download(rel.url, archive, on_progress)
        say("Extracting…")
        extract_dir = tmp / "extract"
        extract_dir.mkdir()
        _extract_zip(archive, extract_dir)
        web_root = _find_web_root(extract_dir)

        new_dir = ui_dir() / f".{ui}.new"
        old_dir = ui_dir() / f".{ui}.old"
        for stale in (new_dir, old_dir):
            if stale.exists():
                shutil.rmtree(stale)
        shutil.copytree(web_root, new_dir)

        if target.exists():
            os.replace(target, old_dir)
        try:
            os.replace(new_dir, target)
        except Exception:
            if old_dir.exists() and not target.exists():
                os.replace(old_dir, target)
            raise
        if old_dir.exists():
            shutil.rmtree(old_dir, ignore_errors=True)

    cfg = load_config()
    cfg.ui_versions[ui] = rel.tag
    cfg.ui = ui
    save_config(cfg)
    say(f"{UI_SOURCES[ui]['title']} {rel.tag} installed at {target}")
    return rel


def installed_version(ui: str) -> str | None:
    cfg = load_config()
    v = cfg.ui_versions.get(ui)
    if v:
        return v
    info = ui_dir() / ui / "release_info.json"
    if info.is_file():
        try:
            data = json.loads(info.read_text(encoding="utf-8"))
            return str(data.get("version") or data.get("tag") or "") or None
        except Exception:  # noqa: BLE001
            pass
    return None


def is_installed(ui: str) -> bool:
    return (ui_dir() / ui / "index.html").is_file()


def switch_ui(ui: str) -> None:
    if ui not in UI_SOURCES:
        raise UiInstallError(f"Unknown UI: {ui}")
    if not is_installed(ui):
        raise UiInstallError(
            f"{UI_SOURCES[ui]['title']} is not installed yet. Install it first from the UI menu."
        )
    cfg = load_config()
    cfg.ui = ui
    save_config(cfg)


def ui_status() -> list[dict[str, object]]:
    cfg = load_config()
    out: list[dict[str, object]] = []
    for name, src in UI_SOURCES.items():
        out.append(
            {
                "ui": name,
                "title": src["title"],
                "installed": is_installed(name),
                "version": installed_version(name),
                "active": cfg.ui == name,
            }
        )
    return out


def remove_ui(ui: str) -> None:
    if ui not in UI_SOURCES:
        raise UiInstallError(f"Unknown UI: {ui}")
    target = ui_dir() / ui
    if target.exists():
        shutil.rmtree(target)
    cfg = load_config()
    cfg.ui_versions.pop(ui, None)
    for p in cfg.printers:
        if p.ui_ports and ui in p.ui_ports:
            p.ui_ports.pop(ui, None)
    if cfg.ui == ui:
        remaining = [name for name in UI_SOURCES if is_installed(name)]
        if remaining:
            cfg.ui = remaining[0]
    save_config(cfg)
