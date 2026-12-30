"""KIAUH-style interactive TUI for Kobra X Mainsail and Fluidd.

Plain ANSI + input() so it works over SSH on any Linux box without extra deps.
"""

from __future__ import annotations

import os
import sys
import time

from . import __version__
from .config import load_config, log_path, ui_dir
from .credentials import KobraCredentialError, fetch_printer_credentials
from .operations import (
    OperationError,
    add_printer_from_ip,
    ensure_not_printing,
    printer_live_summary,
    remove_printer_by_key,
    rename_printer,
    restart_if_running,
    set_printer_port,
    set_printer_ui_port,
    ui_endpoints_for,
)
from .printer import local_ip_for
from .service import (
    install_systemd_user,
    is_running,
    read_pid,
    restart_background,
    start_background,
    stop_background,
    tail_log,
)
from .ui_install import (
    UI_SOURCES,
    UiInstallError,
    install_ui,
    remove_ui,
    switch_ui,
    ui_status,
)

USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _c(text: str, code: str) -> str:
    if not USE_COLOR:
        return text
    return f"\033[{code}m{text}\033[0m"


def bold(s: str) -> str:
    return _c(s, "1")


def cyan(s: str) -> str:
    return _c(s, "36")


def green(s: str) -> str:
    return _c(s, "32")


def yellow(s: str) -> str:
    return _c(s, "33")


def red(s: str) -> str:
    return _c(s, "31")


def dim(s: str) -> str:
    return _c(s, "2")


LOGO = r"""
 _  __     _              ____       _     _
| |/ /___ | |__  _ __ __ _| __ ) _ __(_) __| | __ _  ___
| ' // _ \| '_ \| '__/ _` |  _ \| '__| |/ _` |/ _` |/ _ \
| . \ (_) | |_) | | | (_| | |_) | |  | | (_| | (_| |  __/
|_|\_\___/|_.__/|_|  \__,_|____/|_|  |_|\__,_|\__, |\___|
                                               |___/
"""


def clear_screen() -> None:
    if USE_COLOR:
        sys.stdout.write("\033[2J\033[H")
        sys.stdout.flush()


def pause(msg: str = "Press Enter to return…") -> None:
    try:
        input(dim(msg))
    except EOFError:
        raise


def ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        value = input(f"{cyan('?')} {prompt}{suffix}: ").strip()
    except EOFError:
        raise
    return value or default


