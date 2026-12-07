#!/usr/bin/env python3
"""
Artist-channel-first Vevo / Official Music Video downloader for Lidarr + Plex.

Supports two Plex storage modes:
  1. Global Music Videos Folder (default):
       <OUTPUT_DIR>/<Artist Name>/<Track Title>-video.mp4
  2. Inline in Album Folder (--inline / --album-folder):
       <MUSIC_DIR>/<Artist_Name>/<Album_Name>/<Track_Filename>-video.ext
     With optional migration from Global folder via --from-global {move,copy}.

Removes leftover partial/unmerged files before downloading, downloads and muxes
on local SSD before streaming to network shares, and applies chown 99:100 and
chmod 644 to every downloaded or migrated video file.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time

AUDIO_EXTS = {".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".alac", ".wma"}
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi"}

# Ownership/mode applied to downloaded files. Overridable via env (Docker maps
# PUID/PGID onto these; defaults match the common Unraid Plex 99:100 setup).
VIDEO_UID = int(os.environ.get("VIDEO_UID", "99"))
VIDEO_GID = int(os.environ.get("VIDEO_GID", "100"))
VIDEO_MODE = 0o644
DIR_MODE = 0o755

COMPILATION_ARTISTS = {"various artists", "various", "va", "soundtrack", "original soundtrack"}

# Optional Netscape cookie file for yt-dlp (set via --cookies-file; needed in Docker,
# where there is no browser to pull cookies from).
COOKIES_FILE: str | None = None

PLEX_VIDEO_SUFFIX_RE = re.compile(
    r"-(video|live|concert|interview|behindthescenes|scene|deleted|featurette|short|trailer|lyrics)$",
    re.IGNORECASE,
)

# Leftover yt-dlp / interrupted-transfer artifacts tied to "-video" outputs
LEFTOVER_PARTIAL_RE = re.compile(
    r"-video(?:"
    r"(?:\.[^/]+)?\.(?:part(?:-Frag\d+)?|ytdl|tmp)"
    r"|\.f\d+\.(?:mp4|m4a|webm|mkv|mov|m4v|avi)"
    r"|\.temp\.(?:mp4|mkv|webm)"
    r"|\.webp"
    r")$",
    re.IGNORECASE,
)

# Bracketed/parenthetical descriptors to strip when isolating song titles
BRACKET_NOISE_RE = re.compile(
    r"[\(\[].*?(official|music video|video|hd|4k|uhd|hq|remaster\w*|upgrade|explicit|clean|"
    r"vevo|album version|radio edit|mono|stereo|deluxe|bonus|uncensored|director'?s cut|"
    r"version|feat\.?|ft\.?|with\s+\w+|prod\.?).*?[\)\]]",
    re.IGNORECASE,
)

# Trailing descriptors outside brackets (e.g., "| Official Music Video", "- Official Video")
TRAILING_VIDEO_NOISE_RE = re.compile(
    r"(\s*[\|\-–—:]\s*(official\s*(hd|4k)?\s*(music\s*)?video|music\s*video|vevo|"
    r"official\s*hd\s*video|4k\s*remaster|hd\s*remaster))+$",
    re.IGNORECASE,
)

# Terms that disqualify a candidate unless the local track title itself contains them
REJECT_TITLE_TERMS = (
    "lyric video",
    "lyrics",
    "official audio",
    "audio only",
    "karaoke",
    "instrumental",
    "reaction",
    "cover by",
    "behind the scenes",
    "making of",
    "interview",
    "live at",
    "live from",
    "live in",
    "concert",
    "full album",
    "1 hour",
    "slowed",
    "reverb",
    "sped up",
    "nightcore",
    "teaser",
    "trailer",
    "unboxing",
    "podcast",
    "commentary",
    "track by track",
    "acoustic",
    "remix",
    "unplugged",
    "visualizer",
)


def is_leftover_partial(filename: str) -> bool:
    """Return True if filename is an orphaned yt-dlp partial/unmerged/thumbnail/tmp file."""
    return bool(LEFTOVER_PARTIAL_RE.search(filename))


def cleanup_leftover_partials(partials: list[Path], dry_run: bool = False) -> int:
    """Delete leftover partial files before downloads start (preview only in --dry-run)."""
    unique_paths = sorted({p for p in partials if p.exists()})
    if not unique_paths:
        return 0

    print(f"Found {len(unique_paths)} leftover partial file(s) before downloading:")
    removed = 0
    for path in unique_paths:
        if dry_run:
            print(f"  [DRY RUN] Would remove leftover partial: {path}")
            removed += 1
            continue
        try:
            path.unlink(missing_ok=True)
            print(f"  [CLEANUP] Removed leftover partial: {path}")
            removed += 1
        except OSError as exc:
            print(f"  [WARN] Could not remove {path}: {exc}")

    print()
    return removed


def apply_video_permissions(
    path: Path,
    uid: int = VIDEO_UID,
    gid: int = VIDEO_GID,
    mode: int = VIDEO_MODE,
) -> None:
    """Set chmod 644 and chown 99:100 on a video file (non-fatal if blocked by SMB/non-root)."""
    try:
        os.chmod(path, mode)
    except OSError as exc:
        print(f"    [WARN] chmod {mode:o} failed on {path.name}: {exc}")

    try:
        os.chown(path, uid, gid)
    except OSError as exc:
        print(f"    [WARN] chown {uid}:{gid} failed on {path.name}: {exc}")


def apply_dir_permissions(
    path: Path,
    uid: int = VIDEO_UID,
    gid: int = VIDEO_GID,
    mode: int = DIR_MODE,
) -> None:
    """Set chmod 755 and chown 99:100 on a newly created directory."""
    try:
        os.chmod(path, mode)
    except OSError:
        pass
    try:
        os.chown(path, uid, gid)
    except OSError:
        pass


_VERIFIED_DIRS: set[Path] = set()


def probe_write_dir(path: Path, token: str | None = None) -> tuple[bool, str]:
    """Create and delete a temp file to prove the directory is actually writable."""
    probe = path / (token or f".write_test_{os.getpid()}")
    try:
        with open(probe, "w") as fh:
            fh.write("p")
        probe.unlink()
        return True, ""
    except OSError as exc:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass
        return False, str(exc)


def nearest_existing_ancestor(path: Path) -> Path:
    """Walk up from path to the first directory that already exists."""
    cur = path
    while not cur.exists():
        if cur.parent == cur:
            return cur
        cur = cur.parent
    return cur


def verify_folder_permissions(label: str, path: Path, uid: int = VIDEO_UID, gid: int = VIDEO_GID) -> None:
    """Fail fast at startup when the output/root folder can't be written to."""
    print(f"Verifying output permissions ({label}): {path}")

    if not path.is_dir():
        print(f"  [FAIL] Not a directory: {path}")
        sys.exit(1)

    try:
        st = path.stat()
    except OSError as exc:
        print(f"  [FAIL] Cannot stat {path}: {exc}")
        sys.exit(1)

    print(f"  mode={oct(st.st_mode & 0o777)} uid={st.st_uid} gid={st.st_gid} (target uid={uid} gid={gid})")

    # uid/gid targets only apply when files land on a share that needs 99:100; just report mismatch.
    if st.st_uid != uid or st.st_gid != gid:
        print(f"  [INFO] Existing owner differs from target {uid}:{gid}; new files will be chowned on save.")

    ok, exc = probe_write_dir(path)
    if not ok:
        print(f"  [FAIL] Directory is not writable ({exc}).")
        print("         Fix permissions/ownership (or run with write access) before downloading.")
        sys.exit(1)

    _VERIFIED_DIRS.add(path)
    print("  [OK] Directory is writable.")
    print()


