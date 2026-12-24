#!/bin/bash
# Cron entry: the hub search index refresh, run by the core's hub-job. Silent when healthy.
set -u
job="${HUB_CORE:-$HOME/hubcore}/.venv/bin/hub-job"
[ -x "$job" ] || { echo "hub-index: $job is missing or not executable; the step did not run"; exit 1; }
exec "$job" index --settings "$(cd "$(dirname "$0")/.." && pwd)/hub.toml"
