# Docker on Unraid + ghcr.io — step-by-step guide

This repo ships as a small Docker image (Python 3.12 + ffmpeg + yt-dlp) containing
both tools:

| Command inside the container | Script |
|---|---|
| `vevo`  | `fetch_vevo_videos.py` (music videos per track) |
| `tours` | `fetch_tour_concerts.py` (full concerts per tour) |

The image is **published automatically to ghcr.io by GitHub Actions** on every push
to `main`. You never run `docker build` locally unless you want to.

---

## 1. One-time GitHub setup (publish to ghcr.io)

1. **Push this repo to GitHub** (you already did: `git push -u origin main`).
2. The workflow at `.github/workflows/docker-publish.yml` runs on the push and
   creates a **private** package named after the repo:
   `ghcr.io/<your-github-username>/music-video-grabarr`.
3. Check it succeeded: on the GitHub repo page → **Actions** tab → the
   "Build and publish Docker image" run should be green.
4. **(First run only) make the package public** (optional, simpler for Unraid):
   - GitHub → your profile → **Packages** → `music-video-grabarr` →
     **Package settings** → **Danger Zone** → *Change visibility* → **Public**.
   - If you leave it private, Unraid needs a pull secret (see §4.1).

> The `GITHUB_TOKEN` used by Actions needs no manual secret setup — the workflow
> declares `packages: write`.

---

## 2. One-time Unraid setup

In the Unraid web UI (**Terminal** icon, top-right):

```sh
# 2a. Log in to ghcr.io (only needed while the package is private;
#     use a GitHub Personal Access Token with read:packages as the password)
docker login ghcr.io

# 2b. Persistent appdata for caches/cookies/archive
mkdir -p /mnt/user/appdata/music-video-grabarr

# 2c. Pull the image (replace <owner> with your GitHub username)
docker pull ghcr.io/<owner>/music-video-grabarr:latest
```

---

## 3. Run each fetcher

### Music videos (global folder mode)

```sh
docker run --rm \
  -e PUID=99 -e PGID=100 \
  -v /mnt/user/music:/music \
  -v "/mnt/user/Plex/Music Videos:/videos" \
  -v /mnt/user/appdata/music-video-grabarr:/config \
  ghcr.io/<owner>/music-video-grabarr:latest \
  vevo --music-dir /music --output-dir /videos \
       --cookies-file /config/cookies.txt --min-sleep 4 --max-sleep 9
```

### Concerts

```sh
docker run --rm \
  -e PUID=99 -e PGID=100 \
  -v /mnt/user/music:/music \
  -v "/mnt/user/Plex/Music Videos:/videos" \
  -v /mnt/user/appdata/music-video-grabarr:/config \
  ghcr.io/<owner>/music-video-grabarr:latest \
  tours --music-dir /music --output-dir /videos \
        --cookies-file /config/cookies.txt --min-sleep 4 --max-sleep 9
```

### Inline-in-album mode (`--inline`)

Same, but add `--inline` to the args; the music share must then be mounted
read-write:

```sh
docker run --rm \
  -e PUID=99 -e PGID=100 \
  -v /mnt/user/music:/music \
  -v /mnt/user/appdata/music-video-grabarr:/config \
  ghcr.io/<owner>/music-video-grabarr:latest \
  vevo --music-dir /music --inline --cookies-file /config/cookies.txt
```

### Dry run first (recommended!)

Append `--dry-run` to any command; nothing is downloaded or deleted.

---

## 4. Or use docker compose

A ready `docker-compose.yml` is included. On Unraid:

```sh
cd /mnt/user/appdata/music-video-grabarr     # or wherever you keep compose files
# edit GHCR_OWNER + share paths inside docker-compose.yml first, then:
docker compose -f /path/to/docker-compose.yml run --rm vevo \
  --music-dir /music --output-dir /videos
docker compose -f /path/to/docker-compose.yml run --rm tours \
  --music-dir /music --output-dir /videos
```

(`run --rm` executes the `command:` already baked into the compose file; extra
args after the service name are appended to it.)

### 4.1 If the ghcr package is private

Create a GitHub **Personal Access Token (classic)** with `read:packages`, then on
Unraid run `docker login ghcr.io` once with that token. Docker stores the
credential in `/root/.docker/config.json`, which all later `docker pull` /
`docker run` calls use automatically.

