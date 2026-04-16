#!/bin/bash
set -e
cd ~/Projects/anthropic-update-watcher
bash /Users/johncornelius/bin/routines-guard.sh || true
exec .venv/bin/python watcher.py "$@" 2>&1
