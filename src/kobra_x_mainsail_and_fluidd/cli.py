"""Command line interface for Kobra X Mainsail and Fluidd (TUI is the default when run without arguments)."""

from __future__ import annotations

import argparse
import sys
import time

from . import __version__
from .camera import ffmpeg_path
from .config import active_ui_dir, load_config, log_path, ui_dir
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
    serve_forever,
    start_background,
    stop_background,
    tail_log,
)
from .ui_install import (
    UI_SOURCES,
    UiInstallError,
    install_ui,
    installed_version,
    is_installed,
    remove_ui,
    switch_ui,
    ui_status,
)


def _print_status() -> None:
    from .config import config_path, data_dir

    cfg = load_config()
    running = is_running()
    print(f"Kobra X Mainsail and Fluidd {__version__}")
    print(f"  config:    {config_path()}")
    print(f"  data dir:  {data_dir()}")
    print(f"  daemon:    {'running (pid ' + str(read_pid()) + ')' if running else 'stopped'}")
    ffmpeg = ffmpeg_path()
    if ffmpeg:
        print(f"  camera:    ffmpeg found ({ffmpeg})")
    else:
        print("  camera:    ffmpeg not found — webcam disabled (e.g. `sudo apt install ffmpeg`)")
    print("  web UIs:")
    for item in ui_status():
        mark = "*" if item["active"] else " "
        inst = f"installed {item['version'] or 'unknown'}" if item["installed"] else "not installed"
        print(f"   {mark} {item['title']:<9} {inst}  ({ui_dir() / str(item['ui'])})")
    print("  printers:")
    if not cfg.printers:
        print("    (none — use `kobra-x-mainsail-and-fluidd add <IP>`)")
    else:
        for p in cfg.printers:
            summary = printer_live_summary(p.port) if running else "daemon stopped"
            host = local_ip_for(p.ip)
            print(
                f"    {p.id}: {p.name} @ {p.ip} (modeId {p.mode_id}) "
                f"→ http://{host}:{p.port}  [{summary}]"
            )
            if p.ui_ports:
                ports = ", ".join(
                    f"{ui}={port}" for ui, port in sorted(p.ui_ports.items())
                )
                print(f"      UI ports: {ports}")


def _cmd_list() -> int:
    cfg = load_config()
    if not cfg.printers:
        print("No printers configured.")
        return 0
    running = is_running()
    for p in cfg.printers:
        host = local_ip_for(p.ip)
        summary = printer_live_summary(p.port) if running else "daemon stopped"
        print(
            f"{p.id:<30} {p.name:<28} {p.ip:<15} port {p.port}  "
            f"http://{host}:{p.port}  [{summary}]"
        )
    return 0


def _cmd_add(args: argparse.Namespace) -> int:
    printer = add_printer_from_ip(
        args.ip,
        http_port=args.http_port,
        mqtt_port=args.mqtt_port,
        name=args.name,
        progress=lambda m: print(m),
        bridge_port=args.port,
    )
    host = local_ip_for(printer.ip)
    print(f"Added printer '{printer.name}' (id {printer.id})")
    print(f"  model:  {printer.model or 'Anycubic Kobra'} (modeId {printer.mode_id})")
    print(f"  bridge: http://{host}:{printer.port}  (Moonraker + web UI)")
    print(f"  files:  {ui_dir()}")
    msg = restart_if_running()
    if msg:
        print(msg)
    elif not is_running():
        ok, srv = start_background()
        print(f"Service: {srv}" if ok else f"Service failed to start: {srv}")
    return 0


def _cmd_probe(args: argparse.Namespace) -> int:
    c = fetch_printer_credentials(args.ip, port=args.http_port)
    print(f"Model:     {c.model}")
    print(f"modeId:    {c.mode_id}")
    print(f"deviceId:  {c.device_id[:4]}…{c.device_id[-4:] if len(c.device_id) > 8 else ''}")
    print(f"username:  {'set' if c.username else '(empty)'}")
    print(f"password:  {'set' if c.password else '(empty)'}")
    print("LAN mode credentials recovered successfully.")
    return 0


def _cmd_install_ui(args: argparse.Namespace) -> int:
    rel = install_ui(args.ui, version=args.version, progress=lambda m: print(m, flush=True))
    print(f"Active UI: {args.ui} ({rel.tag})")
    msg = restart_if_running()
    if msg:
        print(msg)
    print(f"Open http://<server-ip>:<printer-port>/ with the active UI.")
    return 0


