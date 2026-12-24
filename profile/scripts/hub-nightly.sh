#!/bin/bash
# Cron entry: the hub librarian's nightly pass, run by the core's hub-job. Silent when healthy.
set -u
job="${HUB_CORE:-$HOME/hubcore}/.venv/bin/hub-job"
[ -x "$job" ] || { echo "hub-nightly: $job is missing or not executable; the step did not run"; exit 1; }
exec "$job" nightly --settings "$(cd "$(dirname "$0")/.." && pwd)/hub.toml"
