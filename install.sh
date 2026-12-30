#!/usr/bin/env bash
# Kobra X Mainsail and Fluidd installer: creates a private venv and a launcher in ~/.local/bin.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP="kobra-x-mainsail-and-fluidd"
LEGACY="kobra-bridge"
DATA_BASE="${XDG_DATA_HOME:-$HOME/.local/share}"
CONFIG_BASE="${XDG_CONFIG_HOME:-$HOME/.config}"
DATA_DIR="$DATA_BASE/$APP"
CONFIG_DIR="$CONFIG_BASE/$APP"
OLD_DATA_DIR="$DATA_BASE/$LEGACY"
OLD_CONFIG_DIR="$CONFIG_BASE/$LEGACY"
VENV="$DATA_DIR/venv"
BIN_DIR="${XDG_BIN_HOME:-$HOME/.local/bin}"

echo "==> Installing Kobra X Mainsail and Fluidd"
echo "    source:  $HERE"
echo "    venv:    $VENV"
echo "    data:    $DATA_DIR"

if [ "$(id -u)" -eq 0 ]; then
    echo "    NOTE: running as root installs into $HOME and is meant for root-only servers."
    echo "          For a desktop user, run ./install.sh as your normal account (no sudo)."
fi

RESTART_AFTER=0

# Migrate an older "kobra-bridge" installation: move config and data (except the
# venv, whose shebangs point at the old path; a fresh venv is built below).
if [ -d "$OLD_DATA_DIR" ] && [ ! -e "$DATA_DIR" ]; then
    echo "==> Migrating data from $OLD_DATA_DIR"
    if [ -f "$OLD_DATA_DIR/bridge.pid" ]; then
        OLD_PID="$(cat "$OLD_DATA_DIR/bridge.pid" 2>/dev/null || true)"
        if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
            echo "    stopping old daemon (pid $OLD_PID)"
            kill -TERM "$OLD_PID" 2>/dev/null || true
            for _ in $(seq 1 100); do
                kill -0 "$OLD_PID" 2>/dev/null || break
                sleep 0.1
            done
            RESTART_AFTER=1
        fi
    fi
    mkdir -p "$DATA_DIR"
    for item in "$OLD_DATA_DIR"/* "$OLD_DATA_DIR"/.[!.]*; do
        [ -e "$item" ] || continue
        name="$(basename "$item")"
        [ "$name" = "venv" ] && continue
        mv "$item" "$DATA_DIR/$name"
    done
    rm -rf "$OLD_DATA_DIR"
fi
if [ -d "$OLD_CONFIG_DIR" ] && [ ! -e "$CONFIG_DIR" ]; then
    echo "==> Moving config from $OLD_CONFIG_DIR"
    mkdir -p "$(dirname "$CONFIG_DIR")"
    mv "$OLD_CONFIG_DIR" "$CONFIG_DIR"
fi

PYTHON="${PYTHON:-python3}"
if ! command -v "$PYTHON" >/dev/null 2>&1; then
    echo "python3 not found" >&2
    exit 1
fi
if ! "$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
    echo "Python 3.10+ is required (found $("$PYTHON" --version 2>&1))" >&2
    exit 1
fi
PY_VER="$("$PYTHON" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
echo "    python:  $("$PYTHON" --version 2>&1) ($PYTHON)"

mkdir -p "$DATA_DIR" "$BIN_DIR"
# A failed `venv`/ensurepip run can leave a half-created directory without
# pip, so require both python and pip before trusting an existing venv.
if [ ! -x "$VENV/bin/python" ] || [ ! -x "$VENV/bin/pip" ]; then
    rm -rf "$VENV"
    if ! "$PYTHON" -m venv "$VENV"; then
        rm -rf "$VENV"
        echo >&2
        echo "ERROR: could not create a Python virtualenv at $VENV." >&2
        echo "       The 'venv' module (ensurepip) is missing. Install the matching package:" >&2
        echo "         Debian/Ubuntu: sudo apt install python${PY_VER}-venv   (or python3-venv)" >&2
        echo "         Fedora:        sudo dnf install python${PY_VER}" >&2
        echo "         Arch:          sudo pacman -S python" >&2
        echo "       Then re-run ./install.sh." >&2
        exit 1
    fi
fi

# Build from a clean copy so the source tree is never modified (and does not
# need to be writable), avoiding stale/foreign-owner *.egg-info directories.
BUILD_DIR="$(mktemp -d "${TMPDIR:-/tmp}/$APP-build.XXXXXX")"
trap 'rm -rf "$BUILD_DIR"' EXIT
tar -C "$HERE" \
    --exclude='.git' --exclude='.venv' --exclude='venv' \
    --exclude='__pycache__' --exclude='*.egg-info' \
    --exclude='.pytest_cache' --exclude='build' --exclude='dist' \
    -cf - . | tar -C "$BUILD_DIR" -xf -

"$VENV/bin/pip" install --quiet --upgrade pip wheel
"$VENV/bin/pip" install --quiet "$BUILD_DIR"

cat > "$BIN_DIR/$APP" <<EOF
#!/usr/bin/env bash
exec "$VENV/bin/$APP" "\$@"
EOF
chmod +x "$BIN_DIR/$APP"
if [ -e "$BIN_DIR/$LEGACY" ]; then
    rm -f "$BIN_DIR/$LEGACY"
    echo "    removed old launcher: $BIN_DIR/$LEGACY"
fi

echo "==> Installed."
if FFMPEG="$(command -v ffmpeg 2>/dev/null)"; then
    echo "    ffmpeg:  $FFMPEG (webcam stream and snapshots enabled)"
else
    echo "    NOTE: ffmpeg not found — webcam stream and snapshots will be disabled."
    echo "          Debian/Ubuntu: sudo apt install ffmpeg"
    echo "          (the bridge works without it; install later and restart it to enable the camera)"
fi
if [ "$RESTART_AFTER" = "1" ]; then
    if "$BIN_DIR/$APP" start >/dev/null 2>&1; then
        echo "    restarted background service"
    else
        echo "    NOTE: could not restart the background service; run: $APP start"
    fi
fi
if case ":$PATH:" in *":$BIN_DIR:"*) true ;; *) false ;; esac; then
    echo "    Run: $APP"
else
    echo "    Run: $BIN_DIR/$APP   (add $BIN_DIR to PATH to type '$APP')"
fi
