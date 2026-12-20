# /// script
# requires-python = ">=3.10"
# dependencies = ["mutagen"]
# ///
"""Archive a podcast's full episode history via the Listen Notes API.

For podcasts whose publisher trimmed the public RSS feed but whose audio
files still exist: Listen Notes remembers every episode it ever indexed, and
its `audio` links redirect to the original files.

Writes one folder per podcast, laid out for Pinepods' local-media library:

    <out>/<Podcast Title>/
        cover.jpg
        episodes.json                  # raw API metadata, for reference
        001 - 2021-07-08 - <title>.mp3
        ...

Each file gets title / album / artist / date / track tags so Pinepods (which
reads metadata from tags) shows them in the right order. Re-running skips
files that are already complete, so it is safe to resume.

Usage:
    export LISTEN_API_KEY=...
    uv run listennotes_archive.py --search "bad blood final chapter"
    uv run listennotes_archive.py --id <podcast id> --out /mnt/media/podcasts-local
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import mutagen

API = "https://listen-api.listennotes.com/api/v2"
UA = "podcast-archiver/1.0"


def api_get(path: str, key: str, **params) -> dict:
    query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    req = urllib.request.Request(
        f"{API}{path}?{query}", headers={"X-ListenAPI-Key": key, "User-Agent": UA}
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def safe_name(s: str, limit: int = 120) -> str:
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", s).strip().rstrip(".")
    return re.sub(r"\s+", " ", s)[:limit] or "untitled"


def search(key: str, q: str) -> None:
    data = api_get("/search", key, q=q, type="podcast")
    for r in data.get("results", []):
        print(f"{r['id']}  {r.get('title_original')}  —  {r.get('publisher_original')}"
              f"  ({r.get('total_episodes')} episodes)")


def fetch_all(key: str, pid: str) -> tuple[dict, list[dict]]:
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
    return podcast, episodes


def download(url: str, dest_stem: Path) -> Path:
    """Download to <stem>.<ext>, extension taken from the final redirected URL."""
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as resp:
        ext = Path(urllib.parse.urlparse(resp.geturl()).path).suffix.lower()
        if ext not in {".mp3", ".m4a", ".aac", ".ogg", ".opus"}:
            ext = ".m4a" if "mp4" in resp.headers.get("Content-Type", "") else ".mp3"
        dest = dest_stem.with_suffix(ext)
        part = dest.with_suffix(ext + ".part")
        with open(part, "wb") as f:
            while chunk := resp.read(1 << 16):
                f.write(chunk)
    part.rename(dest)
    return dest


def tag(path: Path, *, title: str, album: str, artist: str, date: str, track: int, total: int):
    audio = mutagen.File(path, easy=True)
    if audio is None:
        print(f"    ! unrecognised audio format, left untagged: {path.name}")
        return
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
    g.add_argument("--search", metavar="QUERY", help="find a podcast's Listen Notes id")
    g.add_argument("--id", help="Listen Notes podcast id (32 hex chars)")
    ap.add_argument("--out", type=Path, default=Path("."), help="library root (default: cwd)")
    ap.add_argument("--dry-run", action="store_true", help="list episodes, download nothing")
    args = ap.parse_args()

    key = os.environ.get("LISTEN_API_KEY")
    if not key:
        sys.exit("Set LISTEN_API_KEY in the environment.")

    if args.search:
        search(key, args.search)
        return 0

    podcast, episodes = fetch_all(key, args.id)
    album = podcast["title"]
    artist = podcast.get("publisher", "")
    folder = args.out / safe_name(album)
    total = len(episodes)
    print(f"{album} — {artist}: {total} episodes -> {folder}")

    if args.dry_run:
        for i, ep in enumerate(episodes, 1):
            d = datetime.fromtimestamp(ep["pub_date_ms"] / 1000, timezone.utc).date()
            print(f"  {i:03d}  {d}  {ep['title']}")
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

    failed = []
    for i, ep in enumerate(episodes, 1):
        date = datetime.fromtimestamp(ep["pub_date_ms"] / 1000, timezone.utc).date().isoformat()
        stem = folder / f"{i:03d} - {date} - {safe_name(ep['title'])}"
        existing = [p for p in folder.glob(f"{i:03d} - *") if not p.name.endswith(".part")]
        if existing:
            print(f"  {i:03d} already present, skipping")
            continue
        print(f"  {i:03d} {ep['title']}")
        try:
            path = download(ep["audio"], stem)
            tag(path, title=ep["title"], album=album, artist=artist,
                date=date, track=i, total=total)
        except Exception as e:  # keep going; report at the end
            print(f"    ! failed: {e}")
            failed.append((i, ep["title"]))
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