def _cmd_ui(args: argparse.Namespace) -> int:
    if not args.name:
        for item in ui_status():
            mark = "*" if item["active"] else " "
            inst = f"installed {item['version'] or ''}".strip() if item["installed"] else "not installed"
            print(f" {mark} {item['ui']:<9} {inst}")
        return 0
    switch_ui(args.name)
    print(f"Active UI is now {UI_SOURCES[args.name]['title']}.")
    msg = restart_if_running()
    if msg:
        print(msg)
    return 0


def _cmd_port(args: argparse.Namespace) -> int:
    cfg = load_config()
    p = cfg.find_printer(args.key)
    if not p:
        raise OperationError(f"Printer '{args.key}' not found")
    if args.port is None:
        print(f"{p.name} (id {p.id}): bridge/UI port {p.port}")
        for ui, port in sorted((p.ui_ports or {}).items()):
            print(f"  {ui}: {port}")
        return 0
    ensure_not_printing()
    p = set_printer_port(args.key, args.port)
    print(f"Bridge/UI port for '{p.name}' set to {p.port}.")
    msg = restart_if_running()
    if msg:
        print(msg)
    return 0


def _parse_ui_port_arg(value: str) -> int | str | None:
    text = str(value).strip().lower()
    if text in ("", "off", "none", "clear"):
        return None
    try:
        return int(text)
    except ValueError:
        raise OperationError(f"Invalid port: {value!r}") from None


def _cmd_ui_port(args: argparse.Namespace) -> int:
    cfg = load_config()
    key = args.printer
    if key:
        p = cfg.find_printer(key)
        if not p:
            raise OperationError(f"Printer '{key}' not found")
    elif len(cfg.printers) == 1:
        p = cfg.printers[0]
    elif not cfg.printers:
        raise OperationError("No printers configured")
    else:
        raise OperationError("Multiple printers configured; pass --printer <id|name|ip>")
    ensure_not_printing()
    port = _parse_ui_port_arg(args.port)
    p = set_printer_ui_port(p.id, args.ui, port)
    title = UI_SOURCES[args.ui]["title"]
    if port is None:
        print(f"{title}: dedicated port cleared for '{p.name}'.")
    else:
        print(f"{title} for '{p.name}' will be served on port {port}.")
    msg = restart_if_running()
    if msg:
        print(msg)
    return 0


