#!/bin/bash
# Cron entry: check a sample of the week's new records against their sources. Silent when healthy.
set -u
job="${HUB_CORE:-$HOME/hubcore}/.venv/bin/hub-job"
[ -x "$job" ] || { echo "hub-sample: $job is missing or not executable; the step did not run"; exit 1; }
exec "$job" sample --settings "$(cd "$(dirname "$0")/.." && pwd)/hub.toml"
