#!/bin/bash
# Cron entry: collect and file texts. Silent when healthy.
set -u
job="${HUB_CORE:-$HOME/hubcore}/.venv/bin/hub-texts"
[ -x "$job" ] || { echo "hub-texts: $job is missing or not executable; the step did not run"; exit 1; }
settings="$(cd "$(dirname "$0")/.." && pwd)/hub.toml"
"$job" pull --settings "$settings" || exit 1
"$job" file --settings "$settings" || exit 1
