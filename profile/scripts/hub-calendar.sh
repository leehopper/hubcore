#!/bin/bash
set -u
job="${HUB_CORE:-$HOME/hubcore}/.venv/bin/hub-calendar"
[ -x "$job" ] || { echo "hub-calendar: $job is missing or not executable; the step did not run"; exit 1; }
exec "$job" --settings "$(cd "$(dirname "$0")/.." && pwd)/hub.toml" "$@"
