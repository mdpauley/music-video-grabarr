# syntax=docker/dockerfile:1

# Music-Video-Grabarr: yt-dlp/ffmpeg-powered music video + concert fetcher.
# Runs as any UID/GID (pass --user or compose `user:`); the Python scripts read
# VIDEO_UID/VIDEO_GID env vars so chown targets can follow the container user.
FROM python:3.12-slim

ARG YT_DLP_VERSION=latest
ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    # Defaults matching the common Unraid/Plex 99:100 convention; override in compose.
    VIDEO_UID=99 \
    VIDEO_GID=100 \
    XDG_CACHE_HOME=/config/.cache

# ffmpeg/ffprobe for tagging/muxing, plus tini for correct signal handling as PID 1.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        tini \
    && rm -rf /var/lib/apt/lists/* \
    && if [ "${YT_DLP_VERSION}" = "latest" ]; then \
        pip install --no-cache-dir "yt-dlp[default]"; \
    else \
        pip install --no-cache-dir "yt-dlp[default]==${YT_DLP_VERSION}"; \
    fi

# App code
WORKDIR /app
COPY fetch_vevo_videos.py fetch_tour_concerts.py entrypoint.sh /app/
RUN chmod +x /app/entrypoint.sh /app/fetch_vevo_videos.py /app/fetch_tour_concerts.py \
    && ln -s /app/fetch_vevo_videos.py /usr/local/bin/fetch-vevo-videos \
    && ln -s /app/fetch_tour_concerts.py /usr/local/bin/fetch-tour-concerts

# yt-dlp writes temp fragments to TMPDIR during long downloads; keep it inside a
# mountable path so multi-GB concerts don't fill the container's writable layer.
ENV TMPDIR=/tmp

ENTRYPOINT ["/usr/bin/tini", "--", "/app/entrypoint.sh"]
