#!/bin/bash
set -e

bash /Users/johncornelius/bin/routines-guard.sh || true

exec /Users/johncornelius/Projects/agent-core/sandbox/run-pilot.sh python /app/watcher.py "$@" 2>&1
