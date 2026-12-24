#!/bin/bash
# Cron entry: the hub health check, run by the core's hub-job. Silent when healthy.
set -u
job="${HUB_CORE:-$HOME/hubcore}/.venv/bin/hub-job"
[ -x "$job" ] || { echo "hub-health: $job is missing or not executable; the step did not run"; exit 1; }
exec "$job" health --settings "$(cd "$(dirname "$0")/.." && pwd)/hub.toml"
