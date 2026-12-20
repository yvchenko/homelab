# /// script
# requires-python = ">=3.10"
# dependencies = ["mutagen"]
# ///
"""Archive a podcast's full episode history for Pinepods' local-media library.

For podcasts whose publisher trimmed the public RSS feed but whose audio
files still exist. Two sources for the old episode list:

  --rss FILE|URL   an old copy of the feed, e.g. a Wayback Machine capture
                   (https://web.archive.org/web/<timestamp>id_/<feed url>)
  --id ID          the Listen Notes API (needs LISTEN_API_KEY)

Writes one folder per podcast:

    <out>/<Podcast Title>/
        cover.jpg
        episodes.json                  # episode metadata, for reference
        001 - 2021-08-26 - <title>.mp3
        ...

Each file gets title / album / artist / date / track tags so Pinepods (which
reads metadata from tags) shows them in the right order, plus the episode
description (ID3 COMM + TDES, converted from HTML to plain text) and the
podcast cover as embedded art. Re-running skips files that are already
complete, so it is safe to resume; add --retag to rewrite the tags on files
already downloaded without fetching them again.

Tracking-redirect prefixes in enclosure URLs (chtbl.com, podtrac, pdst.fm,
...) are stripped, since some of those services no longer exist.

Usage:
    uv run listennotes_archive.py --rss feed.xml --match '^Episode \\d+:' --dry-run
    uv run listennotes_archive.py --rss feed.xml --match '^Episode \\d+:' --out /mnt/media/podcasts-local

    export LISTEN_API_KEY=...
    uv run listennotes_archive.py --search "bad blood final chapter"
    uv run listennotes_archive.py --id <podcast id> --out /mnt/media/podcasts-local
"""

import argparse
import gzip
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import mutagen
from mutagen.id3 import (APIC, COMM, ID3, PCST, TALB, TCON, TDES, TDRC, TIT2, TPE1,
                         TRCK, ID3NoHeaderError)
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover

API = "https://listen-api.listennotes.com/api/v2"
UA = "podcast-archiver/1.0"
ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"

# Analytics redirect prefixes: <prefix><real host/path>. Applied repeatedly,
# since feeds sometimes chain several.
TRACKING_PREFIXES = [
    r"chtbl\.com/track/[^/]+/",
    r"chrt\.fm/track/[^/]+/",
    r"(?:dts\.|www\.)?podtrac\.com/pts/redirect\.(?:mp3|m4a)/",
    r"pdst\.fm/e/",
    r"op3\.dev/e/(?:[^/]+/)?",
    r"pfx\.vpixl\.com/[^/]+/",
    r"arttrk\.com/p/[^/]+/",
]
_TRACKING_RE = re.compile(r"^https?://(?:" + "|".join(TRACKING_PREFIXES) + r")(?:https?://)?")


def strip_tracking(url: str) -> str:
    while (new := _TRACKING_RE.sub("https://", url, count=1)) != url:
        url = new
    return url


# ---------------------------------------------------------------- sources

