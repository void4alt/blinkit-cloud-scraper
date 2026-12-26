#!/usr/bin/env bash
set -euo pipefail
DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )/.." && pwd )"
cd "$DIR"
export ENV_FILE="${ENV_FILE:-.env.blinkit}"
export BLINKIT_FORCE_EC2_SYNC="${BLINKIT_FORCE_EC2_SYNC:-1}"
PYTHONUNBUFFERED=1 PYTHONPATH=. "$DIR/.venv/bin/python" scripts/scrape_and_sync_blinkit.py "$@"