def ensure_writable_ancestor(path: Path, what: str = "Destination folder") -> None:
    """Raise PermissionError when the nearest existing ancestor of path cannot be written."""
    check_path = nearest_existing_ancestor(path)
    if check_path in _VERIFIED_DIRS:
        return
    ok, exc = probe_write_dir(check_path)
    if not ok:
        raise PermissionError(f"{what} is not writable ({check_path}): {exc}")
    _VERIFIED_DIRS.add(check_path)


def sanitize_filename(name: str) -> str:
    """Make a string safe for macOS/SMB/Plex filenames."""
    name = re.sub(r'[/:*?"<>|\\]', "", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name.rstrip(".")


def compact_alnum(text: str) -> str:
    """Lowercase alphanumeric only (useful for matching handles like AC/DC -> acdcvevo)."""
    return re.sub(r"[^a-z0-9]", "", text.lower())


def normalize_text(text: str) -> str:
    """Lowercase and strip edition noise/punctuation for reliable comparison."""
    text = text.lower().replace("&", " and ")
    text = BRACKET_NOISE_RE.sub(" ", text)
    text = re.sub(r"\b(feat\.?|ft\.?)\s+.*$", " ", text)
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def extract_song_title_from_yt(yt_title: str, artist: str) -> str:
    """Isolate the core song title from a YouTube upload title."""
    cleaned = TRAILING_VIDEO_NOISE_RE.sub("", yt_title).strip()
    cleaned = BRACKET_NOISE_RE.sub(" ", cleaned).strip()
    cleaned = re.sub(r"\b(feat\.?|ft\.?)\s+.*$", "", cleaned, flags=re.IGNORECASE).strip()

    norm_artist = normalize_text(artist)
    parts = [p.strip() for p in re.split(r"\s+[-–—\|]\s+|:\s+", cleaned) if p.strip()]

    if len(parts) >= 2:
        first_norm = normalize_text(parts[0])
        last_norm = normalize_text(parts[-1])

        if first_norm == norm_artist or norm_artist in first_norm.split(","):
            cleaned = " ".join(parts[1:])
        elif last_norm == norm_artist:
            cleaned = " ".join(parts[:-1])

    norm_song = normalize_text(cleaned)
    if norm_song.startswith(norm_artist + " "):
        norm_song = norm_song[len(norm_artist) :].strip()

    return norm_song


def build_inline_dest_base(audio_path: Path, track_title: str = "") -> Path:
    """
    Build Plex inline music video path (without extension):
      Music/Artist_Name/Album_Name/Track_Filename-video
    Preserves the exact Track_Filename prefix required by Plex without repeating the track title.
    """
    del track_title  # Kept for call-site compatibility
    track_stem = audio_path.stem
    suffix = "-video"

    # Keep final filename (with extension) safely under 255 bytes (APFS/SMB/ext4 limit)
    max_stem_bytes = 245 - len(suffix.encode("utf-8"))
    while len(track_stem.encode("utf-8")) > max_stem_bytes:
        track_stem = track_stem[:-1].rstrip()

    return audio_path.parent / f"{track_stem}{suffix}"


def index_global_videos(
    output_dir: Path | None,
    artist_filter: str | None = None,
) -> tuple[dict[str, Path], list[Path]]:
    """
    Scan the Global Music Videos Folder once:
      - Index valid videos by normalized 'artist||title'
      - Collect any leftover partial files for pre-download cleanup
    """
    existing: dict[str, Path] = {}
    partials: list[Path] = []
    if not output_dir or not output_dir.exists():
        return existing, partials

    for root, _, files in os.walk(output_dir):
        rel = Path(root).relative_to(output_dir)
        norm_artist = normalize_text(rel.parts[0]) if rel.parts else ""

        for fname in files:
            fpath = Path(root) / fname

            if is_leftover_partial(fname):
                if not artist_filter or artist_filter.lower() in str(fpath).lower():
                    partials.append(fpath)
                continue

            if fpath.suffix.lower() not in VIDEO_EXTS:
                continue

            stem = PLEX_VIDEO_SUFFIX_RE.sub("", fpath.stem).strip()
            artist_key = norm_artist

            if " - " in stem:
                prefix, remainder = stem.split(" - ", 1)
                if not artist_key:
                    artist_key = normalize_text(prefix)
                    stem = remainder
                elif normalize_text(prefix) == artist_key:
                    stem = remainder

            norm_title = normalize_text(stem)
            if artist_key and norm_title:
                existing[f"{artist_key}||{norm_title}"] = fpath

    print(f"Indexed {len(existing)} video(s) in Global Music Videos Folder.")
    return existing, partials


def find_global_video(key: str, dest_base: Path | None, global_index: dict[str, Path]) -> Path | None:
    if key in global_index and global_index[key].exists():
        return global_index[key]
    if dest_base is not None:
        for ext in VIDEO_EXTS:
            candidate = Path(f"{dest_base}{ext}")
            if candidate.exists():
                return candidate
    return None


def find_inline_video_for_track(
    audio_files: list[Path],
    norm_title: str,
    inline_videos_by_dir: dict[Path, list[Path]],
) -> Path | None:
    """Check whether any album folder containing this track already has a matching inline video."""
    for audio_path in audio_files:
        vids = inline_videos_by_dir.get(audio_path.parent)
        if not vids:
            continue

        track_stem_lower = audio_path.stem.lower()
        for vid in vids:
            vstem = vid.stem
            vstem_lower = vstem.lower()

            # 1. Exact Plex inline prefix match: "<Track_Filename>-video" or "<Track_Filename> - <Desc>-video"
            if vstem_lower.startswith(f"{track_stem_lower} - ") or vstem_lower.startswith(
                f"{track_stem_lower}-"
            ):
                return vid

            # 2. Fallback normalized stem match inside the same album folder
            stripped = PLEX_VIDEO_SUFFIX_RE.sub("", vstem).strip()
            stripped = re.sub(r"^\d+[\s.\-_]+", "", stripped).strip()
            if normalize_text(stripped) == norm_title:
                return vid

    return None


def pick_primary_audio_file(audio_files: list[Path], artist_name: str, music_dir: Path) -> Path:
    """
    If the same track exists in multiple albums (e.g., studio album + compilation),
    prefer the artist's own folder over Various Artists / compilations.
    """
    norm_artist = normalize_text(artist_name)

    def sort_key(fp: Path) -> tuple[int, int, str]:
        try:
            top_dir = fp.relative_to(music_dir).parts[0]
        except Exception:
            top_dir = ""
        top_norm = normalize_text(top_dir)
        is_artist_folder = 0 if top_norm == norm_artist else 1
        is_compilation = 1 if top_dir.lower() in COMPILATION_ARTISTS else 0
        return (is_compilation, is_artist_folder, str(fp).lower())

    return sorted(audio_files, key=sort_key)[0]


def read_audio_tags(filepath: Path) -> tuple[Path, str | None, str | None]:
    """Read (filepath, artist, title) from audio metadata via ffprobe."""
    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        str(filepath),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if res.returncode != 0:
            return filepath, None, None
        data = json.loads(res.stdout)
        tags = {k.lower(): v.strip() for k, v in data.get("format", {}).get("tags", {}).items()}
        album_artist = tags.get("album_artist") or ""
        track_artist = tags.get("artist") or ""

        if album_artist and album_artist.lower() not in COMPILATION_ARTISTS:
            artist = album_artist
        else:
            artist = track_artist

        title = tags.get("title")
        return filepath, (artist or None), (title or None)
    except Exception:
        return filepath, None, None


def collect_library(
    music_dir: Path,
    artist_filter: str | None = None,
    workers: int = 8,
) -> tuple[dict[str, dict], dict[Path, list[Path]], list[Path]]:
    """
    Walk music_dir once to discover audio files, valid inline videos, AND leftover
    partial files, then read audio tags concurrently and group tracks by artist.
    """
    audio_files: list[Path] = []
    inline_videos_by_dir: dict[Path, list[Path]] = {}
    leftover_partials: list[Path] = []
    inline_video_count = 0

    for root, _, files in os.walk(music_dir):
        root_path = Path(root)
        for fname in files:
            fpath = root_path / fname

            if is_leftover_partial(fname):
                if not artist_filter or artist_filter.lower() in str(fpath).lower():
                    leftover_partials.append(fpath)
                continue

            ext = fpath.suffix.lower()
            if ext in AUDIO_EXTS:
                audio_files.append(fpath)
            elif ext in VIDEO_EXTS:
                inline_videos_by_dir.setdefault(root_path, []).append(fpath)
                inline_video_count += 1

    print(
        f"Found {len(audio_files)} audio file(s), {inline_video_count} inline video(s), "
        f"and {len(leftover_partials)} leftover partial(s) in {music_dir}. "
        f"Reading tags ({workers} threads)..."
    )

    artists: dict[str, dict] = {}
    scanned = 0

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(read_audio_tags, fp) for fp in audio_files]
        for fut in as_completed(futures):
            scanned += 1
            if scanned % 1000 == 0:
                print(f"  ...read {scanned}/{len(audio_files)} files")

            fpath, artist, title = fut.result()
            if not artist or not title:
                continue
            if artist_filter and artist_filter.lower() not in artist.lower():
                continue

            norm_artist = normalize_text(artist)
            norm_title = normalize_text(title)
            if not norm_artist or not norm_title:
                continue

            track_key = f"{norm_artist}||{norm_title}"
            bucket = artists.setdefault(norm_artist, {"name": artist, "tracks": {}})
            track_entry = bucket["tracks"].setdefault(
                track_key,
                {"title": title, "norm_title": norm_title, "files": []},
            )
            track_entry["files"].append(fpath)

    total_tracks = sum(len(v["tracks"]) for v in artists.values())
    print(f"Grouped into {len(artists)} artist(s) and {total_tracks} unique track(s).\n")
    return artists, inline_videos_by_dir, leftover_partials


