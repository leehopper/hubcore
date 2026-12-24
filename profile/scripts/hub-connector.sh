#!/bin/bash
set -u
python="${HUB_CORE:-$HOME/hubcore}/.venv/bin/python"
[ -x "$python" ] || { echo "hub-connector: $python is missing or not executable" >&2; exit 1; }
export HUB_SETTINGS="${HUB_SETTINGS:-$(cd "$(dirname "$0")/.." && pwd)/hub.toml}"
exec "$python" -m hubhost.connector "$@"
