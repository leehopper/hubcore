#!/bin/bash
# Cron entry: refresh the hub's open list. Silent when healthy.
set -u
job="${HUB_CORE:-$HOME/hubcore}/.venv/bin/hub-job"
[ -x "$job" ] || { echo "hub-open: $job is missing or not executable; the step did not run"; exit 1; }
exec "$job" open --settings "$(cd "$(dirname "$0")/.." && pwd)/hub.toml"