def run_ytdlp_json(args: list[str], cookies_browser: str | None = None, timeout: int = 120) -> list[dict]:
    """Run yt-dlp with --dump-json and parse line-delimited JSON output."""
    cmd = ["yt-dlp", "--dump-json", "--no-warnings", "--ignore-errors", *args]
    if cookies_browser:
        cmd.extend(["--cookies-from-browser", cookies_browser])
    if COOKIES_FILE:
        cmd.extend(["--cookies", COOKIES_FILE])

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return []

    items = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            items.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return items


def classify_channel_match(
    artist: str,
    channel_name: str,
    uploader_id: str,
    vevo_only: bool = False,
) -> int:
    """Return confidence tier (2 = VEVO, 1 = Official Artist Channel, 0 = reject)."""
    ch_lower = channel_name.lower().strip()
    if ch_lower.endswith("- topic") or ch_lower.endswith(" topic"):
        return 0

    c_artist = compact_alnum(artist)
    c_artist_nothe = c_artist[3:] if c_artist.startswith("the") and len(c_artist) > 5 else c_artist

    c_ch = compact_alnum(channel_name)
    c_handle = compact_alnum(uploader_id.lstrip("@"))

    if not c_artist:
        return 0

    vevo_targets = {f"{c_artist}vevo", f"{c_artist_nothe}vevo"}
    if c_ch in vevo_targets or c_handle in vevo_targets:
        return 2

    if vevo_only:
        return 0

    oac_targets = {
        c_artist,
        c_artist_nothe,
        f"the{c_artist_nothe}",
        f"{c_artist}official",
        f"{c_artist}music",
        f"{c_artist}band",
        f"{c_artist}tv",
        f"{c_artist_nothe}official",
        f"{c_artist_nothe}music",
    }
    if c_ch in oac_targets or c_handle in oac_targets:
        return 1

    return 0


