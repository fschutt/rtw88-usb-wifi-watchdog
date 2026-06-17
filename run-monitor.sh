#!/usr/bin/env bash
# Convenience launcher: run the monitor as your user (observe only, no recovery).
# Logs to ./logs. Ctrl-C to stop. To also auto-recover, run the systemd service
# (see README.md) or: sudo ./netwatch.py monitor --recover
cd "$(dirname "$0")"
exec python3 ./netwatch.py monitor --interval 20 "$@"
