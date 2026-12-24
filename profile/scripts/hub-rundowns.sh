#!/bin/bash
set -u
job="${HUB_CORE:-$HOME/hubcore}/.venv/bin/hub-rundowns"
[ -x "$job" ] || { echo "hub-rundowns: $job is missing or not executable; the step did not run"; exit 1; }
exec "$job" file --settings "$(cd "$(dirname "$0")/.." && pwd)/hub.toml"