def discover_artist_channels(
    artist: str,
    vevo_only: bool = False,
    cookies_browser: str | None = None,
) -> list[dict]:
    """Do 1 flat YouTube search per artist to locate their VEVO / Official Artist Channel."""
    query = f"{artist} vevo official music video" if vevo_only else f"{artist} official music video"
    entries = run_ytdlp_json(
        ["--flat-playlist", f"ytsearch10:{query}"],
        cookies_browser=cookies_browser,
        timeout=60,
    )

    channels: dict[str, dict] = {}
    for entry in entries:
        ch_id = entry.get("channel_id") or ""
        ch_name = entry.get("channel") or entry.get("uploader") or ""
        uploader_id = entry.get("uploader_id") or ""
        ch_url = entry.get("channel_url") or entry.get("uploader_url") or ""

        if not ch_url and ch_id:
            ch_url = f"https://www.youtube.com/channel/{ch_id}"
        if not ch_url:
            continue

        tier = classify_channel_match(artist, ch_name, uploader_id, vevo_only=vevo_only)
        if tier == 0:
            continue

        dedupe_key = ch_id or ch_url
        if dedupe_key not in channels or tier > channels[dedupe_key]["tier"]:
            channels[dedupe_key] = {
                "id": ch_id,
                "name": ch_name,
                "url": ch_url.rstrip("/"),
                "tier": tier,
            }

    return sorted(channels.values(), key=lambda c: c["tier"], reverse=True)


