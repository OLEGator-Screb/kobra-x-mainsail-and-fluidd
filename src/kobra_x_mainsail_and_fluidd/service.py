"""Background service management and the foreground `serve` daemon."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from .camera import ffmpeg_path
from .config import (
    Config,
    active_ui_dir,
    data_dir,
    gcodes_dir,
    load_config,
    log_path,
    pid_path,
    ui_dir,
)
from .gcode import GcodeStore
from .moonraker import MoonrakerServer
from .printer import PrinterBridge

log = logging.getLogger("kobra_x_mainsail_and_fluidd.service")


# ---------------------------------------------------------------------------
# PID / background process helpers
# ---------------------------------------------------------------------------

def read_pid() -> int | None:
    try:
        return int(pid_path().read_text().strip())
    except (OSError, ValueError):
        return None


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def is_running() -> bool:
    pid = read_pid()
    return pid is not None and pid_alive(pid)


def _write_pid() -> None:
    pid_path().parent.mkdir(parents=True, exist_ok=True)
    pid_path().write_text(str(os.getpid()) + "\n")


def _remove_pid() -> None:
    try:
        pid_path().unlink()
    except FileNotFoundError:
        pass


def start_background() -> tuple[bool, str]:
    if is_running():
        return True, f"already running (pid {read_pid()})"
    data_dir().mkdir(parents=True, exist_ok=True)
    log_file = log_path()
    with log_file.open("a", encoding="utf-8") as lf:
        lf.write(f"\n--- starting kobra-x-mainsail-and-fluidd {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
    with log_file.open("a", encoding="utf-8") as lf:
        proc = subprocess.Popen(
            [sys.executable, "-m", "kobra_x_mainsail_and_fluidd", "serve"],
            stdin=subprocess.DEVNULL,
            stdout=lf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    deadline = time.time() + 6.0
    while time.time() < deadline:
        if proc.poll() is not None:
            return False, f"daemon exited immediately (see {log_file})"
        if is_running():
            return True, f"started (pid {read_pid()})"
        time.sleep(0.1)
    return False, f"daemon did not start (see {log_file})"


def stop_background(timeout: float = 10.0) -> tuple[bool, str]:
    pid = read_pid()
    if pid is None or not pid_alive(pid):
        _remove_pid()
        return True, "not running"
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        _remove_pid()
        return True, "not running"
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not pid_alive(pid):
            _remove_pid()
            return True, f"stopped (pid {pid})"
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    _remove_pid()
    return True, f"killed (pid {pid})"


def restart_background() -> tuple[bool, str]:
    was = is_running()
    ok, msg = stop_background()
    if not ok:
        return ok, msg
    ok, msg2 = start_background()
    return ok, msg2


def tail_log(lines: int = 60) -> str:
    path = log_path()
    if not path.exists():
        return "(no log file yet)"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return f"(cannot read log: {e})"
    return "\n".join(text.splitlines()[-lines:])


def install_systemd_user() -> tuple[bool, str]:
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit_file = unit_dir / "kobra-x-mainsail-and-fluidd.service"
    unit = f"""[Unit]
Description=Kobra X Mainsail and Fluidd (Moonraker bridge for Anycubic Kobra + Mainsail/Fluidd)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart={sys.executable} -m kobra_x_mainsail_and_fluidd serve
Restart=on-failure
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
"""
    unit_file.write_text(unit, encoding="utf-8")
    try:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False, capture_output=True)
        proc = subprocess.run(
            ["systemctl", "--user", "enable", "--now", "kobra-x-mainsail-and-fluidd.service"],
            check=False,
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            return True, (
                f"systemd user service installed and started: {unit_file}\n"
                "Tip: run 'loginctl enable-linger $USER' to keep it running without an open session."
            )
        return True, (
            f"Unit written to {unit_file}, but systemctl returned an error:\n{proc.stderr.strip()}\n"
            "Run: systemctl --user daemon-reload && systemctl --user enable --now kobra-x-mainsail-and-fluidd.service"
        )
    except FileNotFoundError:
        return True, (
            f"Unit written to {unit_file}, but systemctl was not found.\n"
            "Copy the unit into /etc/systemd/system/ if you use another init system."
        )


# ---------------------------------------------------------------------------
# Foreground daemon
# ---------------------------------------------------------------------------

class BridgeDaemon:
    def __init__(self, config: Config):
        self.config = config
        self.gcode_store = GcodeStore(gcodes_dir())
        self.bridges: list[PrinterBridge] = []
        self.servers: list[MoonrakerServer] = []

    async def run(self) -> None:
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()

        def _signal() -> None:
            stop_event.set()

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, _signal)
            except NotImplementedError:
                pass

        _write_pid()
        try:
            if not self.config.printers:
                log.error("No printers configured. Add one with the TUI or `kobra-x-mainsail-and-fluidd add <IP>`.")
            ui_root = active_ui_dir(self.config.ui)
            if not (ui_root / "index.html").is_file():
                log.warning(
                    "No web UI installed in %s. Install Mainsail/Fluidd from the TUI.", ui_root
                )
            if not ffmpeg_path():
                log.warning(
                    "ffmpeg not found: webcam stream and snapshots are disabled "
                    "(install it, e.g. `sudo apt install ffmpeg`, then restart kobra-x-mainsail-and-fluidd)."
                )
            for p in self.config.printers:
                bridge = PrinterBridge(p, data_dir(), self.gcode_store)
                server = MoonrakerServer(bridge, p.port, ui_root, data_dir())
                bridge.on_state_changed = server.schedule_push
                try:
                    bridge.start()
                    await server.start()
                except OSError as e:
                    log.error("Cannot listen on port %d for %s: %s", p.port, p.name, e)
                    await bridge.stop()
                    continue
                except Exception as e:  # noqa: BLE001
                    log.error("Failed to start printer %s: %s", p.name, e)
                    await bridge.stop()
                    continue
                self.bridges.append(bridge)
                self.servers.append(server)
            if self.config.printers:
                log.info(
                    "Kobra X Mainsail and Fluidd ready: %d printer(s), UI=%s (%s)",
                    len(self.bridges),
                    self.config.ui,
                    ui_root,
                )
            await stop_event.wait()
        finally:
            log.info("Stopping Kobra X Mainsail and Fluidd…")
            for server in self.servers:
                try:
                    await server.stop()
                except Exception:  # noqa: BLE001
                    pass
            for bridge in self.bridges:
                try:
                    await bridge.stop()
                except Exception:  # noqa: BLE001
                    pass
            _remove_pid()


def serve_forever(verbose: bool = False) -> int:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    cfg = load_config()
    daemon = BridgeDaemon(cfg)
    try:
        asyncio.run(daemon.run())
    except KeyboardInterrupt:
        return 0
    return 0