def confirm(prompt: str, default: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    try:
        value = input(f"{cyan('?')} {prompt} [{hint}]: ").strip().lower()
    except EOFError:
        raise
    if not value:
        return default
    return value in ("y", "yes", "д", "да")


def header(title: str) -> None:
    clear_screen()
    print(cyan(LOGO.rstrip()))
    print(bold(f"  {title}"))
    print(dim("  " + "─" * 70))
    print()


def status_block() -> None:
    cfg = load_config()
    running = is_running()
    daemon = green(f"running (pid {read_pid()})") if running else yellow("stopped")
    print(f"  Daemon:    {daemon}")
    ui_parts: list[str] = []
    for item in ui_status():
        if item["installed"]:
            mark = green("active") if item["active"] else dim("installed")
            ui_parts.append(f"{item['title']} {item['version'] or ''} ({mark})")
        else:
            ui_parts.append(dim(f"{item['title']} not installed"))
    print(f"  Web UI:    {'  |  '.join(ui_parts)}")
    print(f"  Printers:  {len(cfg.printers)}")
    print()


def choose(title: str, options: list[tuple[str, str]], back_label: str = "Back") -> str:
    while True:
        header(title)
        for key, label in options:
            print(f"  {cyan(key + ')')} {label}")
        print(f"  {cyan('b)')} {back_label}")
        print()
        try:
            choice = input(f"{bold('Select')} › {cyan('')}").strip().lower()
        except EOFError:
            return "b"
        if choice in ("b", "back", "q", ""):
            return "b"
        if any(choice == key for key, _ in options):
            return choice
        print(red("Invalid choice."))
        time.sleep(0.5)


# ---------------------------------------------------------------------------
# UI install menu
# ---------------------------------------------------------------------------

def menu_ui() -> None:
    while True:
        key = choose(
            "Web UI — install Mainsail / Fluidd from original repositories",
            [
                ("1", f"{bold('Install / update Mainsail')}  ({dim('mainsail-crew/mainsail')})"),
                ("2", f"{bold('Install / update Fluidd')}   ({dim('fluidd-core/fluidd')})"),
                ("3", "Switch active UI (Mainsail / Fluidd)"),
                ("4", "Remove an installed UI"),
                ("5", "Set a dedicated port for Mainsail / Fluidd"),
            ],
        )
        if key == "b":
            return
        if key in ("1", "2"):
            ui = "mainsail" if key == "1" else "fluidd"
            _install_ui_flow(ui)
        elif key == "3":
            _switch_ui_flow()
        elif key == "4":
            _remove_ui_flow()
        elif key == "5":
            _ui_port_flow()


def _install_ui_flow(ui: str) -> None:
    title = UI_SOURCES[ui]["title"]
    cfg = load_config()
    current = cfg.ui_versions.get(ui)
    header(f"Install / update {title}")
    if current:
        print(f"  Currently installed: {title} {current} in {ui_dir() / ui}")
    else:
        print(f"  {title} is not installed yet.")
    print(f"  Source: https://github.com/{UI_SOURCES[ui]['repo']}/releases")
    print()
    if not confirm(f"Download and install the latest {title} release now?", True):
        return
    print()
    try:
        rel = install_ui(ui, progress=lambda m: print(f"  {m}", flush=True))
    except UiInstallError as e:
        print(red(f"\n  Installation failed: {e}"))
        pause()
        return
    print(green(f"\n  {title} {rel.tag} installed and set as the active UI."))
    msg = restart_if_running()
    if msg:
        print(yellow(f"  {msg}"))
    else:
        print(dim("  Start the service from the Service menu to serve the UI."))
    print(dim("  Open http://<server-ip>:<printer-port>/ for each configured printer."))
    pause()


def _switch_ui_flow() -> None:
    header("Switch active web UI")
    cfg = load_config()
    installed = [i for i in ui_status() if i["installed"]]
    if not installed:
        print(yellow("  No web UI is installed yet. Install Mainsail or Fluidd first."))
        pause()
        return
    for n, item in enumerate(installed, 1):
        active = " (active)" if item["active"] else ""
        print(f"  {n}) {item['title']} {item['version'] or ''}{active}")
    print()
    try:
        choice = input(f"{bold('Select')} › ").strip()
    except EOFError:
        return
    try:
        idx = int(choice) - 1
        item = installed[idx]
    except (ValueError, IndexError):
        print(red("Invalid choice."))
        pause()
        return
    switch_ui(str(item["ui"]))
    print(green(f"  Active UI: {item['title']}"))
    msg = restart_if_running()
    if msg:
        print(yellow(f"  {msg}"))
    pause()


def _ui_port_flow() -> None:
    header("Dedicated web UI port")
    print(dim("  Give Mainsail or Fluidd its own port so both UIs can be open at once."))
    print(dim("  Use the printer's primary port to pin a UI there; 'off' clears the dedicated port."))
    print()
    print("  1) Mainsail")
    print("  2) Fluidd")
    print()
    try:
        choice = input(f"{bold('Select UI')} › ").strip()
    except EOFError:
        return
    ui = {"1": "mainsail", "2": "fluidd"}.get(choice)
    if not ui:
        print(red("Invalid choice."))
        pause()
        return
    p = _choose_printer()
    if not p:
        return
    current = (p.ui_ports or {}).get(ui)
    current_text = str(current) if current else "not set"
    value = ask(f"Port for {UI_SOURCES[ui]['title']} (currently {current_text}; 'off' to clear)", "").strip()
    if not value:
        return
    port: int | None
    if value.lower() in ("off", "none", "clear"):
        port = None
    else:
        try:
            port = int(value)
        except ValueError:
            print(red("Invalid port."))
            pause()
            return
    try:
        ensure_not_printing()
        p = set_printer_ui_port(p.id, ui, port)
    except OperationError as e:
        print(red(f"\n  {e}"))
        pause()
        return
    title = UI_SOURCES[ui]["title"]
    if port is None:
        print(green(f"\n  {title}: dedicated port cleared for '{p.name}'."))
    else:
        print(green(f"\n  {title} for '{p.name}' will be served on port {port}."))
    msg = restart_if_running()
    if msg:
        print(yellow(f"  {msg}"))
    pause()


def _remove_ui_flow() -> None:
    header("Remove an installed web UI")
    installed = [i for i in ui_status() if i["installed"]]
    if not installed:
        print(dim("  Nothing to remove."))
        pause()
        return
    for n, item in enumerate(installed, 1):
        print(f"  {n}) {item['title']} {item['version'] or ''}")
    print()
    try:
        choice = input(f"{bold('Select')} › ").strip()
        idx = int(choice) - 1
        item = installed[idx]
    except (ValueError, IndexError, EOFError):
        return
    title = str(item["title"])
    if not confirm(f"Remove {title} from {ui_dir() / str(item['ui'])}?", False):
        return
    remove_ui(str(item["ui"]))
    print(green(f"  {title} removed."))
    msg = restart_if_running()
    if msg:
        print(yellow(f"  {msg}"))
    pause()


# ---------------------------------------------------------------------------
# Printers menu
# ---------------------------------------------------------------------------

def menu_printers() -> None:
    while True:
        key = choose(
            "Anycubic Kobra printers",
            [
                ("1", bold("List printers") + " and live status"),
                ("2", bold("Add printer") + " by IP (auto-recovers LAN credentials)"),
                ("3", "Remove printer"),
                ("4", "Rename printer"),
                ("5", "Change bridge / web UI port"),
            ],
        )
        if key == "b":
            return
        if key == "1":
            _list_printers_flow()
        elif key == "2":
            _add_printer_flow()
        elif key == "3":
            _remove_printer_flow()
        elif key == "4":
            _rename_printer_flow()
        elif key == "5":
            _change_port_flow()


def _list_printers_flow() -> None:
    header("Configured printers")
    cfg = load_config()
    if not cfg.printers:
        print(dim("  No printers configured yet. Use 'Add printer' and enter the IP."))
        print(dim("  Make sure LAN mode is enabled in the printer settings."))
        pause()
        return
    running = is_running()
    for p in cfg.printers:
        host = local_ip_for(p.ip)
        summary = printer_live_summary(p.port) if running else "daemon stopped"
        print(bold(f"  ● {p.name}"))
        print(f"    id:        {p.id}")
        print(f"    ip:        {p.ip}  (modeId {p.mode_id}, model {p.model or p.spec.name})")
        print(f"    bridge:    {cyan(f'http://{host}:{p.port}')}   local: {dim(f'http://localhost:{p.port}')}")
        if p.ui_ports:
            ports = ", ".join(f"{ui}={port}" for ui, port in sorted(p.ui_ports.items()))
            print(f"    UI ports:  {ports}")
        print(f"    state:     {summary}")
        print()
    pause()


def _add_printer_flow() -> None:
    header("Add an Anycubic Kobra printer")
    print(dim("  Requirements: same LAN, and Settings → LAN mode enabled on the printer."))
    print(dim("  Credentials are recovered automatically from the printer's local HTTP API."))
    print()
    ip = ask("Printer IP address (e.g. 192.168.1.50)")
    if not ip:
        return
    name = ask("Display name (optional)", "")
    http_port = ask("Printer HTTP port", "18910")
    mqtt_port = ask("Printer MQTT/TLS port", "9883")
    bridge_port = ask("Bridge / web UI port (blank = auto)", "").strip()
    try:
        http_port_i = int(http_port)
        mqtt_port_i = int(mqtt_port)
        bridge_port_i = int(bridge_port) if bridge_port else None
    except ValueError:
        print(red("Invalid port."))
        pause()
        return
    print()
    try:
        printer = add_printer_from_ip(
            ip,
            http_port=http_port_i,
            mqtt_port=mqtt_port_i,
            name=name or None,
            progress=lambda m: print(f"  {m}"),
            bridge_port=bridge_port_i,
        )
    except (OperationError, KobraCredentialError) as e:
        print(red(f"\n  Failed: {e}"))
        pause()
        return
    print(green(f"\n  Printer '{printer.name}' added on bridge port {printer.port}."))
    if is_running():
        ok, msg = restart_background()
        print(green(f"  Service restarted: {msg}") if ok else red(f"  Service restart failed: {msg}"))
    else:
        if confirm("Start the bridge service now?", True):
            ok, msg = start_background()
            print(green(f"  {msg}") if ok else red(f"  {msg}"))
    host = local_ip_for(printer.ip)
    print(f"  URL: {cyan(f'http://{host}:{printer.port}/')}")
    pause()


def _change_port_flow() -> None:
    header("Change bridge / web UI port")
    p = _choose_printer()
    if not p:
        return
    print(dim("  The Moonraker API and active web UI are served on this port (default 7125)."))
    value = ask("New port", str(p.port)).strip()
    if not value:
        return
    try:
        port = int(value)
    except ValueError:
        print(red("Invalid port."))
        pause()
        return
    try:
        ensure_not_printing()
        p = set_printer_port(p.id, port)
    except OperationError as e:
        print(red(f"\n  {e}"))
        pause()
        return
    host = local_ip_for(p.ip)
    print(green(f"\n  Bridge/UI port for '{p.name}' set to {p.port}."))
    print(f"  URL: {cyan(f'http://{host}:{p.port}/')}")
    msg = restart_if_running()
    if msg:
        print(yellow(f"  {msg}"))
    pause()


def _choose_printer(prompt: str = "Select printer"):
    cfg = load_config()
    if not cfg.printers:
        print(yellow("  No printers configured."))
        pause()
        return None
    for n, p in enumerate(cfg.printers, 1):
        print(f"  {n}) {p.name}  {dim('id=' + p.id + '  ip=' + p.ip)}")
    print()
    try:
        choice = input(f"{bold(prompt)} › ").strip()
        idx = int(choice) - 1
        return cfg.printers[idx]
    except (ValueError, IndexError, EOFError):
        return None


def _remove_printer_flow() -> None:
    header("Remove printer")
    p = _choose_printer()
    if not p:
        return
    if not confirm(f"Remove '{p.name}' ({p.ip}) from Kobra X Mainsail and Fluidd?", False):
        return
    remove_printer_by_key(p.id)
    print(green("  Removed."))
    msg = restart_if_running()
    if msg:
        print(yellow(f"  {msg}"))
    pause()


def _rename_printer_flow() -> None:
    header("Rename printer")
    p = _choose_printer()
    if not p:
        return
    new_name = ask("New name", p.name)
    if not new_name or new_name == p.name:
        return
    rename_printer(p.id, new_name)
    print(green("  Renamed."))
    msg = restart_if_running()
    if msg:
        print(yellow(f"  {msg}"))
    pause()


# ---------------------------------------------------------------------------
# Service menu
# ---------------------------------------------------------------------------

def menu_service() -> None:
    while True:
        key = choose(
            "Bridge service",
            [
                ("1", f"{bold('Start')} daemon"),
                ("2", f"{bold('Stop')} daemon"),
                ("3", f"{bold('Restart')} daemon"),
                ("4", "Show service status"),
                ("5", "Show recent log lines"),
                ("6", "Follow log (Ctrl+C to stop)"),
            ],
        )
        if key == "b":
            return
        if key == "1":
            ok, msg = start_background()
            print(green(f"  {msg}") if ok else red(f"  {msg}"))
            pause()
        elif key == "2":
            ok, msg = stop_background()
            print(green(f"  {msg}") if ok else red(f"  {msg}"))
            pause()
        elif key == "3":
            ok, msg = restart_background()
            print(green(f"  {msg}") if ok else red(f"  {msg}"))
            pause()
        elif key == "4":
            from .config import config_path

            header("Service status")
            running = is_running()
            print(f"  Daemon:    {green('running (pid ' + str(read_pid()) + ')') if running else yellow('stopped')}")
            print(f"  Log file:  {log_path()}")
            print(f"  Config:    {config_path()}")
            print()
            pause()
        elif key == "5":
            header("Recent log")
            print(tail_log(80))
            pause()
        elif key == "6":
            _follow_log()


def _follow_log() -> None:
    header("Log (Ctrl+C to return)")
    path = log_path()
    if not path.exists():
        print(dim("  No log file yet."))
        pause()
        return
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-40:]
            sys.stdout.write("".join(lines))
            sys.stdout.flush()
            while True:
                line = f.readline()
                if line:
                    sys.stdout.write(line)
                    sys.stdout.flush()
                else:
                    time.sleep(0.3)
    except KeyboardInterrupt:
        return