def scrape_channel_videos(
    channel_url: str,
    channel_name: str,
    tier: int,
    max_videos: int = 1000,
    cookies_browser: str | None = None,
) -> list[dict]:
    """Scrape a channel's /videos tab in a single flat-playlist pass."""
    target_url = channel_url.rstrip("/")
    if not target_url.endswith("/videos"):
        target_url = f"{target_url}/videos"

    raw = run_ytdlp_json(
        ["--flat-playlist", "--playlist-end", str(max_videos), target_url],
        cookies_browser=cookies_browser,
        timeout=180,
    )

    videos = []
    for item in raw:
        vid_id = item.get("id")
        title = item.get("title")
        if not vid_id or not title:
            continue
        videos.append(
            {
                "id": vid_id,
                "title": title,
                "url": item.get("url") or f"https://www.youtube.com/watch?v={vid_id}",
                "duration": item.get("duration"),
                "view_count": item.get("view_count") or 0,
                "channel": channel_name,
                "tier": tier,
            }
        )
    return videos


def match_track_in_catalog(
    artist: str,
    track_title: str,
    catalog: list[dict],
) -> dict | None:
    """Match a local track against an artist's scraped channel video catalog in memory."""
    norm_local = normalize_text(track_title)
    local_lower = track_title.lower()
    if not norm_local:
        return None

    best_video = None
    best_score = -10_000

    for vid in catalog:
        yt_title = vid.get("title") or ""
        yt_lower = yt_title.lower()
        duration = vid.get("duration")

        if isinstance(duration, (int, float)) and (duration < 90 or duration > 720):
            continue

        if any(bad in yt_lower and bad not in local_lower for bad in REJECT_TITLE_TERMS):
            continue

        extracted = extract_song_title_from_yt(yt_title, artist)
        if extracted != norm_local:
            continue

        score = 0
        if vid.get("tier") == 2 or "vevo" in (vid.get("channel") or "").lower():
            score += 30
        if "official music video" in yt_lower:
            score += 50
        elif "official video" in yt_lower or "music video" in yt_lower:
            score += 35
        elif "official hd video" in yt_lower or "official 4k video" in yt_lower:
            score += 40
        if "4k" in yt_lower or "hd" in yt_lower or "remaster" in yt_lower:
            score += 15
        if any(pen in yt_lower for pen in ("vertical", "alternate", "clean", "edited", "censored")):
            score -= 25

        views = vid.get("view_count") or 0
        score += min(views / 10_000_000, 10)

        if score > best_score:
            best_score = score
            best_video = vid

    return best_video


