#!/usr/bin/env bash
# GRAVES Satellite Echo Identifier — Linux/macOS launcher.
# On first run it creates a virtual environment in ./.venv and installs the dependencies.
set -e
cd "$(dirname "$0")"

PY="${PYTHON:-python3}"
if ! "$PY" -c "import tkinter" 2>/dev/null; then
    echo "ERROR: Python tkinter is not available."
    echo "  Debian/Ubuntu: sudo apt install python3-tk python3-venv libportaudio2"
    echo "  Fedora:        sudo dnf install python3-tkinter portaudio"
    echo "  Arch:          sudo pacman -S tk portaudio"
    exit 1
fi
if [ ! -d .venv ]; then
    echo "Creating virtual environment (.venv)..."
    "$PY" -m venv .venv
fi
# shellcheck disable=SC1091
. .venv/bin/activate
echo "Checking dependencies..."
python -m pip install --quiet --upgrade --disable-pip-version-check pip
python -m pip install --quiet --upgrade --disable-pip-version-check --no-warn-script-location -r requirements.txt
if ! python -c "import sounddevice" 2>/dev/null; then
    echo "WARNING: sounddevice could not be loaded. PortAudio may be missing (sudo apt install libportaudio2)."
fi
exec python graves_sat_id.py "$@"
