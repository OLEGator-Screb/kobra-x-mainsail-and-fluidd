"""Per-printer ``moonraker.conf`` reader for emulated components.

Klipper/Moonraker users expect component settings in ``moonraker.conf``.  We
support a small INI subset (same syntax as Klipper configs) for the components
that kobra-x-mainsail-and-fluidd emulates:

    [spoolman]
    server: http://127.0.0.1:7912
    sync_rate: 5

    [telegram]
    token: 123456789:AA...
    chat_id: 123456789
    proxy: http://127.0.0.1:1081   # optional HTTP proxy

The file lives next to ``printer.cfg`` at
``~/.config/kobra-x-mainsail-and-fluidd/printers/<printer-id>/moonraker.conf``.  It is read
when the bridge starts and reloaded (without restarting the bridge) when Mainsail/Fluidd
saves the file with "Save & Restart" (``server.restart``).
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

DEFAULT_MOONRAKER_CONF = """# Kobra X Mainsail and Fluidd moonraker.conf — emulated Moonraker components for this printer.
# Uncomment the sections you need and restart kobra-x-mainsail-and-fluidd.
# This file may contain secrets (Telegram token); keep it private (chmod 600).

[spoolman]
# Spoolman server URL (Spoolman itself runs separately, e.g. Docker on port 7912).
# The Spoolman panel appears in Mainsail/Fluidd once configured.
# server: http://127.0.0.1:7912
# sync_rate: 5

[telegram]
# Built-in Telegram bot (long polling, no extra dependencies).
# chat_id: one or more chat IDs separated by commas.
# token: 123456789:AAExampleTokenFromBotFather
# chat_id: 123456789
# proxy: http://127.0.0.1:1081   # optional HTTP proxy if Telegram is blocked directly
"""


def ensure_moonraker_conf(path: Path) -> bool:
    """Create the commented template if missing. Returns True when created."""
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".moonraker-conf-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(DEFAULT_MOONRAKER_CONF)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
    return True


def parse_moonraker_conf(text: str) -> dict[str, dict[str, str]]:
    """Parse ``moonraker.conf`` into ``{section: {key: value}}``."""
    sections: dict[str, dict[str, str]] = {}
    current: str | None = None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].split(";", 1)[0].strip()
        if not line:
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
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        sections[current][key.strip().lower()] = value
    return sections


def load_moonraker_conf(path: Path) -> dict[str, dict[str, str]]:
    try:
        return parse_moonraker_conf(path.read_text(encoding="utf-8"))
    except OSError:
        return {}
