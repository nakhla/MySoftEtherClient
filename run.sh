#!/bin/sh
set -eu
cd -- "$(dirname -- "$(readlink -f -- "$0")")"
if ! python3 -c 'import tkinter' 2>/dev/null; then
    printf '%s\n' 'Python Tk is missing. Ask your administrator to install python3-tk (Debian/Ubuntu) or python3-tkinter (Fedora).' >&2
    exit 1
fi
exec python3 app.py "$@"
