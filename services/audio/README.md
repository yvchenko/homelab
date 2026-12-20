# audio

Self-hosted audiobook library with client-side caching for offline listening,
plus a podcast manager.

## Stack

| Service        | Image                                   | Notes                                       |
| -------------- | ---------------------------------------- | -------------------------------------------- |
| audiobookshelf | `ghcr.io/advplyr/audiobookshelf:latest`  | Single instance, nat-server only (`disk: nat-media`) |
| pinepods       | `madeofpendletonwool/pinepods:latest` + `postgres:18-alpine` + `valkey/valkey:8-alpine` sidecars | Podcasts. Single instance, nat-server only (`disk: nat-media`) |

Both run as k8s Deployments in the `audio` namespace. `hostPort: 13378` (Audiobookshelf) and `hostPort: 8040` (Pinepods) expose the WebUIs directly on the node's Tailscale IP — no ingress/reverse-proxy involved.

Pinepods' Postgres and Valkey are sidecars in the same pod, both bound to
localhost only (same pattern as Nextcloud in `media-sync/`), so the app
reaches them at `127.0.0.1`. Valkey is a pure cache with persistence off — no
volume.

## Paths

| Path                          | Purpose                            |
| ----------------------------- | ----------------------------------- |
| `/opt/appdata/audiobookshelf` | Config + metadata (runtime state), mounted via `hostPath` |
| `/mnt/media/audiobooks`       | Library root, mounted via `hostPath` |
| `/opt/appdata/pinepods/db`      | Pinepods Postgres sidecar data |
| `/opt/appdata/pinepods/backups` | Pinepods backup exports |
| `/mnt/media/podcasts`           | Downloaded episodes. `type: Directory` — pod fails to start if missing instead of kubelet fabricating an empty `root:root` dir |
| `/mnt/media/podcasts-local`     | Archived podcasts whose public feed was trimmed (see below). Mounted at `/opt/pinepods/local-media`, `type: Directory`. Must be writable: Pinepods stores local-podcast artwork (scanned and uploaded) in `_artwork/` inside it — read-only silently leaves every local podcast without a cover |

Note: Audiobookshelf does **not** attach to `media_download` — that network reference existed in the original Compose file but was never actually load-bearing (Audiobookshelf itself has no Prowlarr/qBittorrent integration), so it was dropped entirely in the k8s manifest.

## Secrets

```bash
sudo k3s kubectl create secret generic pinepods-db-credentials \
  --namespace audio \
  --from-literal=POSTGRES_PASSWORD='...'
```

Read by both the Postgres sidecar (`POSTGRES_PASSWORD`) and the app (mapped to `DB_PASSWORD`), so there's only one value to keep in sync.

## First run

```bash
chown -R 1000:1000 /opt/appdata/audiobookshelf /mnt/media/audiobooks
sudo k3s kubectl create namespace audio
sudo k3s kubectl apply -f services/audio/audiobookshelf/manifest.yaml
sudo k3s kubectl get pods -n audio -o wide
```

Pinepods:

```bash
sudo mkdir -p /opt/appdata/pinepods/db /opt/appdata/pinepods/backups /mnt/media/podcasts /mnt/media/podcasts-local
sudo chown -R 1000:1000 /opt/appdata/pinepods /mnt/media/podcasts /mnt/media/podcasts-local
# ...create pinepods-db-credentials from above...
sudo k3s kubectl apply -f services/audio/pinepods/manifest.yaml
sudo k3s kubectl get pods -n audio -o wide
```

## Post-startup

Audiobookshelf:

1. Create an admin account on first login.
2. Add a library, pointing it to `/audiobooks`.

Pinepods:

1. Open `http://nat-server.salmon-halfmoon.ts.net:8040` and create the admin account in the first-run screen.
2. Clients (Pinepods' own Android/iOS apps, or any gpodder-sync client) connect to the same URL.

### Archiving trimmed feeds

Some publishers cut old episodes out of the public RSS feed while the audio
files stay online (e.g. *Bad Blood: The Final Chapter* — the live feed has 3
items, the show has 7 episodes). `pinepods/listennotes_archive.py` takes an
old episode list, downloads each episode, tags it
(title/album/artist/date/track) and writes it to a per-podcast folder under
`/mnt/media/podcasts-local`, which Pinepods reads as a local podcast.

Two sources for the old list:

- **A Wayback Machine copy of the feed** (`--rss`) — no account needed. List
  captures with
  `curl -s "http://web.archive.org/cdx/search/cdx?url=<feed url>&filter=statuscode:200&collapse=digest&fl=timestamp,length"`
  and save one with `curl -o feed.xml "https://web.archive.org/web/<timestamp>id_/<feed url>"`.
- **The Listen Notes API** (`--search` / `--id`) — needs a `LISTEN_API_KEY`,
  which Listen Notes only grants after an application.

Old feeds often route audio through tracking redirects (`chtbl.com`, podtrac,
...) — Chartable is gone, so the script strips those prefixes and downloads
from the real host. `--match` filters by title to skip trailers, promos for
other shows, etc. Run on nat-server as the `1000` user so files land with the
right owner; it skips finished episodes, so re-running resumes.

```bash
curl -o /tmp/badblood.xml "https://web.archive.org/web/20230528104909id_/https://feeds.megaphone.fm/badblood"
uv run services/audio/pinepods/listennotes_archive.py --rss /tmp/badblood.xml --match '^Episode \d+:' --dry-run
uv run services/audio/pinepods/listennotes_archive.py --rss /tmp/badblood.xml --match '^Episode \d+:' --out /mnt/media/podcasts-local
```

Then add it in Pinepods as a local podcast pointing at its folder, and use the
rescan option when new files are added. Download only for personal listening;
don't re-share archived episodes.

## Client apps

| Platform | Recommended app               |
| -------- | ----------------------------- |
| Android  | Audiobookshelf (official app) |
| iOS      | ShelfPlayer                   |

### Connecting

1. Install the client app for your platform.
2. Add a new server.
3. Enter the server URL:

   ```
   http://nat-server.salmon-halfmoon.ts.net:13378
   ```
4. Log in with your Audiobookshelf username and password.
5. Download books for offline playback if desired. Listening progress, bookmarks, and playback position will sync automatically across devices whenever they reconnect to the server.

## Acquisition

Prowlarr (`media-download/`) handles indexer search; qBittorrent handles the grab. Both run as their own k8s workloads (DaemonSets in the `media-download` namespace) — no dependency ordering needed at the manifest level for this service, since Audiobookshelf itself doesn't talk to either directly.

* **qBittorrent category** — tag audiobook downloads (manual or automated) with a dedicated `audiobooks` category in qBittorrent, save path pointed at `/mnt/media/audiobooks` staging. Keeps them out of the general/arr-stack download flow and easy to filter, same reasoning as the readable-media categories on kostyan-server.

## Known gotchas

* Single-node reads local storage only — no remote/cross-node library serving, same limitation as Jellyfin.