def _cmd_fake_printer(argv: list[str]) -> int:
    from .fake_printer import main as fake_main

    return fake_main(argv)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kobra-x-mainsail-and-fluidd",
        description="KIAUH-style TUI + Moonraker bridge for Anycubic Kobra printers (Mainsail/Fluidd).",
    )
    parser.add_argument("--version", action="version", version=f"kobra-x-mainsail-and-fluidd {__version__}")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("tui", help="Open the interactive TUI (default)")

    serve = sub.add_parser("serve", help="Run the bridge daemon in the foreground")
    serve.add_argument("--verbose", action="store_true")

    add = sub.add_parser("add", help="Add an Anycubic Kobra printer by IP (recovers LAN credentials)")
    add.add_argument("ip")
    add.add_argument("--name", default=None)
    add.add_argument("--http-port", type=int, default=18910, help="Printer HTTP port (default 18910)")
    add.add_argument("--mqtt-port", type=int, default=9883, help="Printer MQTT/TLS port (default 9883)")
    add.add_argument(
        "--port",
        type=int,
        default=None,
        help="Bridge Moonraker + web UI port (default: next free from 7125)",
    )

    sub.add_parser("list", help="List configured printers")

    port = sub.add_parser("port", help="Show or change a printer's bridge/web UI port")
    port.add_argument("key")
    port.add_argument("port", nargs="?", type=int)

    ui_port = sub.add_parser(
        "ui-port", help="Give Mainsail/Fluidd its own port (or pin it to the primary port)"
    )
    ui_port.add_argument("ui", choices=list(UI_SOURCES.keys()))
    ui_port.add_argument("port", help="TCP port, or 'off' to clear")
    ui_port.add_argument("--printer", default=None, help="Printer id/name/IP (default: the only printer)")

    remove = sub.add_parser("remove", help="Remove a printer (id, name or IP)")
    remove.add_argument("key")

    rename = sub.add_parser("rename", help="Rename a printer")
    rename.add_argument("key")
    rename.add_argument("new_name")

    probe = sub.add_parser("probe", help="Test /info + /ctrl credential recovery for a printer IP")
    probe.add_argument("ip")
    probe.add_argument("--http-port", type=int, default=18910)

    install = sub.add_parser("install-ui", help="Install/update Mainsail or Fluidd from original releases")
    install.add_argument("ui", choices=list(UI_SOURCES.keys()))
    install.add_argument("--version", default=None, help="Release tag (default: latest)")

    ui = sub.add_parser("ui", help="Show or switch the active web UI")
    ui.add_argument("name", nargs="?", choices=list(UI_SOURCES.keys()))

    rm_ui = sub.add_parser("remove-ui", help="Remove an installed web UI")
    rm_ui.add_argument("ui", choices=list(UI_SOURCES.keys()))

    sub.add_parser("start", help="Start the background service")
    sub.add_parser("stop", help="Stop the background service")
    sub.add_parser("restart", help="Restart the background service")
    sub.add_parser("status", help="Show bridge, UI and printer status")
    sub.add_parser("urls", help="Show Moonraker / web UI URLs")
    sub.add_parser("systemd-install", help="Install a systemd --user unit")

    logs = sub.add_parser("logs", help="Show the end of the daemon log")
    logs.add_argument("-n", "--lines", type=int, default=60)

    sub.add_parser("fake-printer", help="Run a fake Kobra printer on localhost (for testing)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0] == "fake-printer":
        return _cmd_fake_printer(args_list[1:])

    parser = build_parser()
    args = parser.parse_args(args_list)
    cmd = args.command or "tui"
    try:
        if cmd == "tui":
            from .tui import run_tui

            return run_tui()
        if cmd == "serve":
            return serve_forever(verbose=getattr(args, "verbose", False))
        if cmd == "list":
            return _cmd_list()
        if cmd == "port":
            return _cmd_port(args)
        if cmd == "ui-port":
            return _cmd_ui_port(args)
        if cmd == "add":
            return _cmd_add(args)
        if cmd == "remove":
            p = remove_printer_by_key(args.key)
            print(f"Removed printer '{p.name}' ({p.id})")
            msg = restart_if_running()
            if msg:
                print(msg)
            return 0
        if cmd == "rename":
            p = rename_printer(args.key, args.new_name)
            print(f"Renamed to '{p.name}'")
            msg = restart_if_running()
            if msg:
                print(msg)
            return 0
        if cmd == "probe":
            return _cmd_probe(args)
        if cmd == "install-ui":
            return _cmd_install_ui(args)
        if cmd == "ui":
            return _cmd_ui(args)
        if cmd == "remove-ui":
            remove_ui(args.ui)
            print(f"Removed {args.ui}.")
            msg = restart_if_running()
            if msg:
                print(msg)
            return 0
        if cmd == "start":
            ok, msg = start_background()
            print(msg)
            return 0 if ok else 1
        if cmd == "stop":
            ok, msg = stop_background()
            print(msg)
            return 0 if ok else 1
        if cmd == "restart":
            ok, msg = restart_background()
            print(msg)
            return 0 if ok else 1
        if cmd == "status":
            _print_status()
            return 0
        if cmd == "urls":
            cfg = load_config()
            if not cfg.printers:
                print("No printers configured.")
                return 0
            for p in cfg.printers:
                print(f"{p.name} (id {p.id})")
                endpoints = ui_endpoints_for(p, cfg.ui)
                primary = endpoints[0]
                print(f"  Moonraker/UI: {primary['url']}   ({primary['title']})")
                print(f"  Local:        {primary['local']}")
                for ep in endpoints[1:]:
                    print(f"  {str(ep['title']):<12}  {ep['url']}   (dedicated port {ep['port']})")
                    print(f"  Local:        {ep['local']}")
            return 0
        if cmd == "systemd-install":
            ok, msg = install_systemd_user()
            print(msg)
            return 0 if ok else 1
        if cmd == "logs":
            print(tail_log(args.lines))
            return 0
        parser.print_help()
        return 0
    except (OperationError, KobraCredentialError, UiInstallError, RuntimeError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
