#!/bin/bash
set -u
job="${HUB_CORE:-$HOME/hubcore}/.venv/bin/hub-notes"
[ -x "$job" ] || { echo "hub-notes: $job is missing or not executable; the step did not run"; exit 1; }
exec "$job" --settings "$(cd "$(dirname "$0")/.." && pwd)/hub.toml" "$@"