def download_video(
    url: str,
    dest_path_no_ext: Path,
    archive_file: Path,
    cookies_browser: str | None = None,
) -> Path | None:
    """
    Download and mux video locally on SSD (avoids macOS SMB drops and stale .part
    HTTP 416 errors), then stream cleanly to the destination share and apply 99:100 / 644.

    Returns None without launching yt-dlp when the destination folder cannot be written to.
    """
    try:
        ensure_writable_ancestor(dest_path_no_ext.parent, "Destination folder")
    except PermissionError as exc:
        print(f"    [ERROR] {exc} - skipping download (no point downloading if it can't be saved).")
        return None

    parent_existed = dest_path_no_ext.parent.exists()
    dest_path_no_ext.parent.mkdir(parents=True, exist_ok=True)
    if not parent_existed:
        apply_dir_permissions(dest_path_no_ext.parent)

    with tempfile.TemporaryDirectory(prefix="ytdlp_vevo_") as tmp_dir:
        local_base = Path(tmp_dir) / "video"
        cmd = [
            "yt-dlp",
            "-f",
            "bv*[height<=1080][vcodec^=avc1]+ba[acodec^=mp4a]/bv*[height<=1080][ext=mp4]+ba[ext=m4a]/bv*[height<=1080]+ba/b",
            "--merge-output-format",
            "mp4",
            "--no-continue",
            "--retries",
            "10",
            "--fragment-retries",
            "10",
            "--file-access-retries",
            "5",
            "--embed-thumbnail",
            "--add-metadata",
            "--download-archive",
            str(archive_file),
            "-o",
            f"{local_base}.%(ext)s",
            url,
        ]
        if cookies_browser:
            cmd.extend(["--cookies-from-browser", cookies_browser])
        if COOKIES_FILE:
            cmd.extend(["--cookies", COOKIES_FILE])

        res = subprocess.run(cmd)
        if res.returncode != 0:
            return None

        local_file: Path | None = None
        for ext in (".mp4", *sorted(VIDEO_EXTS - {".mp4"})):
            candidate = Path(f"{local_base}{ext}")
            if candidate.exists():
                local_file = candidate
                break

        if local_file is None:
            return None

        final_dest = Path(f"{dest_path_no_ext}{local_file.suffix}")

        # Re-verify the destination directory just before writing (shares can go read-only,
        # unmount, or drop mid-run). Skip the transfer rather than failing to save.
        ok, perm_exc = probe_write_dir(final_dest.parent, token=".save_test")
        if not ok:
            print(f"    [ERROR] Cannot write to destination folder {final_dest.parent} ({perm_exc}) - skipping save.")
            return None

        remote_tmp = Path(f"{dest_path_no_ext}{local_file.suffix}.tmp")

        try:
            with open(local_file, "rb") as src, open(remote_tmp, "wb") as dst:
                shutil.copyfileobj(src, dst, length=4 * 1024 * 1024)
            remote_tmp.replace(final_dest)
        except OSError as exc:
            print(f"    [ERROR] Transfer failed for {final_dest.name}: {exc}")
            remote_tmp.unlink(missing_ok=True)
            return None

    apply_video_permissions(final_dest)
    return final_dest


def migrate_from_global(
    src_path: Path,
    dest_base: Path,
    action: str,
    dry_run: bool,
) -> tuple[bool, Path]:
    """Move or copy a video from Global Music Videos Folder to the inline album folder."""
    dest_path = Path(f"{dest_base}{src_path.suffix}")
    if dest_path.exists():
        return False, dest_path

    try:
        ensure_writable_ancestor(dest_path, "Album folder")
    except PermissionError as exc:
        print(f"    [ERROR] {exc} - skipping {action}.")
        return False, dest_path

    verb = "move" if action == "move" else "copy"
    if dry_run:
        print(f"    [DRY RUN] Would {verb}: {src_path} -> {dest_path}")
        return True, dest_path

    try:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        if action == "move":
            shutil.move(str(src_path), str(dest_path))
        else:
            shutil.copy2(src_path, dest_path)
    except OSError as exc:
        print(f"    [ERROR] {action.title()} failed for {dest_path.name}: {exc}")
        return False, dest_path

    apply_video_permissions(dest_path)
    print(f"    [{action.upper()}] {src_path.name} -> {dest_path}")
    return True, dest_path


