#!/usr/bin/env bash
# Run as root on the server. An empty command shows status and never posts.
set -euo pipefail
umask 077
cd /opt/film_queue
if (( $# == 0 )); then set -- status; fi
exec runuser -u filmqueue -- env HOME=/opt/film_queue PYTHONDONTWRITEBYTECODE=1 \
    TMPDIR=/opt/film_queue/data .venv/bin/python -u queue_bot.py "$@"
