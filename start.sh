#!/bin/sh
set -e
cd "$(dirname "$0")"

PYTHON=.venv/bin/python

if [ ! -x "$PYTHON" ]; then
    echo "creating .venv"
    python3 -m venv .venv
fi

exec "$PYTHON" gui/server.py "$@"