def load_json(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Scrape each local artist's VEVO/official channel once and download matching music videos."
    )
    parser.add_argument("--music-dir", required=True, help="Path to Lidarr/Plex music root folder")
    parser.add_argument(
        "--output-dir",
        help="Path to Plex Global Music Videos folder (required unless --inline is used without --from-global)",
    )
    parser.add_argument(
        "--inline",
        "--album-folder",
        dest="inline",
        action="store_true",
        help="Store videos inline in each track's album folder: Track_Filename-video.ext",
    )
    parser.add_argument(
        "--from-global",
        choices=["move", "copy"],
        help="Sub-option for --inline: move or copy existing videos from --output-dir into the album folder",
    )
    parser.add_argument(
        "--migrate-only",
        action="store_true",
        help="With --inline --from-global, only move/copy existing Global videos without scraping/downloading",
    )
    parser.add_argument("--artist", help="Only process artists matching this substring")
    parser.add_argument("--vevo-only", action="store_true", help="Only scrape strict *VEVO channels (skip OACs)")
    parser.add_argument("--refresh-cache", action="store_true", help="Re-scrape artist channels even if cached")
    parser.add_argument("--max-channel-videos", type=int, default=1000, help="Max videos to index per channel")
    parser.add_argument("--limit", type=int, default=0, help="Max YouTube downloads this run (0 = unlimited)")
    parser.add_argument("--dry-run", action="store_true", help="Preview cleanup, migrations, and matches without modifying files")
    parser.add_argument(
        "--cookies",
        choices=["chrome", "safari", "firefox", "brave", "edge"],
        help="Browser to pull YouTube cookies from",
    )
    parser.add_argument(
        "--cookies-file",
        help="Netscape-format cookies.txt for yt-dlp (typical in Docker where no browser exists)",
    )
    parser.add_argument("--min-sleep", type=float, default=2.0, help="Min seconds between downloads/scrapes")
    parser.add_argument("--max-sleep", type=float, default=5.0, help="Max seconds between downloads/scrapes")
    parser.add_argument("--workers", type=int, default=8, help="Threads for local ffprobe tag scanning")
    args = parser.parse_args()

    global COOKIES_FILE
    if args.cookies_file:
        COOKIES_FILE = args.cookies_file

    # Validate flag combinations
    if args.from_global and not args.inline:
        parser.error("--from-global requires --inline (or --album-folder).")
    if args.migrate_only and not args.from_global:
        parser.error("--migrate-only requires --inline and --from-global {move,copy}.")
    if not args.output_dir and (not args.inline or args.from_global):
        parser.error("--output-dir is required unless --inline is used without --from-global.")

    music_dir = Path(args.music_dir).expanduser().resolve()
    output_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else None

    if output_dir:
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"[FAIL] Cannot create/open output folder {output_dir}: {exc}")
            sys.exit(1)
        meta_dir = output_dir
    else:
        meta_dir = music_dir / ".vevo_cache"
        try:
            meta_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"[FAIL] Cannot create/open metadata folder {meta_dir} ({exc}).")
            print("       Music folder is not writable - videos could not be saved there.")
            sys.exit(1)

    # Verify output folder permissions before starting. No point downloading files
    # that can't be saved (and with --inline, both music dir and output dir matter).
    targets: list[tuple[str, Path]] = [("Music library", music_dir)]
    if output_dir:
        targets.append(("Global Music Videos folder", output_dir))
    for label, path in targets:
        verify_folder_permissions(label, path)

    cache_file = meta_dir / ".artist_channels_cache.json"
    overrides_file = meta_dir / "channel_overrides.json"
    archive_file = meta_dir / ".ytdlp_archive.txt"

    channel_cache = load_json(cache_file)
    overrides = {normalize_text(k): v for k, v in load_json(overrides_file).items()}

    global_videos, global_partials = index_global_videos(output_dir, args.artist)
    artists, inline_videos_by_dir, inline_partials = collect_library(
        music_dir, args.artist, workers=args.workers
    )

    # Remove any leftover partial/unmerged files before starting downloads
    partials_removed = cleanup_leftover_partials(
        [*global_partials, *inline_partials],
        dry_run=args.dry_run,
    )

    stats = {
        "partials_removed": partials_removed,
        "artists_scraped": 0,
        "artists_cached": 0,
        "artists_no_channel": [],
        "skipped_exists": 0,
        "moved_from_global": 0,
        "copied_from_global": 0,
        "matched": 0,
        "downloaded": 0,
        "failed": 0,
    }

    sorted_artists = sorted(artists.items(), key=lambda kv: kv[1]["name"].lower())

    for idx, (norm_artist, info) in enumerate(sorted_artists, 1):
        artist_name = info["name"]
        tracks = info["tracks"]
        safe_artist = sanitize_filename(artist_name)

        # Pre-check each track: skip existing, migrate from Global if requested, or queue for YouTube
        missing_tracks: list[tuple[str, str, Path, Path]] = []

        for track_key, tinfo in sorted(tracks.items(), key=lambda x: x[1]["title"].lower()):
            track_title = tinfo["title"]
            norm_title = tinfo["norm_title"]
            audio_files: list[Path] = tinfo["files"]
            primary_audio = pick_primary_audio_file(audio_files, artist_name, music_dir)

            inline_existing = find_inline_video_for_track(audio_files, norm_title, inline_videos_by_dir)
            global_dest_base = (
                output_dir / safe_artist / f"{sanitize_filename(track_title)}-video"
                if output_dir
                else None
            )
            global_existing = find_global_video(track_key, global_dest_base, global_videos)

            if args.inline:
                inline_dest_base = build_inline_dest_base(primary_audio, track_title)

                # 1. Already exists inline in album folder
                if inline_existing is not None:
                    stats["skipped_exists"] += 1
                    continue

                # 2. Exists in Global folder -> move/copy if --from-global is set, else skip
                if global_existing is not None:
                    if args.from_global:
                        changed, new_path = migrate_from_global(
                            global_existing,
                            inline_dest_base,
                            action=args.from_global,
                            dry_run=args.dry_run,
                        )
                        if changed:
                            if args.from_global == "move":
                                stats["moved_from_global"] += 1
                                if not args.dry_run:
                                    global_videos.pop(track_key, None)
                            else:
                                stats["copied_from_global"] += 1
                            if not args.dry_run:
                                inline_videos_by_dir.setdefault(new_path.parent, []).append(new_path)
                        else:
                            stats["skipped_exists"] += 1
                    else:
                        stats["skipped_exists"] += 1
                    continue

                # 3. Missing everywhere -> queue for inline download
                missing_tracks.append((track_key, track_title, inline_dest_base, primary_audio))
            else:
                # Global folder mode: skip if video exists in either Global or inline folder
                if global_existing is not None or inline_existing is not None:
                    stats["skipped_exists"] += 1
                    continue

                assert global_dest_base is not None
                missing_tracks.append((track_key, track_title, global_dest_base, primary_audio))

        if args.migrate_only:
            continue

        if not missing_tracks:
            print(
                f"[{idx}/{len(sorted_artists)}] {artist_name}: all {len(tracks)} track(s) already covered. Skipping."
            )
            continue

        # Load or scrape this artist's channel catalog
        cache_entry = channel_cache.get(norm_artist)
        if cache_entry and not args.refresh_cache and cache_entry.get("vevo_only") == args.vevo_only:
            catalog = cache_entry.get("videos", [])
            stats["artists_cached"] += 1
            print(
                f"[{idx}/{len(sorted_artists)}] {artist_name}: using cached catalog "
                f"({len(catalog)} videos, {len(missing_tracks)} local tracks missing videos)"
            )
        else:
            print(f"[{idx}/{len(sorted_artists)}] {artist_name}: discovering channel(s)...")
            if norm_artist in overrides:
                raw_urls = overrides[norm_artist]
                if isinstance(raw_urls, str):
                    raw_urls = [raw_urls]
                channels = [{"id": u, "name": artist_name, "url": u, "tier": 2} for u in raw_urls]
            else:
                channels = discover_artist_channels(
                    artist_name, vevo_only=args.vevo_only, cookies_browser=args.cookies
                )

            catalog = []
            seen_vids: set[str] = set()
            for ch in channels:
                print(f"    -> Scraping {ch['name']} ({ch['url']}/videos)...")
                vids = scrape_channel_videos(
                    ch["url"],
                    ch["name"],
                    ch["tier"],
                    max_videos=args.max_channel_videos,
                    cookies_browser=args.cookies,
                )
                for v in vids:
                    if v["id"] not in seen_vids:
                        seen_vids.add(v["id"])
                        catalog.append(v)

            stats["artists_scraped"] += 1
            channel_cache[norm_artist] = {
                "artist": artist_name,
                "vevo_only": args.vevo_only,
                "channels": channels,
                "videos": catalog,
                "scraped_at": int(time.time()),
            }
            save_json(cache_file, channel_cache)
            print(f"    -> Indexed {len(catalog)} video(s) across {len(channels)} channel(s).")
            time.sleep(random.uniform(args.min_sleep, args.max_sleep))

        if not catalog:
            stats["artists_no_channel"].append(artist_name)
            continue

        # Match missing local tracks in memory
        artist_matches: list[tuple[str, str, Path, dict]] = []
        for track_key, track_title, dest_base, _ in missing_tracks:
            match = match_track_in_catalog(artist_name, track_title, catalog)
            if match:
                artist_matches.append((track_key, track_title, dest_base, match))

        print(f"    -> Matched {len(artist_matches)}/{len(missing_tracks)} missing track(s) in memory.")

        for track_key, track_title, dest_base, match in artist_matches:
            if args.limit and stats["downloaded"] >= args.limit:
                print(f"\nReached --limit {args.limit}. Stopping.")
                _print_summary(stats, dry_run=args.dry_run)
                return

            stats["matched"] += 1
            print(f"       [MATCH] {track_title}  ==>  {match['title']} ({match['url']})")
            print(f"               Target: {dest_base}.mp4")

            if args.dry_run:
                continue

            saved_path = download_video(match["url"], dest_base, archive_file, args.cookies)
            if saved_path is not None:
                stats["downloaded"] += 1
                if args.inline:
                    inline_videos_by_dir.setdefault(saved_path.parent, []).append(saved_path)
                else:
                    global_videos[track_key] = saved_path
            else:
                stats["failed"] += 1

            time.sleep(random.uniform(args.min_sleep, args.max_sleep))

    _print_summary(stats, dry_run=args.dry_run)


