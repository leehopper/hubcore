#!/bin/bash
set -u
profile="$(cd "$(dirname "$0")/.." && pwd)"
export HUB_CORE="${HUB_CORE:-$HOME/hubcore}"
hermes_args=(hub-slack --settings "$profile/hub.toml" -- "$@")
if [[ "$(basename "$(dirname "$profile")")" == profiles ]]; then
  hermes_args=(-p "$(basename "$profile")" "${hermes_args[@]}")
fi
exec "${HERMES_BIN:-hermes}" "${hermes_args[@]}"
