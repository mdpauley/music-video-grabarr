#!/usr/bin/env python3
"""
Discover an artist's headlining concert tours from Wikipedia, find the best
complete concert recording on YouTube via yt-dlp, and save it for Plex:

  Global mode (default):
    <OUTPUT_DIR>/<Artist Name>/<Tour Name> (<Years>)-concert.mp4

  Inline mode (--inline):
    <MUSIC_DIR>/<Artist Name>/<Album Folder>/<Tour Name> (<Years>)-concert.mp4

Applies chown 99:100 and chmod 644 to every downloaded video.
Zero pip dependencies (Python 3 stdlib + yt-dlp + ffmpeg).
"""

from __future__ import annotations

import argparse
from html.parser import HTMLParser
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi"}
AUDIO_EXTS = {".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".alac", ".wma"}

# Ownership/mode applied to downloaded files. Overridable via env (Docker maps
# PUID/PGID onto these; defaults match the common Unraid Plex 99:100 setup).
VIDEO_UID = int(os.environ.get("VIDEO_UID", "99"))
VIDEO_GID = int(os.environ.get("VIDEO_GID", "100"))
VIDEO_MODE = 0o644
DIR_MODE = 0o755

WIKI_API = "https://en.wikipedia.org/w/api.php"
WIKI_HEADERS = {"User-Agent": "PlexConcertFetcher/1.0 (personal media library script)"}

# Optional Netscape cookie file for yt-dlp (set via --cookies-file; needed in Docker,
# where there is no browser to pull cookies from).
COOKIES_FILE: str | None = None

# Words ignored when checking whether a YouTube title matches a tour's unique name
GENERIC_TOUR_WORDS = {
    "the",
    "a",
    "an",
    "and",
    "of",
    "in",
    "on",
    "at",
    "to",
    "for",
    "tour",
    "world",
    "stadium",
    "arena",
    "concert",
    "live",
    "show",
    "presents",
    "international",
    "north",
    "american",
    "european",
}

# Section headings on Wikipedia that should NOT be treated as headlining concert tours
SKIP_HEADING_TERMS = (
    "opening act",
    "supporting act",
    "support act",
    "festival",
    "award",
    "television",
    "tv show",
    "radio",
    "benefit",
    "sporting",
    "promotional",
    "one-off",
    "one off",
    "cancelled",
    "canceled",
    "postponed",
    "special guest",
    "guest appearance",
    "filmography",
    "see also",
    "references",
    "external links",
    "notes",
)

# YouTube title terms that usually indicate non-concert videos
REJECT_YT_TERMS = (
    "reaction",
    "reacting",
    "reacts",
    "review",
    "ranking",
    "ranked",
    "explained",
    "iceberg",
    "vlog",
    "grwm",
    "get ready with me",
    "outfit",
    "haul",
    "ticket",
    "audio only",
    "official audio",
    "full album",
    "karaoke",
    "instrumental",
    "tribute",
    "cover band",
    "best moments",
    "funny moments",
    "highlights",
    "documentary",
    "podcast",
    "analysis",
    "countdown",
    "roblox",
    "minecraft",
    "the sims",
    "sims 4",
    "piano version",
    "8d audio",
    "slowed",
    "reverb",
    "playlist",
    "setlist audio",
)


def apply_video_permissions(path: Path) -> None:
    """Set chmod 644 and chown 99:100 on a video file."""
    try:
        os.chmod(path, VIDEO_MODE)
    except OSError as exc:
        print(f"    [WARN] chmod 644 failed on {path.name}: {exc}")
    try:
        os.chown(path, VIDEO_UID, VIDEO_GID)
    except OSError as exc:
        print(f"    [WARN] chown 99:100 failed on {path.name}: {exc}")


def apply_dir_permissions(path: Path) -> None:
    """Set chmod 755 and chown 99:100 on a newly created directory."""
    try:
        os.chmod(path, DIR_MODE)
    except OSError:
        pass
    try:
        os.chown(path, VIDEO_UID, VIDEO_GID)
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


def verify_folder_permissions(label: str, path: Path) -> None:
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

    print(f"  mode={oct(st.st_mode & 0o777)} uid={st.st_uid} gid={st.st_gid} (target uid={VIDEO_UID} gid={VIDEO_GID})")

    # uid/gid targets only apply when files land on a share that needs 99:100; just report mismatch.
    if st.st_uid != VIDEO_UID or st.st_gid != VIDEO_GID:
        print(
            f"  [INFO] Existing owner differs from target {VIDEO_UID}:{VIDEO_GID}; "
            "new files will be chowned on save."
        )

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
    name = re.sub(r'[/:*?"<>|\\]', "", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name.rstrip(".")


def normalize_text(text: str) -> str:
    text = text.lower().replace("&", " and ")
    text = re.sub(r"\[[^\]]*\]", " ", text)  # strip Wikipedia footnotes like [1]
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def clean_wiki_cell(text: str) -> str:
    """Strip citation brackets like [1][a] and collapse whitespace."""
    text = re.sub(r"\[[^\]]*\]", "", text)
    text = text.replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def extract_years(text: str) -> list[int]:
    """Return sorted unique 4-digit years (1950-2035) found in a date string."""
    years = sorted({int(y) for y in re.findall(r"\b(19[5-9]\d|20[0-3]\d)\b", text)})
    return years


def format_year_span(years: list[int]) -> str:
    if not years:
        return ""
    if len(years) == 1:
        return str(years[0])
    return f"{years[0]}-{years[-1]}"


# ---------------------------------------------------------------------------
# Wikipedia API + HTML Table/List Parser
# ---------------------------------------------------------------------------


def wiki_api_get(params: dict) -> dict:
    query = urllib.parse.urlencode({**params, "format": "json"})
    req = urllib.request.Request(f"{WIKI_API}?{query}", headers=WIKI_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return {}


class WikiTourHTMLParser(HTMLParser):
    """
    Parses rendered Wikipedia HTML to extract tables and bullet lists tagged
    with their nearest preceding section heading (h2/h3/h4).
    """

    def __init__(self) -> None:
        super().__init__()
        self.heading_stack: dict[int, str] = {}
        self.current_heading_tag: int | None = None
        self.heading_buf: list[str] = []

        self.in_table = False
        self.table_depth = 0
        self.in_row = False
        self.in_cell = False
        self.cell_is_header = False
        self.cell_buf: list[str] = []
        self.current_row: list[tuple[bool, str]] = []
        self.current_table_rows: list[list[tuple[bool, str]]] = []
        self.current_table_headings: str = ""
        self.tables: list[dict] = []

        self.in_li = False
        self.li_buf: list[str] = []
        self.list_items: list[dict] = []

    def _active_headings(self) -> str:
        return " > ".join(self.heading_stack[k] for k in sorted(self.heading_stack))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("h2", "h3", "h4"):
            self.current_heading_tag = int(tag[1])
            self.heading_buf = []
        elif tag == "table":
            self.table_depth += 1
            if self.table_depth == 1:
                self.in_table = True
                self.current_table_rows = []
                self.current_table_headings = self._active_headings()
        elif tag == "tr" and self.table_depth == 1:
            self.in_row = True
            self.current_row = []
        elif tag in ("th", "td") and self.table_depth == 1 and self.in_row:
            self.in_cell = True
            self.cell_is_header = tag == "th"
            self.cell_buf = []
        elif tag == "li" and self.table_depth == 0:
            self.in_li = True
            self.li_buf = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("h2", "h3", "h4") and self.current_heading_tag == int(tag[1]):
            level = int(tag[1])
            heading_text = clean_wiki_cell("".join(self.heading_buf))
            heading_text = re.sub(r"\[edit\]$", "", heading_text, flags=re.IGNORECASE).strip()
            self.heading_stack[level] = heading_text
            for deeper in [k for k in self.heading_stack if k > level]:
                del self.heading_stack[deeper]
            self.current_heading_tag = None
        elif tag in ("th", "td") and self.table_depth == 1 and self.in_cell:
            self.current_row.append((self.cell_is_header, clean_wiki_cell("".join(self.cell_buf))))
            self.in_cell = False
        elif tag == "tr" and self.table_depth == 1 and self.in_row:
            if self.current_row:
                self.current_table_rows.append(self.current_row)
            self.in_row = False
        elif tag == "table":
            if self.table_depth == 1 and self.current_table_rows:
                self.tables.append(
                    {
                        "heading": self.current_table_headings,
                        "rows": self.current_table_rows,
                    }
                )
                self.in_table = False
            self.table_depth = max(0, self.table_depth - 1)
        elif tag == "li" and self.table_depth == 0 and self.in_li:
            text = clean_wiki_cell("".join(self.li_buf))
            if text:
                self.list_items.append({"heading": self._active_headings(), "text": text})
            self.in_li = False

    def handle_data(self, data: str) -> None:
        if self.current_heading_tag is not None:
            self.heading_buf.append(data)
        if self.in_cell:
            self.cell_buf.append(data)
        if self.in_li:
            self.li_buf.append(data)


def parse_tours_from_wiki_page(page_title: str, artist: str) -> list[dict]:
    """Fetch rendered HTML for a Wikipedia page and extract headlining concert tours."""
    data = wiki_api_get(
        {
            "action": "parse",
            "page": page_title,
            "prop": "text",
            "redirects": 1,
        }
    )
    html = data.get("parse", {}).get("text", {}).get("*", "")
    if not html:
        return []

    parser = WikiTourHTMLParser()
    parser.feed(html)

    tours: list[dict] = []
    seen: set[str] = set()

    # 1. Extract from structured wikitable(s)
    for table in parser.tables:
        heading_lower = table["heading"].lower()
        if any(skip in heading_lower for skip in SKIP_HEADING_TERMS):
            continue

        rows = table["rows"]
        if len(rows) < 2:
            continue

        headers = [cell[1].lower() for cell in rows[0]]
        # Skip opening-act tables even if heading didn't say "opening act"
        if any("headlining artist" in h or "headliner" in h for h in headers):
            continue

        title_col = next(
            (i for i, h in enumerate(headers) if h in ("title", "tour", "tour name", "name", "concert tour")),
            None,
        )
        date_col = next(
            (i for i, h in enumerate(headers) if "date" in h or "year" in h or "duration" in h),
            None,
        )
        album_col = next((i for i, h in enumerate(headers) if "album" in h), None)

        if title_col is None:
            continue

        # Must either be under a tour/headlining section OR have a Date/Shows/Album column
        is_tour_table = (
            any(k in heading_lower for k in ("tour", "headlining", "concert"))
            or date_col is not None
            or any("show" in h or "gross" in h or "attendance" in h for h in headers)
        )
        if not is_tour_table:
            continue

        for row in rows[1:]:
            if len(row) <= title_col:
                continue
            raw_title = row[title_col][1].strip()
            if not raw_title or raw_title.lower() in ("total", "tba", "tbd", "unknown", "—", "-"):
                continue

            row_joined = " ".join(c[1].lower() for c in row)
            if "cancelled" in row_joined or "canceled" in row_joined:
                continue

            # Strip trailing parenthetical dates from title if present
            clean_title = re.sub(r"\s*\(\d{4}(?:[–\-]\d{2,4})?\)\s*$", "", raw_title).strip()
            norm = normalize_text(clean_title)
            if not norm or norm in seen:
                continue

            date_str = row[date_col][1] if (date_col is not None and len(row) > date_col) else raw_title
            years = extract_years(date_str) or extract_years(row_joined)
            album = row[album_col][1] if (album_col is not None and len(row) > album_col) else ""

            seen.add(norm)
            tours.append(
                {
                    "name": clean_title,
                    "years": years,
                    "album": album,
                    "source": f"wikipedia:{page_title}",
                }
            )

    if tours:
        return tours

    # 2. Fallback: bulleted tour lists (common on main artist Wikipedia articles under "Tours")
    for item in parser.list_items:
        heading_lower = item["heading"].lower()
        if "tour" not in heading_lower and "headlining" not in heading_lower:
            continue
        if any(skip in heading_lower for skip in SKIP_HEADING_TERMS):
            continue

        text = item["text"]
        if any(bad in text.lower() for bad in ("cancelled", "canceled", "opening act", "supporting")):
            continue

        # Expect bullet format like "The Eras Tour (2023–2024)" or "Fearless Tour (2009–2010)"
        m = re.match(r"^([^(\n:]{3,90}?)\s*\(([^)]*\d{4}[^)]*)\)", text)
        if not m:
            continue

        tour_name = m.group(1).strip(" -–—\"'")
        years = extract_years(m.group(2))
        norm = normalize_text(tour_name)
        if not norm or norm in seen or norm == normalize_text(artist):
            continue

        seen.add(norm)
        tours.append(
            {
                "name": tour_name,
                "years": years,
                "album": "",
                "source": f"wikipedia:{page_title}",
            }
        )

    return tours


def discover_tours_from_wiki_category(artist: str) -> list[dict]:
    """Fallback: query Wikipedia Category:<Artist> concert tours."""
    search = wiki_api_get(
        {
            "action": "query",
            "list": "search",
            "srnamespace": 14,  # Category namespace
            "srsearch": f'"{artist}" "concert tours"',
            "srlimit": 5,
        }
    )
    norm_artist = normalize_text(artist)
    cat_title = None
    for hit in search.get("query", {}).get("search", []):
        title = hit.get("title", "")
        t_norm = normalize_text(title.replace("Category:", ""))
        if t_norm.startswith(norm_artist) and "concert tours" in t_norm:
            cat_title = title
            break

    if not cat_title:
        return []

    members = wiki_api_get(
        {
            "action": "query",
            "list": "categorymembers",
            "cmtitle": cat_title,
            "cmnamespace": 0,
            "cmlimit": 100,
        }
    )

    tours = []
    seen: set[str] = set()
    for item in members.get("query", {}).get("categorymembers", []):
        title = item.get("title", "")
        t_lower = title.lower()
        if t_lower.startswith("list of ") or "film" in t_lower or "soundtrack" in t_lower:
            continue
        clean_title = re.sub(r"\s*\([^)]*tour[^)]*\)$", "", title, flags=re.IGNORECASE).strip()
        norm = normalize_text(clean_title)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        tours.append(
            {
                "name": clean_title,
                "years": extract_years(title),
                "album": "",
                "source": f"wikipedia:{cat_title}",
            }
        )

    return tours


def discover_artist_tours(artist: str, wiki_url: str | None = None) -> list[dict]:
    """
    Find an artist's headlining concert tours on Wikipedia using:
      0. Direct --wiki-url (if provided)
      1. 'List of <Artist> live performances' / 'List of <Artist> concert tours'
      2. 'Category:<Artist> concert tours'
      3. Artist's main Wikipedia page ('Tours' section)
    """
    if wiki_url:
        parsed = urllib.parse.urlparse(wiki_url)
        page_title = urllib.parse.unquote(parsed.path.split("/wiki/", 1)[-1])
        return parse_tours_from_wiki_page(page_title, artist)

    # Candidate list-page titles
    direct_pages = [
        f"List of {artist} live performances",
        f"List of {artist} concert tours",
    ]
    for page in direct_pages:
        tours = parse_tours_from_wiki_page(page, artist)
        if tours:
            return tours

    # Search Wikipedia for a matching list page (handles disambiguation/diacritics)
    search = wiki_api_get(
        {
            "action": "query",
            "list": "search",
            "srsearch": f'intitle:"{artist}" (intitle:"live performances" OR intitle:"concert tours")',
            "srlimit": 5,
        }
    )
    for hit in search.get("query", {}).get("search", []):
        title = hit.get("title", "")
        if normalize_text(artist) in normalize_text(title):
            tours = parse_tours_from_wiki_page(title, artist)
            if tours:
                return tours

    # Fallback 2: Wikipedia Category:<Artist> concert tours
    cat_tours = discover_tours_from_wiki_category(artist)
    if cat_tours:
        return cat_tours

    # Fallback 3: Main artist Wikipedia article
    main_search = wiki_api_get(
        {
            "action": "query",
            "list": "search",
            "srsearch": f'"{artist}" (singer OR band OR musician OR rapper) "concert tour"',
            "srlimit": 3,
        }
    )
    for hit in main_search.get("query", {}).get("search", []):
        title = hit.get("title", "")
        tours = parse_tours_from_wiki_page(title, artist)
        if tours:
            return tours

    return []


# ---------------------------------------------------------------------------
# YouTube Concert Search, Scoring & Download
# ---------------------------------------------------------------------------


def run_ytdlp_json(args: list[str], cookies_browser: str | None = None, timeout: int = 90) -> list[dict]:
    cmd = ["yt-dlp", "--dump-json", "--no-warnings", "--ignore-errors", *args]
    if cookies_browser:
        cmd.extend(["--cookies-from-browser", cookies_browser])
    if COOKIES_FILE:
        cmd.extend(["--cookies", COOKIES_FILE])
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return []

    results = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            results.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return results


def score_concert_candidate(
    entry: dict,
    artist: str,
    tour: dict,
    min_duration: int,
    max_duration: int,
) -> tuple[float, str] | None:
    """
    Validate and score a YouTube candidate for a full concert.
    Returns (score, reason) or None if rejected.
    """
    yt_title = entry.get("title") or ""
    yt_lower = yt_title.lower()
    channel = (entry.get("channel") or entry.get("uploader") or "").lower()
    duration = entry.get("duration")

    # 1. Must be full-concert length
    if not isinstance(duration, (int, float)):
        return None
    if duration < min_duration or duration > max_duration:
        return None

    # 2. Reject non-concert content
    if any(bad in yt_lower for bad in REJECT_YT_TERMS):
        return None

    # 3. Verify artist appears in title or channel
    norm_artist = normalize_text(artist)
    combined = normalize_text(f"{yt_title} {channel}")
    artist_words = [w for w in norm_artist.split() if w not in {"the", "a", "an"}]
    if artist_words:
        artist_hits = sum(1 for w in artist_words if w in combined)
        if artist_hits / len(artist_words) < 0.7:
            return None

    # 4. Verify distinctive tour words appear in the YouTube title
    norm_yt = normalize_text(yt_title)
    tour_name = tour["name"]
    norm_tour = normalize_text(tour_name)
    tour_words = [w for w in norm_tour.split() if w not in GENERIC_TOUR_WORDS and w not in set(artist_words)]
    if not tour_words:
        tour_words = [w for w in norm_tour.split() if w not in {"the", "a", "an"}]

    if tour_words:
        tour_hits = sum(1 for w in tour_words if w in norm_yt)
        if tour_hits / len(tour_words) < 0.65:
            return None

    # 5. Score valid candidates
    score = 0.0
    tags: list[str] = []

    if norm_tour in norm_yt:
        score += 35
        tags.append("exact-tour")
    if any(k in yt_lower for k in ("full concert", "full show", "complete concert", "entire concert", "full live")):
        score += 45
        tags.append("full")
    if any(k in yt_lower for k in ("pro shot", "proshot", "pro-shot", "broadcast", "blu-ray", "bluray", "dvd")):
        score += 35
        tags.append("proshot")
    elif any(k in yt_lower for k in ("multicam", "multi-cam", "multi cam")):
        score += 25
        tags.append("multicam")
    if any(k in yt_lower for k in ("4k", "2160p", "uhd")):
        score += 20
        tags.append("4k")
    elif any(k in yt_lower for k in ("1080p", "hd", "full hd")):
        score += 12
        tags.append("hd")

    # Bonus if upload title mentions one of the tour's years
    tour_years = tour.get("years") or []
    yt_years = extract_years(yt_title)
    if tour_years and yt_years:
        if any(y in tour_years for y in yt_years):
            score += 20
            tags.append("year-match")
        elif all(abs(y - min(tour_years)) > 1 and abs(y - max(tour_years)) > 1 for y in yt_years):
            # Penalize mismatched year (e.g. a different tour)
            score -= 25

    if any(k in yt_lower for k in ("partial", "clips", "part 1", "part 2", "pt 1", "pt 2")):
        score -= 35
    if "fancam" in yt_lower or "fan cam" in yt_lower:
        score -= 5

    # Prefer longer recordings (up to 3.5h) and higher view counts
    score += min(duration / 600.0, 20.0)
    views = entry.get("view_count") or 0
    if views > 0:
        score += min(math.log10(views + 1) * 3.0, 20.0)

    return score, ",".join(tags) or "match"


def find_concert_on_youtube(
    artist: str,
    tour: dict,
    min_duration: int,
    max_duration: int,
    cookies_browser: str | None = None,
) -> tuple[dict | None, str]:
    """Run up to 2 flat YouTube searches to find the best complete concert for a tour."""
    tour_name = tour["name"]
    queries = [
        f'{artist} "{tour_name}" full concert',
        f"{artist} {tour_name} full show live",
    ]

    seen_ids: set[str] = set()
    best_entry: dict | None = None
    best_score = -10_000.0
    best_reason = ""

    for q_idx, query in enumerate(queries):
        entries = run_ytdlp_json(
            ["--flat-playlist", f"ytsearch15:{query}"],
            cookies_browser=cookies_browser,
            timeout=90,
        )
        for entry in entries:
            vid_id = entry.get("id")
            if not vid_id or vid_id in seen_ids:
                continue
            seen_ids.add(vid_id)

            scored = score_concert_candidate(entry, artist, tour, min_duration, max_duration)
            if scored is None:
                continue
            score, reason = scored
            if score > best_score:
                best_score = score
                best_entry = entry
                best_reason = reason

        # Stop after first query if we already found a strong full-concert match
        if best_entry is not None and best_score >= 70:
            break
        if q_idx == 0:
            time.sleep(1.5)

    return best_entry, best_reason


def download_concert(
    url: str,
    dest_base: Path,
    archive_file: Path,
    max_height: int = 1080,
    cookies_browser: str | None = None,
) -> Path | None:
    """
    Download and mux concert locally on SSD (avoids macOS SMB '[Errno 9] Bad file descriptor'
    on multi-GB files), then stream cleanly to the destination share and apply 99:100 / 644.

    Returns None without launching yt-dlp when the destination folder cannot be written to.
    """
    try:
        ensure_writable_ancestor(dest_base.parent, "Destination folder")
    except PermissionError as exc:
        print(f"    [ERROR] {exc} - skipping download (no point downloading if it can't be saved).")
        return None

    parent_existed = dest_base.parent.exists()
    dest_base.parent.mkdir(parents=True, exist_ok=True)
    if not parent_existed:
        apply_dir_permissions(dest_base.parent)

    fmt = (
        f"bv*[height<={max_height}][vcodec^=avc1]+ba[acodec^=mp4a]/"
        f"bv*[height<={max_height}][ext=mp4]+ba[ext=m4a]/"
        f"bv*[height<={max_height}]+ba/b"
    )

    with tempfile.TemporaryDirectory(prefix="ytdlp_concert_") as tmp_dir:
        local_base = Path(tmp_dir) / "concert"
        cmd = [
            "yt-dlp",
            "-f",
            fmt,
            "--merge-output-format",
            "mp4",
            "--embed-thumbnail",
            "--embed-chapters",
            "--add-metadata",
            "--retries",
            "10",
            "--fragment-retries",
            "10",
            "--file-access-retries",
            "5",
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
            candidate = local_base.with_suffix(ext)
            if candidate.exists():
                local_file = candidate
                break

        if local_file is None:
            return None

        final_dest = Path(f"{dest_base}{local_file.suffix}")
        remote_tmp = Path(f"{dest_base}{local_file.suffix}.tmp")
        size_gb = local_file.stat().st_size / (1024**3)
        print(f"    -> Transferring {size_gb:.2f} GiB to {final_dest}...")

        # Re-verify the destination directory just before writing (shares can go read-only,
        # unmount, or drop mid-run). Skip the transfer rather than failing to save.
        ok, perm_exc = probe_write_dir(final_dest.parent, token=".save_test")
        if not ok:
            print(f"    [ERROR] Cannot write to destination folder {final_dest.parent} ({perm_exc}) - skipping save.")
            return None

        try:
            # Stream in 4 MiB chunks (avoids macOS fcopyfile/copy2 SMB quirks)
            with open(local_file, "rb") as src, open(remote_tmp, "wb") as dst:
                shutil.copyfileobj(src, dst, length=4 * 1024 * 1024)
            remote_tmp.replace(final_dest)
        except OSError as exc:
            print(f"    [ERROR] Transfer failed for {final_dest.name}: {exc}")
            remote_tmp.unlink(missing_ok=True)
            return None

    apply_video_permissions(final_dest)
    return final_dest


# ---------------------------------------------------------------------------
# Local Library & Existing Concert Detection
# ---------------------------------------------------------------------------


def collect_artists(music_dir: Path | None, artist_arg: str | None) -> list[tuple[str, Path | None]]:
    """
    Return [(artist_name, artist_folder_or_None), ...].
    If --music-dir is given, reads Lidarr's top-level artist directories directly (instant).
    """
    if music_dir and music_dir.exists():
        found = []
        for child in sorted(music_dir.iterdir(), key=lambda p: p.name.lower()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            if child.name.lower() in {"various artists", "various", "soundtracks"}:
                continue
            if artist_arg and artist_arg.lower() not in child.name.lower():
                continue
            found.append((child.name, child))
        if found:
            return found

    if artist_arg:
        return [(artist_arg, None)]

    return []


def pick_inline_album_dir(artist_dir: Path, tour: dict) -> Path | None:
    """
    Plex requires inline artist videos to sit in a directory containing at least one audio track.
    Prefer an album folder matching the tour's associated album or start year; fallback to first album dir.
    """
    album_dirs: list[Path] = []
    for root, _, files in os.walk(artist_dir):
        if any(Path(f).suffix.lower() in AUDIO_EXTS for f in files):
            album_dirs.append(Path(root))

    if not album_dirs:
        return None

    tour_album = normalize_text(tour.get("album") or "")
    tour_years = {str(y) for y in (tour.get("years") or [])}

    def score_dir(d: Path) -> tuple[int, str]:
        d_norm = normalize_text(d.name)
        s = 0
        if tour_album and tour_album != "various" and tour_album in d_norm:
            s -= 10
        if any(y in d.name for y in tour_years):
            s -= 3
        return (s, d.name.lower())

    return sorted(album_dirs, key=score_dir)[0]


def existing_concert_path(
    dest_base: Path,
    artist_name: str,
    tour_name: str,
    search_dirs: list[Path],
) -> Path | None:
    """Skip if a concert file for this tour already exists in target or searched folders."""
    for ext in VIDEO_EXTS:
        cand = dest_base.with_suffix(ext)
        if cand.exists():
            return cand

    norm_tour = normalize_text(tour_name)
    norm_artist = normalize_text(artist_name)
    for d in search_dirs:
        if not d or not d.exists():
            continue
        for root, _, files in os.walk(d):
            for fname in files:
                fpath = Path(root) / fname
                if fpath.suffix.lower() not in VIDEO_EXTS:
                    continue
                if "-concert" not in fpath.stem.lower():
                    continue
                stem_norm = normalize_text(fpath.stem.replace("-concert", ""))
                if norm_tour and norm_tour in stem_norm:
                    if norm_artist in normalize_text(str(fpath)):
                        return fpath
    return None


def fmt_duration(seconds: int | float | None) -> str:
    if not seconds:
        return "?"
    secs = int(seconds)
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m{s:02d}s" if h else f"{m}m{s:02d}s"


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
        description="Fetch Wikipedia tour lists and download one full concert per tour from YouTube for Plex."
    )
    parser.add_argument("--music-dir", help="Lidarr/Plex music root folder (reads top-level artist folders)")
    parser.add_argument("--output-dir", help="Plex Global Music Videos folder (required unless --inline)")
    parser.add_argument("--artist", help="Single artist name (or substring filter when used with --music-dir)")
    parser.add_argument("--wiki-url", help="Direct Wikipedia URL for a single artist's tours/live performances")
    parser.add_argument(
        "--inline",
        action="store_true",
        help="Save concert into an album folder inside --music-dir instead of --output-dir",
    )
    parser.add_argument("--min-minutes", type=int, default=45, help="Minimum concert length in minutes (default: 45)")
    parser.add_argument("--max-minutes", type=int, default=300, help="Maximum concert length in minutes (default: 300)")
    parser.add_argument("--max-height", type=int, default=1080, help="Max video resolution height (default: 1080)")
    parser.add_argument("--limit", type=int, default=0, help="Max concerts to download this run (0 = unlimited)")
    parser.add_argument("--refresh-cache", action="store_true", help="Re-fetch tour lists from Wikipedia")
    parser.add_argument("--dry-run", action="store_true", help="Discover tours and show YouTube matches without downloading")
    parser.add_argument(
        "--cookies",
        choices=["chrome", "safari", "firefox", "brave", "edge"],
        help="Browser to pull YouTube cookies from",
    )
    parser.add_argument(
        "--cookies-file",
        help="Netscape-format cookies.txt for yt-dlp (typical in Docker where no browser exists)",
    )
    parser.add_argument("--min-sleep", type=float, default=3.0, help="Min seconds between YouTube requests")
    parser.add_argument("--max-sleep", type=float, default=6.0, help="Max seconds between YouTube requests")
    args = parser.parse_args()

    global COOKIES_FILE
    if args.cookies_file:
        COOKIES_FILE = args.cookies_file

    if not args.music_dir and not args.artist:
        parser.error("Provide --music-dir, --artist, or both.")
    if args.inline and not args.music_dir:
        parser.error("--inline requires --music-dir.")
    if not args.inline and not args.output_dir:
        parser.error("--output-dir is required unless --inline is set.")
    if args.wiki_url and not args.artist:
        parser.error("--wiki-url requires --artist.")

    music_dir = Path(args.music_dir).expanduser().resolve() if args.music_dir else None
    output_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else None

    if output_dir:
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"[FAIL] Cannot create/open output folder {output_dir}: {exc}")
            sys.exit(1)
        meta_dir = output_dir
    else:
        assert music_dir is not None
        meta_dir = music_dir / ".vevo_cache"
        try:
            meta_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"[FAIL] Cannot create/open metadata folder {meta_dir} ({exc}).")
            print("       Music folder is not writable - concerts could not be saved there.")
            sys.exit(1)

    # Verify output folder permissions before starting. No point fetching tours and
    # downloading multi-GB concerts if they can't be saved.
    if output_dir:
        verify_folder_permissions("Global Music Videos folder", output_dir)
    if music_dir:
        verify_folder_permissions("Music library", music_dir)

    cache_file = meta_dir / ".concert_tours_cache.json"
    archive_file = meta_dir / ".ytdlp_concerts_archive.txt"
    tour_cache = load_json(cache_file)

    artists = collect_artists(music_dir, args.artist)
    if not artists:
        print("No matching artists found.")
        sys.exit(1)

    min_dur = args.min_minutes * 60
    max_dur = args.max_minutes * 60

    stats = {"tours_found": 0, "skipped_exists": 0, "matched": 0, "downloaded": 0, "not_found": 0, "failed": 0}

    for idx, (artist_name, artist_dir) in enumerate(artists, 1):
        norm_artist = normalize_text(artist_name)
        print(f"\n[{idx}/{len(artists)}] {artist_name}")

        cached = tour_cache.get(norm_artist)
        if cached and not args.refresh_cache and not args.wiki_url:
            tours = cached.get("tours", [])
            print(f"  Using cached Wikipedia tour list ({len(tours)} tour(s)).")
        else:
            print("  Fetching headlining tours from Wikipedia...")
            tours = discover_artist_tours(artist_name, wiki_url=args.wiki_url)
            tour_cache[norm_artist] = {
                "artist": artist_name,
                "tours": tours,
                "fetched_at": int(time.time()),
            }
            save_json(cache_file, tour_cache)
            print(f"  Found {len(tours)} tour(s) on Wikipedia.")
            time.sleep(0.5)

        if not tours:
            print("  -> No tours found on Wikipedia.")
            continue

        stats["tours_found"] += len(tours)
        safe_artist = sanitize_filename(artist_name)

        for tour in tours:
            tour_name = tour["name"]
            year_span = format_year_span(tour.get("years") or [])
            display_name = f"{tour_name} ({year_span})" if year_span else tour_name
            file_stem = f"{sanitize_filename(display_name)}-concert"

            if args.inline:
                if not artist_dir:
                    print(f"  [SKIP] No local artist folder for inline storage: {artist_name}")
                    continue
                album_dir = pick_inline_album_dir(artist_dir, tour)
                if not album_dir:
                    print(f"  [SKIP] No album folder with audio tracks found under: {artist_dir}")
                    continue
                dest_base = album_dir / file_stem
            else:
                assert output_dir is not None
                dest_base = output_dir / safe_artist / file_stem

            search_dirs = [p for p in (output_dir / safe_artist if output_dir else None, artist_dir) if p]
            already = existing_concert_path(dest_base, artist_name, tour_name, search_dirs)
            if already is not None:
                stats["skipped_exists"] += 1
                print(f"  [SKIP] {display_name} -> already exists: {already.name}")
                continue

            if args.limit and stats["downloaded"] >= args.limit:
                print(f"\nReached --limit {args.limit}. Stopping.")
                _print_summary(stats, dry_run=args.dry_run)
                return

            print(f"  Searching YouTube: {display_name}")
            match, reason = find_concert_on_youtube(
                artist_name,
                tour,
                min_duration=min_dur,
                max_duration=max_dur,
                cookies_browser=args.cookies,
            )

            if not match:
                stats["not_found"] += 1
                print(f"    -> No complete concert ({args.min_minutes}-{args.max_minutes} min) found.")
            else:
                stats["matched"] += 1
                url = match.get("url") or f"https://www.youtube.com/watch?v={match.get('id')}"
                dur_str = fmt_duration(match.get("duration"))
                views = match.get("view_count") or 0
                print(f"    -> MATCH [{reason}] ({dur_str}, {views:,} views): {match.get('title')}")
                print(f"       URL   : {url}")
                print(f"       Target: {dest_base.with_suffix('.mp4')}")

                if not args.dry_run:
                    saved = download_concert(
                        url,
                        dest_base,
                        archive_file,
                        max_height=args.max_height,
                        cookies_browser=args.cookies,
                    )
                    if saved is not None:
                        stats["downloaded"] += 1
                    else:
                        stats["failed"] += 1

            time.sleep(random.uniform(args.min_sleep, args.max_sleep))

    _print_summary(stats, dry_run=args.dry_run)


def _print_summary(stats: dict, dry_run: bool = False) -> None:
    prefix = "[DRY RUN] " if dry_run else ""
    print(f"\n--- {prefix}Summary ---")
    print(f"Tours discovered (Wiki) : {stats['tours_found']}")
    print(f"Skipped (already exists): {stats['skipped_exists']}")
    print(f"Concerts matched (YT)   : {stats['matched']}")
    print(f"Concerts downloaded     : {stats['downloaded']}")
    print(f"Not found on YouTube    : {stats['not_found']}")
    print(f"Downloads failed        : {stats['failed']}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted. Wikipedia tour cache was saved.")
        sys.exit(0)
