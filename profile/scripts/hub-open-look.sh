#!/bin/bash
# Cron entry: look for evidence that an open item finished. Silent when healthy.
set -u
job="${HUB_CORE:-$HOME/hubcore}/.venv/bin/hub-job"
[ -x "$job" ] || { echo "hub-open-look: $job is missing or not executable; the step did not run"; exit 1; }
exec "$job" open-look --settings "$(cd "$(dirname "$0")/.." && pwd)/hub.toml"