---

## 5. Schedule weekly runs (User Scripts plugin)

Install the **User Scripts** plugin on Unraid, add a script named
`music-video-grabarr`, set the schedule (e.g. *Cron: `0 4 * * 6`* — Sat 04:00), with
content like:

```sh
#!/bin/bash
IMG=ghcr.io/<owner>/music-video-grabarr:latest
CFG=/mnt/user/appdata/music-video-grabarr

docker pull "$IMG"

docker run --rm -e PUID=99 -e PGID=100 \
  -v /mnt/user/music:/music \
  -v "/mnt/user/Plex/Music Videos:/videos" \
  -v "$CFG:/config" \
  "$IMG" vevo --music-dir /music --output-dir /videos \
              --cookies-file /config/cookies.txt --min-sleep 4 --max-sleep 9

sleep 60

docker run --rm -e PUID=99 -e PGID=100 \
  -v /mnt/user/music:/music \
  -v "/mnt/user/Plex/Music Videos:/videos" \
  -v "$CFG:/config" \
  "$IMG" tours --music-dir /music --output-dir /videos \
               --cookies-file /config/cookies.txt --min-sleep 4 --max-sleep 9
```

Logs: User Scripts → *Run Script* / *View Log*, or `docker logs <container>`.

---

## 6. YouTube cookies in Docker

There is **no browser inside the container**, so the scripts get a new
`--cookies-file` flag (Netscape `cookies.txt` format). Export cookies on your Mac
with any of:

- the **Get cookies.txt LOCALLY** Chrome extension, or
- `yt-dlp --cookies-from-browser safari --cookies /path/cookies.txt -x --skip-download "https://www.youtube.com/"` (one-time export trick), or
- Firefox's *cookies.txt* add-on.

Then copy to your appdata share:

```sh
cp cookies.txt /mnt/user/appdata/music-video-grabarr/cookies.txt
```

The scripts also still support the old flags (`--cookies chrome|safari|...`) when
run directly on a machine with a browser — in Docker, use `--cookies-file`.

> Without cookies some videos fail with "Sign in to confirm you're not a bot".
> That is expected on datacenter/home-server IPs.

---

## 7. Permissions (PUID/PGID, 99:100)

- The container accepts `PUID`/`PGID` env vars (Unraid convention). The entrypoint
  maps them onto the scripts' `VIDEO_UID`/`VIDEO_GID`, so every downloaded file is
  `chown 99:100` + `chmod 644` — exactly like running natively.
- Before downloading, both scripts **verify the destination is writable** and skip
  (never crash into half-written files): output folder is probed at startup with a
  real write test, and each download is re-probed before yt-dlp runs.
- If you see `[FAIL] Directory is not writable`, fix share owner/permissions on
  Unraid (`Tools → New Permissions`, or set the share's *Owner* to `nobody:users`)
  rather than re-running with root.

---

## 8. Local build (optional)

Only if you want to test an image before pushing:

```sh
docker build -t music-video-grabarr:local .
docker run --rm -v /mnt/user/music:/music music-video-grabarr:local \
  vevo --music-dir /music --output-dir /videos --dry-run
```

To override the pinned yt-dlp version:

```sh
docker build --build-arg YT_DLP_VERSION=2025.06.30 -t music-video-grabarr:local .
```

---

## 9. Common pitfalls

| Symptom | Fix |
|---|---|
| `denied: permission_denied` pulling from ghcr | Package is private → `docker login ghcr.io` on Unraid (token w/ `read:packages`) or make the package public (§1.4) |
| `[FAIL] Directory is not writable` at startup | Share is RO or owner mismatch: check share settings / `newperms`; container user = `PUID/PGID` |
| `Sign in to confirm you're not a bot` | Provide `--cookies-file /config/cookies.txt` (§6) |
| Wikipedia/YouTube unreachable | DNS inside container — usually fixed by *Docker Settings → Host access to custom networks* or using br0 with proper gateway |
| Long concerts fill the boot disk | They are muxed in the container's `/tmp`; keep the image's temp on cache by not filling appdata — the temp dir is cleaned per download automatically |
