# Kobra X Mainsail and Fluidd

<p align="center">
  <a href="https://sqroot.tech/projects/kobra-x-mainsail-and-fluidd/">
    <img src="https://img.shields.io/badge/Website-Kobra%20X%20Mainsail%20%26%20Fluidd-4f8cff?style=for-the-badge&logo=googlechrome&logoColor=white" alt="Kobra X Mainsail and Fluidd website">
  </a>
  <a href="https://github.com/OLEGator-Screb/kobra-x-mainsail-and-fluidd/releases">
    <img src="https://img.shields.io/badge/Releases-Source%20archive-2ea44f?style=for-the-badge&logo=github&logoColor=white" alt="Kobra X Mainsail and Fluidd releases">
  </a>
</p>

- Website: [sqroot.tech/projects/kobra-x-mainsail-and-fluidd](https://sqroot.tech/projects/kobra-x-mainsail-and-fluidd/) ([English](https://sqroot.tech/projects/kobra-x-mainsail-and-fluidd/en/)) — [latest release and source download](https://sqroot.tech/projects/kobra-x-mainsail-and-fluidd/#release)

**A KIAUH-style TUI + Moonraker emulator for Anycubic Kobra printers.**
Installs the **real Mainsail or Fluidd** from their official GitHub releases onto a home
server (Linux / mini-PC / Raspberry Pi) and lets you control Anycubic Kobra printers (Kobra X,
Kobra 4, etc.) from those web UIs, OrcaSlicer and any Moonraker client — with no Klipper, no
reflashing and no Raspberry Pi inside the printer.

Protocol reference: [NatHacks/Kobralink](https://github.com/nathacks/Kobralink).

## Screenshots

Mainsail (official release) with a live Anycubic Kobra X connected through the bridge: print
state, temperatures, webcam, console and the printer's own files in the `printer/` folder.

![Mainsail dashboard with webcam](docs/screenshots/mainsail-dashboard.png)

![Mainsail G-code files and the printer folder](docs/screenshots/mainsail-files.png)

Fluidd works the same way — both UIs are installed from their official releases and can run
at the same time on different ports.

## Features

- **KIAUH-style TUI**: install/update Mainsail and Fluidd, add printers by IP, manage the
  service, view logs, install a systemd unit. Works over SSH in any terminal.
- **Mainsail/Fluidd from their official repositories**:
  - Mainsail — `https://github.com/mainsail-crew/mainsail/releases` (`mainsail.zip`)
  - Fluidd — `https://github.com/fluidd-core/fluidd/releases` (`fluidd.zip`)
  Downloads the latest release (or a specific version), validates the ZIP and unpacks it to
  `~/.local/share/kobra-x-mainsail-and-fluidd/ui/<ui>`.
- **Printer auto-detection by IP**: queries `/info` → `/ctrl` and decrypts the AES-128-CBC
  MQTT credentials (just enable LAN mode on the printer).
- **Moonraker emulation** per printer (HTTP + WebSocket JSON-RPC, ports `7125`, `7126`, …):
  - temperatures, target temperatures, fan, speed, position, layers, progress;
  - pause / resume / cancel, print start, G-code upload, file library with metadata and
    thumbnails extracted from G-code;
  - print history, Mainsail/Fluidd settings database (`server.database.*`), job queue;
  - `configfile` with `PAUSE`, `RESUME`, `CANCEL_PRINT` macros;
  - ACE/toolhead slots exposed as an `mmu` object (visible in Mainsail/Fluidd);
  - printer camera light as `output_pin kobra_light` — Mainsail (*Miscellaneous*) and Fluidd
    (*Fans and outputs*) show a **Kobra Light** switch that sends
    `SET_PIN PIN=kobra_light VALUE=0|1`;
  - webcam: printer RTSP/FLV → MJPEG (`/camera/stream`, `/camera/snapshot`) via `ffmpeg`
    (FFmpeg 4–9 supported, including `-vsync` which was removed in FFmpeg 9);
  - G-code scripts sent by Mainsail/Fluidd: `M104/M109/M140/M190`, `M106/M107`, `M220`,
    `SET_HEATER_TEMPERATURE`, `SET_FAN_SPEED`, `G28`, `G90/G91`, `G0/G1`, `M84` and more;
  - **limits in `printer.cfg`**: every printer has a Klipper-like
    `~/.config/kobra-x-mainsail-and-fluidd/printers/<id>/printer.cfg` with bed size
    (`[stepper_x|y|z] position_min/position_max`), maximum temperatures (`[extruder] max_temp`,
    `[heater_bed] max_temp`) and `[printer]` parameters (`max_velocity/max_accel` for
    `configfile`). The bridge rejects out-of-range moves and overheating (for example
    `G1 X700` or `M140 S700`), and file changes are picked up without a restart;
  - **Moonraker component emulation** (`moonraker.conf` next to `printer.cfg`):
    - **Spoolman**: `[spoolman] server: http://127.0.0.1:7912` — the bridge exposes
      `server.spoolman.*` (`status`, `spool_id`/`post_spool_id`, `proxy`), sends
      `notify_spoolman_status_changed` / `notify_active_spool_set` and deducts filament usage
      (`supplies_usage`) from the selected spool. The Spoolman panel appears in
      Mainsail/Fluidd; the Spoolman server itself runs separately (Docker/systemd);
    - **Telegram bot**: `[telegram] token: ...`, `chat_id: ...`, optional `proxy: ...` — a
      built-in long-polling bot on `aiohttp` (no extra dependencies): notifications on print
      start, pause, finish, cancel, error and connection loss; commands `/status`, `/pause`,
      `/resume`, `/cancel` (with confirmation), `/photo` (camera snapshot), `/help`. Set
      `proxy` to an HTTP proxy URL (or `KOBRA_TELEGRAM_PROXY` in the environment) if
      `api.telegram.org` is blocked on the server.
      Upstream [`nlef/moonraker-telegram-bot`](https://github.com/nlef/moonraker-telegram-bot)
      also works against the emulated Moonraker API (WebSocket JSON-RPC accepts text and
      binary frames, and the announcements feed endpoint is emulated). Run it as a separate
      service (Docker or systemd); disable `[telegram]` in `moonraker.conf` so only one bot
      polls the Telegram token.

    Both `printer.cfg` and `moonraker.conf` are listed in the Mainsail/Fluidd **Config Files**
    editor. Saving `moonraker.conf` and choosing **Save & Restart** reloads the emulated
    Moonraker components (Spoolman/Telegram) without restarting the printer bridge. For the
    upstream `moonraker-telegram-bot`, place its `telegram.conf` next to `printer.cfg` (or
    symlink it there); it appears in the same **Config Files** editor and is saved with mode
    `0600`. Restart the bot after editing so it reloads the file.
- **One interface for all printers**: each printer gets its own port; the active UI (Mainsail
  or Fluidd) is served on the same port, so the web UI and the Moonraker API share one origin
  without CORS or a proxy.
- **OrcaSlicer**: connection type Moonraker, host `http://<server-ip>:<printer-port>`.
- **Fake printer** for hardware-free testing: `kobra-x-mainsail-and-fluidd fake-printer`.

Verified in headless Chromium: official Mainsail v2.20.0 and Fluidd v1.39.0 builds load, show
live print state, files with metadata/thumbnails, history, macros and temperatures, and accept
file uploads.

## Installation

Requirements: Linux, Python 3.10+ with the `venv` module (on Debian/Ubuntu it comes in a
separate package `python3.X-venv`, e.g. `sudo apt install python3.13-venv`), `ffmpeg`
(optional, for the camera: `sudo apt install ffmpeg`), access to GitHub (to download
Mainsail/Fluidd). The printer and the server must be on the same LAN. If something is
missing, `install.sh` and `kobra-x-mainsail-and-fluidd status` tell you which package to
install; without `ffmpeg` the bridge still works, but the webcam (`/camera/*`) is disabled.

```bash
git clone https://github.com/OLEGator-Screb/kobra-x-mainsail-and-fluidd.git
cd kobra-x-mainsail-and-fluidd
./install.sh
```

The script creates a venv in `~/.local/share/kobra-x-mainsail-and-fluidd/venv`, installs the
package and places the `kobra-x-mainsail-and-fluidd` executable in `~/.local/bin` (add
`~/.local/bin` to `PATH` if needed).

When upgrading from the old `kobra-bridge` name, the script moves config and data from
`~/.config/kobra-bridge` and `~/.local/share/kobra-bridge` (printers, `printer.cfg`,
`moonraker.conf`, UI, G-code, history, database) into the new directories, rebuilds the venv
and removes the old launcher.

Start the TUI:

```bash
kobra-x-mainsail-and-fluidd
```

You can also run it without installing:

```bash
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/kobra-x-mainsail-and-fluidd
```

## Quick start (TUI)

1. On the printer: **Settings → LAN mode → Enable**.
2. `kobra-x-mainsail-and-fluidd` → **1) [UI]** → install Mainsail or Fluidd (both can be
   installed; the active one is switched there too, and each UI can get its own port for
   simultaneous use — **Set a dedicated port for Mainsail / Fluidd**).
3. **2) [Printers] → Add printer** → enter the printer IP. The TUI recovers credentials
   automatically; the bridge/web UI port can be entered manually or left blank to pick the
   first free one (`7125`, `7126`, …). Change it later via **Change bridge / web UI port**.
4. The service starts automatically. Open `http://<server-ip>:<printer-port>/` — this is
   Mainsail/Fluidd **and** the Moonraker API.
5. OrcaSlicer: physical printer → **Moonraker** → host `http://<server-ip>:<printer-port>`.

## CLI

```
kobra-x-mainsail-and-fluidd                          # TUI (default)
kobra-x-mainsail-and-fluidd install-ui mainsail      # install/update Mainsail (or fluidd)
kobra-x-mainsail-and-fluidd install-ui fluidd --version v1.39.0
kobra-x-mainsail-and-fluidd ui mainsail|fluidd       # switch the active UI
kobra-x-mainsail-and-fluidd ui                       # list installed UIs
kobra-x-mainsail-and-fluidd ui-port fluidd 7126      # dedicated port for Fluidd (Mainsail stays on 7125)
kobra-x-mainsail-and-fluidd ui-port mainsail 7125    # pin Mainsail to the primary port
kobra-x-mainsail-and-fluidd ui-port fluidd off       # clear the dedicated port
kobra-x-mainsail-and-fluidd port <id|name|ip> [port] # show/change the main Moonraker+UI port
kobra-x-mainsail-and-fluidd probe 192.168.1.50       # test /info + /ctrl (nothing saved)
kobra-x-mainsail-and-fluidd add 192.168.1.50 [--name "Kobra X"] [--http-port 18910] [--mqtt-port 9883] [--port 7125]
kobra-x-mainsail-and-fluidd list                     # printers + live status
kobra-x-mainsail-and-fluidd remove <id|name|ip>
kobra-x-mainsail-and-fluidd rename <id|name|ip> "New name"
kobra-x-mainsail-and-fluidd start|stop|restart|status
kobra-x-mainsail-and-fluidd logs -n 100
kobra-x-mainsail-and-fluidd urls                     # Moonraker/UI and OrcaSlicer addresses
kobra-x-mainsail-and-fluidd systemd-install          # systemd --user unit
kobra-x-mainsail-and-fluidd serve [--verbose]        # foreground daemon
kobra-x-mainsail-and-fluidd fake-printer             # test printer on 127.0.0.1:18910/9883
```

## Files and ports

| What | Where |
|---|---|
| Config (`0600`, stores MQTT passwords) | `~/.config/kobra-x-mainsail-and-fluidd/config.json` |
| Printer limits (`printer.cfg`, editable by hand) | `~/.config/kobra-x-mainsail-and-fluidd/printers/<printer-id>/printer.cfg` |
| Moonraker components: Spoolman, Telegram (`moonraker.conf`) | `~/.config/kobra-x-mainsail-and-fluidd/printers/<printer-id>/moonraker.conf` |
| Data | `~/.local/share/kobra-x-mainsail-and-fluidd/` |
| Installed UIs | `~/.local/share/kobra-x-mainsail-and-fluidd/ui/{mainsail,fluidd}` |
| G-code library | `~/.local/share/kobra-x-mainsail-and-fluidd/gcodes/` |
| Print history | `~/.local/share/kobra-x-mainsail-and-fluidd/jobs-<printer-id>.json` |
| Moonraker database (UI settings) | `~/.local/share/kobra-x-mainsail-and-fluidd/db-<printer-id>.json` |
| Daemon log | `~/.local/share/kobra-x-mainsail-and-fluidd/bridge.log` |
| PID | `~/.local/share/kobra-x-mainsail-and-fluidd/bridge.pid` |
| Moonraker/UI ports | per printer (`7125`, `7126`, … by default), changeable via `port`/`ui-port` or the TUI |

Two UIs at once: by default the printer's port serves the active Mainsail/Fluidd
(`ui mainsail|fluidd`). Setting `ui-port` for the second UI (e.g. `fluidd` → `7126`) serves it
on its own port together with the full Moonraker API; a port equal to the printer's primary
port pins that UI to the primary port instead. Busy ports (including another printer's) are
rejected, and changing ports restarts the bridge — the command refuses to do that while a
print is running.

Paths can be overridden with `KOBRA_CONFIG`, `KOBRA_DATA_DIR`, `KOBRA_CERTS_DIR`. Each printer
listens on `0.0.0.0:<port>`. **Moonraker ports have no authentication** (just like a regular
Moonraker on a trusted LAN). Do not expose them to the internet without an authenticating
reverse proxy.

## Systemd

```bash
kobra-x-mainsail-and-fluidd systemd-install
# or create ~/.config/systemd/user/kobra-x-mainsail-and-fluidd.service manually
loginctl enable-linger $USER   # keep the service running without an open session
```

The TUI can also display and follow the service log.

## Testing without a printer

```bash
kobra-x-mainsail-and-fluidd fake-printer --printing        # already "printing" (progress, layers, ACE)
# in another terminal:
kobra-x-mainsail-and-fluidd add 127.0.0.1 --name "Fake Kobra"
kobra-x-mainsail-and-fluidd install-ui mainsail
kobra-x-mainsail-and-fluidd status
```

The fake printer implements HTTP `/info`, `/ctrl`, `/gcode_upload` and MQTT/TLS on port 9883
with the same client certificate. It is also used by the automated tests:

```bash
pip install -e '.[dev]'
pytest -q
```

## Architecture

```
Mainsail/Fluidd (official releases) ──HTTP/WS──► MoonrakerServer (:7125, :7126, …)
                                                          │
                                                   PrinterBridge (asyncio)
                                                          │ MQTT/TLS :9883 + HTTP :18910
                                                          ▼
                                                Anycubic Kobra X / Kobra 4 / …
```

- `credentials.py` — `/info` + `/ctrl`, signature, AES-128-CBC.
- `kobra_client.py` — MQTT/TLS client (paho-mqtt), request/response by `msgid`, G-code upload.
- `printer.py` — printer state, polling, AMS, G-code commands, Klipper/Moonraker objects.
- `moonraker.py` — Moonraker HTTP/WebSocket API, UI static files, database, history, camera routes.
- `ui_install.py` — download and install Mainsail/Fluidd from their official releases.
- `service.py` — daemon, PID/background mode, systemd.
- `tui.py` / `cli.py` — KIAUH-style TUI and CLI.
- `fake_printer.py` — printer emulator for tests.

## Limitations and notes

- Kobra X and Kobra 4 are officially tested; other models (Kobra 3/3 V2/3 Max/S1/S1 Max) use
  the same protocol but have not been tested on real hardware.
- There are no API keys or authentication on Moonraker ports (Mainsail does not support API
  keys; for Fluidd/Orca on a LAN this is usually acceptable).
- No Klipper firmware/flashing, slicing or AI defect detection — this is a control bridge.
- Basic G-code is supported (heating, fan, speed, homing, relative moves). Arbitrary Klipper
  macros are not executed. Manual moves and heating are limited by the printer's `printer.cfg`
  (see above); the print G-code itself is sent to the printer in full and is checked only by
  the stock firmware.
- **Restart and power buttons:** `RESTART` / `FIRMWARE_RESTART` (Mainsail top menu, Fluidd,
  Telegram bot) run an emulated Klipper restart cycle — `notify_klippy_disconnected` then
  `notify_klippy_ready`, `printer.cfg` limits reload and state refresh — without interrupting
  the printer. **Host Reboot / Shutdown** run `systemctl reboot` / `poweroff` (or
  `shutdown -r/-h now`) on the host running the bridge, so they need permission to power off
  that machine. `machine.services.restart` maps `klipper` to the emulated restart and
  `moonraker` to reloading `moonraker.conf` components.
- Arbitrary Python Moonraker/Klipper components cannot be loaded (this is not real Moonraker);
  the required APIs are emulated: built-in components, `spoolman`, the built-in Telegram bot,
  and the upstream `moonraker-telegram-bot` API surface. Other third-party services are not
  tested separately.
- The camera requires `ffmpeg` and an `rtspUrl` stream from the printer; without a stream the
  endpoints return 503. On Kobra X the firmware controls the light as on/off only (brightness
  is always 100%), so the UI shows a switch instead of a slider.
- The camera URL is built from the browser request's `Host` so that the stream is same-origin
  with the UI (Mainsail loads MJPEG via `fetch`); behind a reverse proxy `X-Forwarded-Proto`
  is taken into account.
- G-code files with subdirectories are supported in the library, but the filename sent to the
  printer is best kept flat (no `/`).

## License

- This project is licensed under **GPL-3.0** (see `LICENSE`).
- `certs/anycubic_slicer.*` is third-party Anycubic material included for interoperability
  (valid until 2123). See `THIRD_PARTY_NOTICES.md`.
- Mainsail and Fluidd are not part of this repository: they are downloaded from their own
  official releases during installation and keep their own licenses.
