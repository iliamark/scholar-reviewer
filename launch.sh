#!/bin/sh
# Start the Scholar reviewer (used by the app-menu entry and the login autostart).
#   launch.sh              start if needed and open the page in the browser
#   launch.sh --no-browser start in the background only (login autostart)
cd "$(dirname "$0")" || exit 1
PY=./.venv/bin/python; [ -x "$PY" ] || PY=python3   # standard library only: any Python 3.9+ works
exec "$PY" scholar.py review "$@" >> server.log 2>&1
