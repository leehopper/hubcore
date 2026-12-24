#!/bin/bash
# Cron entry: capture Gmail, offer threads and bind attachments. Silent when healthy.
set -u
job="${HUB_CORE:-$HOME/hubcore}/.venv/bin/hub-mail"
[ -x "$job" ] || { echo "hub-mail: $job is missing or not executable; the step did not run"; exit 1; }
# Gmail's quota limits how many threads a run can read. Runs before 10 pm read yesterday and today; the last
# one rereads the week, which catches removed messages and mail missed during an outage.
[ "$(date +%H)" -ge 22 ] || set -- --since "$(date -v-1d +%F)"
exec "$job" --settings "$(cd "$(dirname "$0")/.." && pwd)/hub.toml" "$@"
