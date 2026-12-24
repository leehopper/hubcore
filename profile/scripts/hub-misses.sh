#!/bin/bash
# Cron entry: count what the hub's open list missed last week. Silent when healthy.
set -u
job="${HUB_CORE:-$HOME/hubcore}/.venv/bin/hub-job"
[ -x "$job" ] || { echo "hub-misses: $job is missing or not executable; the step did not run"; exit 1; }
exec "$job" misses --settings "$(cd "$(dirname "$0")/.." && pwd)/hub.toml"
