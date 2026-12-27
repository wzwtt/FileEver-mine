#!/bin/sh
set -eu
cd "$(dirname "$0")"
if [ -x .venv/bin/python ]; then
    exec .venv/bin/python FileEver.pyw
fi
exec python3 FileEver.pyw
