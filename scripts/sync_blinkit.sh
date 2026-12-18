#!/usr/bin/env bash
set -e
DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )/.." && pwd )"
cd "$DIR"
PYTHONUNBUFFERED=1 PYTHONPATH=. .venv/bin/python scripts/scrape_and_sync_blinkit.py