# ---------------------------------------------------------------------------
# URLs / probe / systemd
# ---------------------------------------------------------------------------

def menu_urls() -> None:
    header("Moonraker / Mainsail / Fluidd URLs")
    cfg = load_config()
    if not cfg.printers:
        print(dim("  No printers configured. Add one first."))
        pause()
        return
    print(f"  Active UI: {bold(cfg.ui.capitalize())}")
    print()
    for p in cfg.printers:
        host = local_ip_for(p.ip)
        endpoints = ui_endpoints_for(p, cfg.ui)
        print(bold(f"  {p.name}  ({p.ip})"))
        for ep in endpoints:
            tag = f"  ({ep['title']})" if ep["primary"] else f"  ({ep['title']}, dedicated port {ep['port']})"
            print(f"    Web UI + Moonraker:  {cyan(str(ep['url']))}{tag}")
            print(f"    On this server:      {cyan(str(ep['local']))}")
        print(f"    OrcaSlicer:          connection type {bold('Moonraker')}, host {cyan(f'http://{host}:{p.port}')}")
        print()
    print(dim("  Each UI gets its own port with the full Moonraker API; set ports in the [UI] menu."))
    pause()


def menu_probe() -> None:
    header("Probe printer credentials")
    ip = ask("Printer IP address")
    if not ip:
        return
    try:
        c = fetch_printer_credentials(ip)
    except KobraCredentialError as e:
        print(red(f"\n  {e}"))
        pause()
        return
    print(green("\n  Credentials recovered successfully."))
    print(f"  model:     {c.model}")
    print(f"  modeId:    {c.mode_id}")
    print(f"  deviceId:  {c.device_id[:4]}…")
    print(f"  username:  {'set' if c.username else '(empty)'}")
    print(f"  password:  {'set (hidden)' if c.password else '(empty)'}")
    pause()


