#!/bin/bash
set -u
python="${HUB_CORE:-$HOME/hubcore}/.venv/bin/python"
[ -x "$python" ] || { echo "hub-meetings: $python is missing or not executable; the step did not run"; exit 1; }
if [ "$#" -eq 0 ]; then
    set -- --settings "$(cd "$(dirname "$0")/.." && pwd)/hub.toml"
fi
exec "$python" -m hubhost.meetings_job "$@"