def api_get(path: str, key: str, **params) -> dict:
    query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    req = urllib.request.Request(
        f"{API}{path}?{query}", headers={"X-ListenAPI-Key": key, "User-Agent": UA}
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def search(key: str, q: str) -> None:
    data = api_get("/search", key, q=q, type="podcast")
    for r in data.get("results", []):
        print(f"{r['id']}  {r.get('title_original')}  —  {r.get('publisher_original')}"
              f"  ({r.get('total_episodes')} episodes)")


def from_api(key: str, pid: str) -> tuple[dict, list[dict]]:
    podcast, episodes, next_date = None, [], None
    while True:
        page = api_get(f"/podcasts/{pid}", key, sort="oldest_first",
                       next_episode_pub_date=next_date)
        podcast = podcast or page
        episodes += page.get("episodes", [])
        next_date = page.get("next_episode_pub_date")
        if not page.get("episodes") or not next_date or len(episodes) >= page.get("total_episodes", 0):
            break
        time.sleep(1)
    meta = {"title": podcast["title"], "publisher": podcast.get("publisher", ""),
            "image": podcast.get("image")}
    eps = [{"title": e["title"], "pub_date_ms": e["pub_date_ms"], "audio": e["audio"],
            "description": e.get("description", "")} for e in episodes]
    return meta, eps


def from_rss(source: str) -> tuple[dict, list[dict]]:
    if re.match(r"https?://", source):
        req = urllib.request.Request(source, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
    else:
        raw = Path(source).read_bytes()
    if raw[:2] == b"\x1f\x8b":  # some archived captures are stored gzipped
        raw = gzip.decompress(raw)

    channel = ET.fromstring(raw).find("channel")
    if channel is None:
        sys.exit("No <channel> in that feed — is it really RSS?")

    image = None
    if (el := channel.find(f"{ITUNES}image")) is not None:
        image = el.get("href")
    elif (el := channel.find("image/url")) is not None:
        image = el.text
    meta = {
        "title": (channel.findtext("title") or "untitled").strip(),
        "publisher": (channel.findtext(f"{ITUNES}author") or "").strip(),
        "image": image,
    }

    eps = []
    for item in channel.findall("item"):
        enc = item.find("enclosure")
        if enc is None or not enc.get("url"):
            continue
        pub = item.findtext("pubDate")
        when = parsedate_to_datetime(pub) if pub else datetime.fromtimestamp(0, timezone.utc)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        eps.append({
            "title": (item.findtext("title") or "untitled").strip(),
            "pub_date_ms": int(when.timestamp() * 1000),
            "audio": strip_tracking(enc.get("url")),
            "description": item.findtext("description") or "",
        })
    eps.sort(key=lambda e: e["pub_date_ms"])
    return meta, eps


# ---------------------------------------------------------------- output

def safe_name(s: str, limit: int = 120) -> str:
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", s).strip().rstrip(".")
    return re.sub(r"\s+", " ", s)[:limit] or "untitled"


def download(url: str, stem: str) -> Path:
    """Download to <stem>.<ext>, extension taken from the final redirected URL."""
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as resp:
        ext = Path(urllib.parse.urlparse(resp.geturl()).path).suffix.lower()
        if ext not in {".mp3", ".m4a", ".aac", ".ogg", ".opus"}:
            ext = ".m4a" if "mp4" in resp.headers.get("Content-Type", "") else ".mp3"
        dest = Path(stem + ext)
        part = Path(stem + ext + ".part")
        with open(part, "wb") as f:
            while chunk := resp.read(1 << 16):
                f.write(chunk)
    part.rename(dest)
    return dest


def html_to_text(s: str) -> str:
    """Feed descriptions are HTML; tags want plain text."""
    s = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</div>", "\n", s)
    s = re.sub(r"(?i)<li[^>]*>", "• ", s)
    s = html.unescape(re.sub(r"<[^>]+>", "", s))
    s = re.sub(r"[ \t]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n\n", s).strip()


def image_mime(data: bytes) -> str:
    return "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"


def tag(path: Path, *, title: str, album: str, artist: str, date: str, track: int,
        total: int, description: str = "", cover: bytes | None = None):
    """Write title/album/artist/date/track/genre, plus description and embedded
    cover art. Replaces existing values, so it is safe to run repeatedly."""
    desc = html_to_text(description)
    audio = mutagen.File(path)
    if audio is None:
        print(f"    ! unrecognised audio format, left untagged: {path.name}")
        return

    if isinstance(audio, MP3):
        try:
            t = ID3(path)
        except ID3NoHeaderError:
            t = ID3()
        t.add(TIT2(encoding=3, text=title))
        t.add(TALB(encoding=3, text=album))
        t.add(TPE1(encoding=3, text=artist))
        t.add(TDRC(encoding=3, text=date))
        t.add(TRCK(encoding=3, text=f"{track}/{total}"))
        t.add(TCON(encoding=3, text="Podcast"))
        t.add(PCST(value=1))  # iTunes "this is a podcast episode" flag
        if desc:
            t.delall("COMM")
            t.add(COMM(encoding=3, lang="eng", desc="", text=desc))
            t.add(TDES(encoding=3, text=desc))
        if cover:
            t.delall("APIC")
            t.add(APIC(encoding=3, mime=image_mime(cover), type=3, desc="Cover", data=cover))
        t.save(path)

    elif isinstance(audio, MP4):
        audio["\xa9nam"] = [title]
        audio["\xa9alb"] = [album]
        audio["\xa9ART"] = [artist]
        audio["\xa9day"] = [date]
        audio["trkn"] = [(track, total)]
        audio["\xa9gen"] = ["Podcast"]
        if desc:
            audio["desc"] = [desc]
            audio["\xa9cmt"] = [desc]
        if cover:
            fmt = MP4Cover.FORMAT_PNG if image_mime(cover) == "image/png" else MP4Cover.FORMAT_JPEG
            audio["covr"] = [MP4Cover(cover, imageformat=fmt)]
        audio.save()

    else:  # ogg/opus etc.: basic text tags only
        audio = mutagen.File(path, easy=True)
        if audio.tags is None:
            audio.add_tags()
        audio["title"] = title
        audio["album"] = album
        audio["artist"] = artist
        audio["date"] = date
        audio["tracknumber"] = f"{track}/{total}"
        audio["genre"] = "Podcast"
        audio.save()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--rss", metavar="FILE|URL", help="old copy of the RSS feed")
    g.add_argument("--search", metavar="QUERY", help="find a podcast's Listen Notes id")
    g.add_argument("--id", help="Listen Notes podcast id (32 hex chars)")
    ap.add_argument("--match", metavar="REGEX",
                    help="only keep episodes whose title matches (case-insensitive)")
    ap.add_argument("--out", type=Path, default=Path("."), help="library root (default: cwd)")
    ap.add_argument("--dry-run", action="store_true", help="list episodes, download nothing")
    ap.add_argument("--retag", action="store_true",
                    help="rewrite tags (incl. cover + description) on files already downloaded")
    args = ap.parse_args()

    if args.rss:
        podcast, episodes = from_rss(args.rss)
    else:
        key = os.environ.get("LISTEN_API_KEY")
        if not key:
            sys.exit("Set LISTEN_API_KEY in the environment.")
        if args.search:
            search(key, args.search)
            return 0
        podcast, episodes = from_api(key, args.id)

    if args.match:
        rx = re.compile(args.match, re.IGNORECASE)
        episodes = [e for e in episodes if rx.search(e["title"])]

    album, artist = podcast["title"], podcast["publisher"]
    folder = args.out / safe_name(album)
    total = len(episodes)
    print(f"{album} — {artist}: {total} episodes -> {folder}")

    if args.dry_run:
        for i, ep in enumerate(episodes, 1):
            d = datetime.fromtimestamp(ep["pub_date_ms"] / 1000, timezone.utc).date()
            print(f"  {i:03d}  {d}  {ep['title']}\n         {ep['audio']}")
        return 0

    folder.mkdir(parents=True, exist_ok=True)
    (folder / "episodes.json").write_text(json.dumps(episodes, indent=2, ensure_ascii=False))

    cover = folder / "cover.jpg"
    if not cover.exists() and podcast.get("image"):
        try:
            req = urllib.request.Request(podcast["image"], headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as resp:
                cover.write_bytes(resp.read())
        except Exception as e:
            print(f"  ! cover download failed ({e}), continuing without it")
    cover_bytes = cover.read_bytes() if cover.exists() else None

    failed = []
    for i, ep in enumerate(episodes, 1):
        date = datetime.fromtimestamp(ep["pub_date_ms"] / 1000, timezone.utc).date().isoformat()
        stem = str(folder / f"{i:03d} - {date} - {safe_name(ep['title'])}")
        tags = dict(title=ep["title"], album=album, artist=artist, date=date, track=i,
                    total=total, description=ep.get("description", ""), cover=cover_bytes)
        existing = [p for p in folder.glob(f"{i:03d} - *")
                    if not p.name.endswith(".part") and p.name != "episodes.json"]
        try:
            if existing:
                if args.retag:
                    print(f"  {i:03d} retagging {existing[0].name}")
                    tag(existing[0], **tags)
                else:
                    print(f"  {i:03d} already present, skipping")
                continue
            print(f"  {i:03d} {ep['title']}")
            path = download(ep["audio"], stem)
            tag(path, **tags)
        except Exception as e:  # keep going; report at the end
            print(f"    ! failed: {e}")
            failed.append((i, ep["title"]))
            continue
        time.sleep(1)

    if failed:
        print(f"\n{len(failed)} failed (re-run to retry):")
        for i, t in failed:
            print(f"  {i:03d} {t}")
        return 1
    print("\nDone.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
