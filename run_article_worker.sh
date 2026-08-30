#!/usr/bin/env bash
set -euo pipefail
APP_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
cd "$APP_DIR"
exec /usr/bin/flock -E 75 -n state/worker.lock /usr/bin/python3 article_pipeline.py run-one