def _print_summary(stats: dict, dry_run: bool = False) -> None:
    prefix = "[DRY RUN] " if dry_run else ""
    print(f"\n--- {prefix}Summary ---")
    if stats["partials_removed"]:
        label = "Leftover partials found  " if dry_run else "Leftover partials removed"
        print(f"{label}: {stats['partials_removed']}")
    print(f"Artists scraped this run : {stats['artists_scraped']}")
    print(f"Artists loaded from cache: {stats['artists_cached']}")
    print(f"Tracks skipped (exists)  : {stats['skipped_exists']}")
    if stats["moved_from_global"]:
        print(f"Moved from Global folder : {stats['moved_from_global']}")
    if stats["copied_from_global"]:
        print(f"Copied from Global folder: {stats['copied_from_global']}")
    print(f"Tracks matched (YouTube) : {stats['matched']}")
    print(f"Videos downloaded        : {stats['downloaded']}")
    print(f"Downloads failed         : {stats['failed']}")
    if stats["artists_no_channel"]:
        print(f"\nArtists with no channel found ({len(stats['artists_no_channel'])}):")
        for name in stats["artists_no_channel"]:
            print(f"  - {name}")
        print("Tip: Add manual URLs to channel_overrides.json and re-run with --refresh-cache.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted. Channel cache was saved.")
        sys.exit(0)
