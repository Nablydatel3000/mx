#!/bin/bash
# Persist operator intent even if the worker has already crashed or is hung.
set -euo pipefail
if [ "$(id -u)" -ne 0 ]; then echo 'Use sudo for the local service stop.'; exit 78; fi
cd /opt/gldrubf-live/mx
runuser -u gldrubf-live -- /usr/bin/env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m src.gldrubf_bot.live_process_control operator-stop
exec /usr/bin/systemctl stop gldrubf-live.service
