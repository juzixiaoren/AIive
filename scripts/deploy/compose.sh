#!/bin/sh
# Host only. systemd serializes concurrent cleanup requests from deploys and the timer.
set -eu
cleanup() {
    if [ -f /etc/systemd/system/aiive-image-cleanup.service ]; then
        systemctl --no-ask-password start aiive-image-cleanup.service ||
            echo "AIive cleanup skipped or failed. Check journalctl -u aiive-image-cleanup." >&2
    fi
}

cleanup
docker compose "$@"
cleanup