def menu_systemd() -> None:
    header("Install systemd user service")
    print("  Creates ~/.config/systemd/user/kobra-x-mainsail-and-fluidd.service and enables it.")
    print(dim("  Tip: `loginctl enable-linger $USER` keeps it running without an open login."))
    print()
    if not confirm("Install and start the systemd user service?", False):
        return
    ok, msg = install_systemd_user()
    print(green(f"\n  {msg}") if ok else red(f"\n  {msg}"))
    pause()


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def run_tui() -> int:
    while True:
        try:
            header("KIAUH-style installer & Moonraker bridge for Anycubic Kobra")
            status_block()
            print(f"  {cyan('1)')} {bold('[UI]')} Install / update Mainsail or Fluidd {dim('(original GitHub releases)')}")
            print(f"  {cyan('2)')} {bold('[Printers]')} Add / list / remove Anycubic Kobra printers")
            print(f"  {cyan('3)')} {bold('[Service]')} Start / stop / restart / logs")
            print(f"  {cyan('4)')} {bold('[URLs]')} Show Moonraker + Mainsail/Fluidd addresses")
            print(f"  {cyan('5)')} {bold('[Probe]')} Test LAN credential recovery for a printer IP")
            print(f"  {cyan('6)')} {bold('[Systemd]')} Install systemd --user service")
            print(f"  {cyan('7)')} {bold('[Help]')} About / protocol info")
            print(f"  {cyan('q)')} Quit")
            print()
            choice = input(f"{bold('kobra-x-mainsail-and-fluidd')} › ").strip().lower()
        except EOFError:
            print()
            return 0
        except KeyboardInterrupt:
            print()
            return 0

        if choice in ("q", "quit", "exit", "0"):
            return 0
        try:
            if choice == "1":
                menu_ui()
            elif choice == "2":
                menu_printers()
            elif choice == "3":
                menu_service()
            elif choice == "4":
                menu_urls()
            elif choice == "5":
                menu_probe()
            elif choice == "6":
                menu_systemd()
            elif choice == "7":
                header("About Kobra X Mainsail and Fluidd")
                print("  Emulates Moonraker (HTTP + WebSocket JSON-RPC) for Anycubic Kobra LAN printers.")
                print("  Protocol: /info + /ctrl credential recovery, MQTT/TLS on :9883, G-code upload on :18910.")
                print("  Serves Mainsail or Fluidd from their original GitHub releases on each printer's port.")
                print(f"  Version: {__version__}")
                print("  Protocol reference: https://github.com/nathacks/Kobralink")
                print()
                pause()
            else:
                print(red("  Invalid choice."))
                time.sleep(0.5)
        except (EOFError, KeyboardInterrupt):
            print()
            return 0


if __name__ == "__main__":
    raise SystemExit(run_tui())
