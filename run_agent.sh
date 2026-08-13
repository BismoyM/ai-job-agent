#!/bin/bash
# Job Agent runner — called by cron (09:00 and 19:00).
# The agent's own run-lock (runs table) prevents overlapping executions,
# so a slow run will not be double-started by the next cron tick.

cd /Users/bismoy.maharana/Documents/Personal/job_agent || exit 1

# Use the interpreter that actually has the dependencies installed.
# Prefer a project venv if present, else fall back to python3 on PATH.
if [ -x "./.venv/bin/python3" ]; then
  PYTHON="./.venv/bin/python3"
else
  PYTHON="$(command -v python3)"
fi

"$PYTHON" agent.py --headless >> logs/cron.log 2>&1
