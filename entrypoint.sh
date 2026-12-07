#!/usr/bin/env bash
#
# Music-Video-Grabarr entrypoint.
#
# Usage:
#   docker run ... ghcr.io/<owner>/music-video-grabarr:latest vevo   [args...]
#   docker run ... ghcr.io/<owner>/music-video-grabarr:latest tours  [args...]
#   ... or a shell: docker run ... --entrypoint bash <image>
#
# Env:
#   PUID / PGID    -> forwarded to the scripts as VIDEO_UID / VIDEO_GID
#                     (defaults 99 / 100, the Unraid Plex convention)

set -euo pipefail

APP=/app

# Map docker-style PUID/PGID onto the scripts' chown targets when provided.
if [ -n "${PUID:-}" ] && [ -z "${VIDEO_UID:-}" ]; then
  export VIDEO_UID="$PUID"
fi
if [ -n "${PGID:-}" ] && [ -z "${VIDEO_GID:-}" ]; then
  export VIDEO_GID="$PGID"
fi

cmd="${1:-}"
case "$cmd" in
  vevo)
    shift
    exec python3 "$APP/fetch_vevo_videos.py" "$@"
    ;;
  tours)
    shift
    exec python3 "$APP/fetch_tour_concerts.py" "$@"
    ;;
  vevo.py|fetch_vevo_videos.py)
    shift
    exec python3 "$APP/fetch_vevo_videos.py" "$@"
    ;;
  tours.py|fetch_tour_concerts.py)
    shift
    exec python3 "$APP/fetch_tour_concerts.py" "$@"
    ;;
  bash|sh)
    exec "${cmd}" "${@:2}"
    ;;
  "")
    echo "Usage: docker run <image> {vevo|tours} [script args...]" >&2
    echo "       e.g. docker run <image> vevo --music-dir /music --output-dir /videos" >&2
    exit 2
    ;;
  *)
    echo "Unknown command: $cmd (expected 'vevo' or 'tours')" >&2
    exit 2
    ;;
esac
