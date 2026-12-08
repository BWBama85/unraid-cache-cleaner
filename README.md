# Unraid Cache Cleaner

`unraid-cache-cleaner` is a container-first storage-maintenance service for Unraid and other Linux hosts. It can:

- remove files left behind after a torrent is removed from qBittorrent;
- extract RAR releases in the download path so Radarr or Sonarr can import them;
- find and rank duplicate movie and TV files reported by Plex;
- confirm duplicate content with optional partial or full hashing;
- annotate copies with Radarr/Sonarr tracking state; and
- serve the duplicate report in a web UI, with an optional, audited reclaim workflow.

The cleanup, extraction, reporting, and web features are independent. You can run only the qBittorrent cleaner, only the Plex report, or combine them in one container. Destructive features are disabled or dry-run-only by default.

Although the packaged image is designed for Unraid, the CLI also works on compatible Linux/Docker hosts and from a Python 3.9+ environment. The Python runtime has no third-party dependencies; the image also includes `unar`/`lsar` for the optional extraction feature.

## At a Glance

| Capability | How to run it | Default behavior | Can change watched/media files? |
| --- | --- | --- | --- |
| qBittorrent orphan cleanup | `service` or `scan` | `DRY_RUN=true` | Only with `DRY_RUN=false` |
| RAR extraction | cleanup cycle or `extract` | `EXTRACT_ENABLED=false` | Only when enabled and `DRY_RUN=false` |
| Plex duplicate report | `plex-duplicates` | Read-only toward Plex/media; writes its report/cache under `/config` | No |
| Content-hash confirmation | `HASH_MODE=partial` or `full` with `plex-duplicates`; needs the media mounted (read-only is enough) and `WEB_MEDIA_PATH_MAP` | `HASH_MODE=off` | No (reads media only) |
| Radarr/Sonarr association | `RADARR_URL`/`RADARR_API_KEY` and/or `SONARR_URL`/`SONARR_API_KEY` with `plex-duplicates` | Off until credentials are set | No |
| Browser report regeneration | Web UI with `WEB_ENABLE_ACTIONS=true`, `WEB_ACTION_TOKEN`, and `PLEX_URL`/`PLEX_TOKEN` in the web process; present the token or an unlocked session | Off with actions | No (reads media without modifying it; writes the report, its lock sidecar and, when hashing and `HASH_CACHE` are both on, the hash cache) |
| Duplicate-report web UI | `web`, or `WEB_ENABLED=true` with `service` | Viewer only | No |
| Browser/API duplicate reclaim | Web UI with `WEB_ENABLE_ACTIONS=true` | `WEB_ACTIONS_DRY_RUN=true` | Deletes only after actions and real deletes are both enabled; startup [recovery](#browser-and-api-reclaim) can rename a crash-staged file back to its original name even in dry-run |

<a id="why-this-version-is-safer"></a>

## Safety Model

- A torrent is protected, regardless of its download state, when its qBittorrent-reported path is mounted at the same path in the cleaner and lies within a watch root. A watch root nested inside a torrent's content directory does not protect that torrent; see [the path-mapping rule](#the-path-mapping-rule). Protection matches container pathnames: if the same downloads are also reachable under another watched path (two bind mounts of one host directory, or a symlinked alias), the copy under the other spelling looks like an orphan. Watch each download tree once, spelled the way qBittorrent reports it.
- Multi-file torrent directories are protected as units. With the default parent-protection option, a single-file torrent below a watch root protects its parent directory too.
- Symlinks found below a watch root are never followed or selected for deletion during the scan, built-in temporary-file globs are always excluded, and operator globs are additive. A configured watch root that is itself a symlink to a directory is followed, so check where each root really resolves.
- Any file under `WATCH_PATHS` that is not tracked, protected, or excluded becomes an orphan candidate—even if it was never a torrent—so do not aim the cleaner at a mixed-use directory without exclusions. That includes a Plex library: keep library paths outside the watch roots, or exclude their contents with a descendant glob such as `/data/library/*` in `EXCLUDED_GLOBS`, or cleanup can delete library media with `DRY_RUN=false`. A bare directory path (`/data/library`) excludes nothing below it: globs match file paths and basenames, not directories.
- An untracked file must pass both the persistent orphan grace period and the minimum file-age check before it is eligible. The grace period follows the path, not the file: as long as the path stays a candidate across scans its first-seen time is kept, and the age check uses the current file's mtime, so a file with an old mtime that replaces an orphan at the same path can be deleted without a fresh grace window. Age, torrent protection, and symlink filtering are all checked when the scan runs; cleanup then unlinks the eligible pathname without rechecking its identity, mtime, or torrent membership, so a file, or a symlink to an existing target, that replaces it between the scan and the delete can be removed too. (A replacement directory or a dangling symlink is reported as failed or missing and left alone.) The delete also resolves the file's parent directories again, so if a parent is replaced by a symlink in that window, a file outside the watch root can be deleted: keep the directory tree under a watch root stable while live cleanup runs.
- Candidate history, extraction records, and delete audits live in a persistent SQLite database under `/config`.
- Cleanup and extraction default to `DRY_RUN=true`; web reclaims have their own second dry-run switch.
- The web action layer never reclaims `mismatch` or `different-content` groups, copies with unknown Radarr/Sonarr association, the keeper row, or a target that shares its own group's keeper Plex path. Keeper protection is per report group and compares Plex paths before `WEB_MEDIA_PATH_MAP` translation, so the keeper's file is protected on disk only while distinct Plex paths resolve to distinct files and no other Plex item lists the same file as a reclaimable copy. (A `different` hash bucket inside an `upgrade` group is only an annotation and protects nothing.)
- A delete of an eligible file that fails at the removal step itself is reported and retried or left for review. A filesystem error just before that (a failing mount during the existence check) can instead abort the cycle after earlier deletions, with no report or audit of them; after a mount failure, check the service log and the report's timestamp. Scanning is quieter: a subdirectory the cleaner cannot read, or a file whose `stat()` fails, is skipped without a warning, so entries the scanner cannot list or stat are simply absent from the counts (a file it can stat but not read is still counted and can be deleted; read permissions alone do not protect an orphan); removing emptied directories is best effort, and a directory that cannot be removed is skipped without a report entry (only successful removals are reported). There is no quarantine or undo after a successful delete.

No automated classifier can replace reviewing your own paths and reports. Keep both deletion switches in dry-run mode until the output matches your storage layout.

## Contents

- [Quick Start on Unraid](#quick-start-on-unraid)
- [The Path-Mapping Rule](#the-path-mapping-rule)
- [Commands](#commands)
- [How qBittorrent Cleanup Works](#how-qbittorrent-cleanup-works)
- [Configuration](#configuration)
- [Plex Duplicate Report](#plex-duplicate-report)
- [RAR Extraction](#rar-extraction)
- [Packaging and Other Install Methods](#packaging-and-other-install-methods)
- [Operations and Troubleshooting](#operations-and-troubleshooting)
- [Development](#development)
- [Project Layout](#project-layout)
- [Current Scope and Limitations](#current-scope-and-limitations)
- [License](#license)

<a id="quick-start"></a>

## Quick Start on Unraid

<a id="unraid-one-line-install"></a>

### 1. Install the template

Run this over SSH on the Unraid server:

```bash
curl -fsSL https://raw.githubusercontent.com/BWBama85/unraid-cache-cleaner/main/scripts/install-unraid-template.sh | bash
```

This copies the bundled Docker template into Unraid's user-template directory. If you prefer to inspect it before running it, see [`scripts/install-unraid-template.sh`](scripts/install-unraid-template.sh).

<a id="2-set-the-required-environment-variables"></a>

### 2. Add the container

Open **Docker → Add Container**, select the `unraid-cache-cleaner` template, and configure:

- **Config:** `/mnt/user/appdata/unraid-cache-cleaner` on the host → `/config` in the container.
- **Downloads:** the same host download path qBittorrent uses → the same in-container path qBittorrent reports. The template defaults to `/data`.
- **qBittorrent URL:** use `http://qbittorrent:8080` only when both containers share a custom Docker network with working name resolution. On Unraid's default bridge network, use the Unraid server IP and qBittorrent's published WebUI port instead.
- **qBittorrent username/password:** the WebUI credentials the cleaner should use.
- **Watch paths:** normally `/data`.
- **WebUI port:** choose an unused host port if qBittorrent already publishes `8080`; the container's internal `WEB_PORT` can remain `8080`.
- **Dry run:** leave `DRY_RUN=true`.

The minimum cleanup configuration on Unraid's default bridge looks like this; replace the sample LAN address, published port, and credentials. If you deliberately put both containers on a shared custom network, `http://qbittorrent:8080` is valid instead. These are container variables (template fields, or lines in a Docker env file):

```ini
QBITTORRENT_URL=http://192.168.1.10:8080
QBITTORRENT_USERNAME=admin
QBITTORRENT_PASSWORD=change-me
WATCH_PATHS=/data
DRY_RUN=true
```

If scripts, logs, or unrelated data also live under the watch root, add them to `EXCLUDED_GLOBS` before starting. Exclusions keep files out of orphan cleanup and archive discovery, but not out of an extraction's destination: an archive extracted in place overwrites a same-named file beside it, excluded or not, so with extraction enabled keep unrelated files out of directories where archives are unpacked. An annotated starter file is available at [`.env.example`](.env.example).

<a id="4-review-the-run-report"></a>

### 3. Start in dry-run mode

Start the container. Its default command is `service`: it starts its first scan immediately, and after each cycle finishes or fails it waits `POLL_INTERVAL_SECONDS` (five minutes by default) before starting the next, so a long cycle pushes the next one back.

Review both the container log and the latest structured report:

```bash
docker logs --tail 100 unraid-cache-cleaner
cat /mnt/user/appdata/unraid-cache-cleaner/last-run.json
```

The report holds the resolved watch roots, torrent and scanned-file counts, the orphan-candidate and eligible counts (counts only, not a list of candidate paths), warnings/errors, and one row per action taken or that would be taken: a delete or directory-removal row names its target, while an extraction row names the source archive. The report does not list the files an extraction created or overwrote. In a dry run the `delete` actions are eligible files only: with `DELETE_EMPTY_DIRS=true`, directories emptied by deletion are removed, and reported, only by a live run. With extraction enabled, extraction rows are listed separately, and a dry run's `would_extract` does not check whether the archive was already extracted, so it can list one a live run would skip. A cycle that fails before writing the report leaves the previous one in place; the report is published atomically (a temporary file renamed over it), so a reader never sees a half-written file. A skipped watch root appears only in the log. With the web UI on, the [Cleanup page](#operations-pages-cleanup-extraction-logs) shows the same summary plus every orphan candidate's grace and file-age timers. Before relying on the report, check that it parses as JSON, check its timestamp, and read the container log. Leave the service in dry-run mode for at least one full `ORPHAN_GRACE_SECONDS` window (six hours by default) and inspect more than one cycle.

Dry-run scans still update the persistent candidate observation window. That is intentional: when you later enable deletion, files that have already remained orphaned for the full grace period may be eligible on the next cycle.

<a id="5-turn-on-deletion"></a>

### 4. Enable cleanup

Only after the report contains nothing you need, change the container variable:

```ini
DRY_RUN=false
```

Restart the container and continue monitoring `/config/last-run.json`. RAR extraction, the web UI, and web reclaims remain off until separately enabled.

<a id="1-mount-the-same-internal-path-qbittorrent-uses"></a>

## The Path-Mapping Rule

qBittorrent returns Linux paths such as `/data/Movie/file.mkv`. The cleaner must see that content at the **same path inside its own container**, and a torrent is protected only when its reported path lies within a watch root. For each download tree you clean, watch the download directory that holds its torrents, spelled as qBittorrent reports it; separate trees (movies and TV, say) can have separate roots. A watch root nested inside a torrent (for example `WATCH_PATHS=/data/Show/Season1` for a torrent whose content path is `/data/Show`) does not protect that torrent's files, so they can be deleted once they pass the thresholds. The host directory may be any location, but both containers must mount the same underlying data and use the same in-container target:

```text
qBittorrent:  /mnt/cache/downloads  ->  /data
Cleaner:      /mnt/cache/downloads  ->  /data
```

This does not mean the two containers must share a network. Filesystem mounts and the qBittorrent API URL are separate concerns:

- the matching mount lets the cleaner resolve qBittorrent's file paths;
- the API URL lets the cleaner reach the qBittorrent WebUI.

Avoid mapping the same host directory to `/data` in one container and `/downloads` in the other. The cleaner deliberately does not guess a qBittorrent-to-cleaner download-path translation.

`WEB_MEDIA_PATH_MAP` is a separate mapping used for Plex-library hashing and untracked web reclaims; it does not fix a mismatched qBittorrent download mount.

## Commands

The image entrypoint is `unraid-cache-cleaner`, and its default command is `service`.

| Command | Purpose | Important requirements |
| --- | --- | --- |
| `service` | Run cleanup immediately, then poll forever; optionally host the web UI | qBittorrent settings and valid watch roots |
| `scan` | Run one cleanup/extraction cycle and exit | Same settings as `service` |
| `extract` | Run only the RAR extraction pass | `EXTRACT_ENABLED=true` and an explicit `WATCH_PATHS` |
| `plex-duplicates` | Generate the read-only Plex JSON/table report | `PLEX_URL` and `PLEX_TOKEN` |
| `web` | Serve the existing Plex report; actions are still controlled separately | Existing report for useful content; `WEB_ENABLE_ACTIONS` controls mutations |

Run `unraid-cache-cleaner --help` or `unraid-cache-cleaner <command> --help` for the built-in CLI reference. In a running container:

```bash
docker exec unraid-cache-cleaner unraid-cache-cleaner --help
docker exec unraid-cache-cleaner unraid-cache-cleaner plex-duplicates --json-only
```

`plex-duplicates` also accepts `--limit N` to limit the groups printed per section (see [Generate a report](#generate-a-report)) and repeatable `--section ID` overrides. Omitting a command runs `service`.

<a id="operating-model"></a>

## How qBittorrent Cleanup Works

On each `scan` or service cycle the cleaner:

1. authenticates to the qBittorrent WebUI and fetches every torrent;
2. resolves the configured watch roots (or infers them from qBittorrent when `WATCH_PATHS` is empty);
3. builds exact-file and protected-directory rules for tracked content;
4. optionally extracts eligible RAR sets and protects their outputs;
5. walks the watch roots without following symlinks or entering protected directories;
6. synchronizes the current untracked-file set into SQLite;
7. marks files eligible only after both the orphan grace and minimum age pass;
8. reports `would_delete` actions in dry-run mode or removes eligible files otherwise; and
9. optionally removes now-empty directories and writes the latest JSON report.

The cleaner does not verify that a watch root is the mount you meant: a missing path or a non-directory is skipped, but any existing directory is scanned. If `/data` points at the wrong host directory, the scan can succeed and eventually delete unrelated files there, so verify the host source and container destination in both containers before enabling deletion.

Explicit `WATCH_PATHS` are strongly recommended on Unraid. If they are empty, the cleaner falls back to qBittorrent's default save path and the save paths in its torrent list. The same test applies to those inferred roots: a path that does not exist or is not a directory is skipped, but any existing directory there is scanned, even an unrelated folder or an anonymous Docker volume. A run in which no root exists as a directory fails closed. An empty or relative path from qBittorrent resolves against the cleaner's working directory (`/app` in the image), which always exists, so an inferred root can be a directory you never meant to clean: with inferred roots, check every entry of `watch_roots` in `last-run.json` against your download mounts before enabling deletion.

### Directory protection behavior

- A multi-file torrent whose content path is a directory protects that whole directory.
- A single-file torrent at the watch root protects only that file.
- Any single-file torrent below a watch root also protects its parent directory when `PROTECT_SINGLE_FILE_PARENT_DIRS=true`.
- Recorded extraction outputs are protected as exact paths for up to `EXTRACT_PROTECT_SECONDS`, rather than protecting an entire watch root; a replacement archive can end that early (see [RAR extraction](#rar-extraction)).

The cleaner does not try to prove that the parent is dedicated to that torrent. If a tracked file shares a subdirectory with unrelated files, the whole subdirectory is skipped while this option is enabled. Files directly at the watch root still receive exact-file protection only, so the rule does not disable cleanup across a flat root.

## Configuration

Configuration is environment-variable-only. The table lists the Python runtime defaults; the included `.env.example` and Unraid template explicitly set `WEB_BIND_ADDRESS=0.0.0.0` so a published container port is reachable.

### qBittorrent cleanup and shared runtime

| Variable | Default | Purpose |
| --- | --- | --- |
| `QBITTORRENT_URL` | `http://qbittorrent:8080` | qBittorrent WebUI base URL |
| `QBITTORRENT_USERNAME` | empty | WebUI username; required by the cleanup client |
| `QBITTORRENT_PASSWORD` | empty | WebUI password |
| `QBITTORRENT_TIMEOUT_SECONDS` | `15` | HTTP timeout |
| `QBITTORRENT_VERIFY_TLS` | `true` | Verify TLS certificates |
| `WATCH_PATHS` | empty | Comma-separated mounted roots to scan |
| `POLL_INTERVAL_SECONDS` | `300` | Delay between scans in service mode |
| `ORPHAN_GRACE_SECONDS` | `21600` | How long a file must stay untracked before deletion |
| `MIN_FILE_AGE_SECONDS` | `1800` | Minimum file age before it can be deleted |
| `DRY_RUN` | `true` | Report only, no deletes |
| `DELETE_EMPTY_DIRS` | `true` | Remove empty directories after file deletion |
| `PROTECT_SINGLE_FILE_PARENT_DIRS` | `true` | Protect the parent directory of every tracked single-file torrent below a watch root. This also skips unrelated siblings in a shared subdirectory; files directly at the watch root remain exact-file-only |
| `EXCLUDED_GLOBS` | _(adds to defaults)_ | Extra basename or full-path glob patterns to skip, merged with the built-in defaults |
| `STATE_DB_PATH` | `/config/state.sqlite3` | SQLite state database (WAL mode; also creates `-wal`/`-shm` sidecar files alongside it) |
| `REPORT_PATH` | `/config/last-run.json` | JSON summary of the last run. It is published by writing a temporary file in the same directory and renaming it over the report, so mount the directory, never the single file, in every container that touches it. In the cleaner, a bind-mounted file cannot be renamed over (the publish fails with `EBUSY` and the report keeps describing an earlier cycle); in a standalone `web` viewer, a bind-mounted file stays attached to the old file after each replacement |
| `LOG_LEVEL` | `INFO` | Python log level |
| `HTTP_MAX_ATTEMPTS` | `1` | Attempts per idempotent (GET/HEAD) request to qBittorrent/Plex/Radarr/Sonarr. `1` = no retry (default); raise it (e.g. `3`) to retry a transient 5xx / connection blip with exponential backoff instead of failing the read on the first hiccup. A non-idempotent POST (qBittorrent login) is never retried |

### RAR variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `EXTRACT_ENABLED` | `false` | Enable [RAR extraction](#rar-extraction) in the `scan`/`service` cycle and the `extract` subcommand (opt-in; extraction mutates) |
| `EXTRACT_TOOL` | `unar` | Archive binary name or full path (`lsar` is derived from it for the integrity test) |
| `EXTRACT_OWNER` | empty | Numeric `uid:gid` for a best-effort chown of extracted files (Unraid = `99:100`); empty skips chown |
| `EXTRACT_MIN_AGE_SECONDS` | `300` | Skip archives whose newest discovered volume is younger than this (settle guard against still-downloading files). Only volumes archive discovery sees count, so a volume hidden by `EXCLUDED_GLOBS` is not checked though `unar` still reads it: leave every volume visible, or exclude every volume (for example `movie.part*.rar`) to skip the set |
| `EXTRACT_PROTECT_SECONDS` | `86400` | Keep recorded extracted output undeletable for at most this long after extraction, so *arr can import it before normal orphan cleanup resumes. A replacement archive at the same path that extracts successfully supersedes the earlier output records |

### Plex and hashing variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `PLEX_URL` | empty | Plex server base URL (e.g. `http://192.168.1.10:32400`) |
| `PLEX_TOKEN` | empty | Plex `X-Plex-Token` (sent as a header, never in the URL) |
| `PLEX_SECTIONS` | empty | Comma-separated library section **IDs** to scan; empty ⇒ auto-detect video sections |
| `PLEX_TIMEOUT_SECONDS` | `30` | HTTP timeout when querying Plex |
| `PLEX_VERIFY_TLS` | `true` | Verify TLS certificates (set `false` for a self-signed reverse proxy) |
| `PLEX_DUPLICATE_REPORT_PATH` | `/config/plex-duplicates.json` | JSON duplicate report output path |
| `HASH_MODE` | `off` | Opt into [content-hash confirmation](#content-hash-confirmation): `off` (no media read), `partial` (size + first/last 4 MiB), or `full` (whole-file SHA-256). A proven mismatch protects an `identical` group; hashing same-size buckets in an `upgrade` is annotation-only. Requires a media mount and `WEB_MEDIA_PATH_MAP` |
| `HASH_CACHE` | `true` | Cache content-hash digests between runs so `HASH_MODE=partial`/`full` doesn't re-read every media file each report. Keyed by each copy's size, mtime, ctime, and inode (a changed file — even a same-size/same-mtime overwrite — is re-hashed); fail-open (a cache that cannot be read is re-hashed live; a failed write only loses the new entries). Inert when `HASH_MODE=off` (no cache DB is opened). Set `false` to always hash live |
| `HASH_CACHE_PATH` | `/config/hash-cache.sqlite3` | Location of the hash-cache SQLite sidecar (created only when the hash pass runs). Keep it on persistent storage (e.g. `/config`) so the cache survives restarts |

### Radarr and Sonarr variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `RADARR_URL` | empty | Radarr base URL (e.g. `http://192.168.1.10:7878`); enables movie `*arr`-tracking |
| `RADARR_API_KEY` | empty | Radarr API key (sent as `X-Api-Key`, never in the URL) |
| `RADARR_TIMEOUT_SECONDS` | `30` | HTTP timeout when querying Radarr |
| `RADARR_VERIFY_TLS` | `true` | Verify TLS certificates for Radarr |
| `SONARR_URL` | empty | Sonarr base URL (e.g. `http://192.168.1.10:8989`); enables episode `*arr`-tracking |
| `SONARR_API_KEY` | empty | Sonarr API key (sent as `X-Api-Key`, never in the URL) |
| `SONARR_TIMEOUT_SECONDS` | `30` | HTTP timeout when querying Sonarr |
| `SONARR_VERIFY_TLS` | `true` | Verify TLS certificates for Sonarr |

### Web variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `WEB_ENABLED` | `false` | Also serve the [web UI](#web-gui) from the long-running `service` command (opt-in). The standalone `web` subcommand ignores this |
| `WEB_BIND_ADDRESS` | `127.0.0.1` | Address the web UI binds to. The image template and `.env.example` override this to `0.0.0.0` so a published port is reachable |
| `WEB_PORT` | `8080` | TCP port the web UI listens on |
| `WEB_ENABLE_ACTIONS` | `false` | Enable [browser/API reclaim](#browser-and-api-reclaim). Off by default; the viewer has no media-mutation route until enabled |
| `WEB_ACTIONS_DRY_RUN` | `true` | Make reclaim requests report `would-delete` and prevent startup reconciliation from purging staging leftovers. Independent of cleanup/extraction `DRY_RUN`; crash-staged files may still be restored |
| `WEB_ACTION_TOKEN` | empty | Shared secret every reclaim must present (`X-Action-Token` header or `token` JSON field for the API; pasted once in the browser to set an unlock cookie). **Required** to actually delete: with actions enabled but no token, every reclaim is refused |
| `WEB_ACTION_SESSION_SECONDS` | `3600` | Lifetime (seconds) of the browser unlock session — how long after pasting `WEB_ACTION_TOKEN` a confirm can proceed without re-pasting it. Drives both the cookie `Max-Age` and the signed-token expiry. A non-positive value falls back to `3600` |
| `WEB_MEDIA_PATH_MAP` | empty | Comma-separated `plex_path:cleaner_path` pairs, e.g. `/media:/library` when Plex reports `/media/...` and this container mounts the same host share at `/library`. Used by hashing and required for filesystem reclaim; an unmapped path is refused |
| `WEB_ALLOWED_ORIGINS` | empty | Comma-separated external origins allowed to submit browser mutations, e.g. `https://media.example.com`; normally needed behind a TLS-terminating reverse proxy. Empty uses the direct same-origin-vs-`Host` check |
| `WEB_ALLOWED_HOSTS` | empty | Comma-separated hostnames accepted in the request `Host` header. IP literals and `localhost` are always accepted; add names such as `tower.local`. Hostnames in `WEB_ALLOWED_ORIGINS` are added automatically |
| `WEB_ACTION_HISTORY_AUTH` | `false` | Require the reclaim credential to view `/actions` and `/api/actions`, which expose previously deleted paths and sizes, and the [Logs page](#operations-pages-cleanup-extraction-logs) `/logs` and `/api/logs`, whose reclaim and staging-sweep lines name the same paths. The API accepts the token header or unlock cookie; the HTML view uses the cookie. Requires actions plus a configured token or fails closed. Independent of report auth |
| `WEB_ACTION_REPORT_AUTH` | `false` | Require the reclaim credential to view `/`, `/index.html`, and `/api/report`, which expose media paths and sizes, and the [operations pages](#operations-pages-cleanup-extraction-logs) `/cleanup`, `/extraction`, `/logs` and their `/api/*` twins, which expose download paths and log lines. The API accepts the token header or unlock cookie; the HTML view uses the cookie and offers a no-JavaScript unlock form. Requires actions plus a configured token or fails closed. Independent of history auth |
| `WEB_LOG_BUFFER_LINES` | `2000` | Lines of this process's log the web [Logs page](#operations-pages-cleanup-extraction-logs) keeps in memory: records at `LOG_LEVEL` but never below INFO (DEBUG is never kept). `0` disables the buffer and hides the page; values above `50000` are capped. Only the `web` command and `service` with `WEB_ENABLED=true` keep a buffer |
| `WEB_ACTION_INLINE_SCRIPT` | `false` | Enable nonce-authorized progressive enhancements: select-all/live totals and live rescan-status polling. All flows retain a no-JavaScript fallback |

> **Note:** the cleanup cycle itself ignores `PLEX_*`, `RADARR_*`, and `SONARR_*`. They drive the [Plex report](#plex-duplicate-report), its optional [association layer](#radarr-and-sonarr-association), and browser rescan/reclaim. Leave them unset for a cleanup-only deployment. URLs and credentials may be empty, but a boolean such as `PLEX_VERIFY_TLS`, `RADARR_VERIFY_TLS` or `SONARR_VERIFY_TLS` that is set must hold a valid value (an empty one stops the process at startup), even when that integration is unused. Each `*arr` integration is enabled only when both its URL and API key are set.

If `WATCH_PATHS` is empty, the service falls back to qBittorrent's default save path plus any `save_path` values currently used by torrents. In practice, explicitly setting `WATCH_PATHS` is better on Unraid.

If your watch root also contains helper scripts, logs, or scratch folders that are not managed by qBittorrent, add them to `EXCLUDED_GLOBS`. Your patterns are merged with a built-in default list (`.DS_Store`, `*.part`, `*.!qB`, and other junk/temp patterns), so the defaults stay in effect and you only list your extras. Patterns without a slash match by basename. Patterns with a slash match against the full path inside the container.

Example container variable:

```ini
EXCLUDED_GLOBS=/data/logs/*,/data/orphaned-files/*,find_duplicates.sh,rar_extractor.sh,video_folders.log
```

### Mount and access reference

| Use case | `/config` | Download root | Plex media library |
| --- | --- | --- | --- |
| Cleanup service | Read/write and persistent | Read/write | Not needed |
| Cleanup in strict dry-run mode | Read/write and persistent | Read-only is sufficient | Not needed |
| RAR extraction | Read/write and persistent | Read/write | Not needed |
| Plex report without hashing | Read/write | Not needed | Not needed |
| Plex report with hashing | Read/write | Not needed | Read-only |
| Standalone viewer with no actions/rescan | Shared report may be read-only | Not needed | Not needed |
| Web rescan | Read/write | Not needed | Not needed unless hashing is enabled; then read-only + mapped |
| Tracked `*arr` reclaim | Read/write | Not needed | No direct media mount needed |
| Untracked filesystem reclaim | Read/write | Not needed for that feature | Read/write |

`WEB_MEDIA_PATH_MAP` translates the path in Plex's `Part.file` response to the path **inside this cleaner container**. It is not necessarily a host-path mapping. For example:

```text
Host share:       /mnt/user/Media
Plex mount:       /mnt/user/Media -> /media
Cleaner mount:    /mnt/user/Media -> /library
Configuration:    WEB_MEDIA_PATH_MAP=/media:/library
```

Mount the cleaner's media path read-only for hashing. Change it to read/write only if you intentionally enable filesystem reclaims. Tracked copies are reclaimed through Radarr/Sonarr and do not require a direct media mount.

The published image currently runs as the container's default root user and does not implement `PUID`/`PGID` variables. `EXTRACT_OWNER` is only a best-effort ownership change for the files identified as extraction outputs and the directories that appeared during extraction; it does not change the process user. Outputs are found by comparing the whole archive destination before and after, so a new directory or a new or changed file that another program (qBittorrent, say) wrote there meanwhile can be chowned too, and an existing file the archive overwrote is included when the member list names it or its size or mtime changed (see [RAR extraction](#rar-extraction) for when an overwrite that keeps both is missed). Extract into a destination nothing else writes to while `EXTRACT_OWNER` is set on a shared download tree.

### Persistent data

Keep `/config` on durable storage. It contains:

- `state.sqlite3` and its WAL/SHM sidecars: orphan first-seen times, cleanup actions, extraction claims/outputs, and web-reclaim audit history;
- `last-run.json`: the latest qBittorrent cleanup report;
- `plex-duplicates.json`: the latest Plex duplicate report;
- `hash-cache.sqlite3` (the default `HASH_CACHE_PATH`) when `HASH_MODE` is `partial` or `full` and `HASH_CACHE=true`; and
- the duplicate-report regeneration lock sidecar.

Losing `/config` resets the orphan observation history, extraction idempotency records, action history, reports, and hash cache. It does **not** preserve container environment variables, mounts, network settings, command, or port mappings; keep those in the Unraid container definition or your Docker configuration. For a consistent backup, stop the container and copy the whole `/config` directory, including SQLite sidecars. `/config` is the default layout; if you moved any of these with `STATE_DB_PATH`, `REPORT_PATH`, `PLEX_DUPLICATE_REPORT_PATH` or `HASH_CACHE_PATH` (as the source-install example does), back up those paths too, with their SQLite sidecars, after stopping every process that writes them.

## Plex Duplicate Report

`plex-duplicates` asks Plex which movie and TV items resolve to multiple files, chooses a best copy, classifies the group, and calculates candidate reclaimable space. It is read-only toward Plex and the media library: it issues GET requests and never deletes, moves, unmonitors, or changes a library item. It does write its JSON report, regeneration lock, and optional hash cache under `/config`.

### Generate a report

Export the Plex base URL and token in your shell (the later report examples assume them), then run:

```bash
export PLEX_URL=http://192.168.1.10:32400
export PLEX_TOKEN=your-x-plex-token
unraid-cache-cleaner plex-duplicates
```

In a configured container:

```bash
docker exec unraid-cache-cleaner unraid-cache-cleaner plex-duplicates --json-only
```

With no section override, the command auto-detects movie and TV libraries. `PLEX_SECTIONS` accepts comma-separated library section IDs. CLI flags are:

| Flag | Purpose |
| --- | --- |
| `--json-only` | Write JSON without printing the terminal table |
| `--limit N` | Limit the groups printed per section (reclaimable groups are sorted by reclaimable bytes, largest first); a printed stacked group can still show several part rows. JSON is unaffected |
| `--section ID` | Scan one section ID; repeatable and overrides `PLEX_SECTIONS` |

The report is written atomically to `PLEX_DUPLICATE_REPORT_PATH` (default `/config/plex-duplicates.json`), so a viewer never observes a partially written report. If a manual report and a browser-triggered regeneration overlap, an advisory lock on a `<report>.rescan.lock` sidecar lets only one query Plex: a CLI run that finds it held logs and exits `0`, and a browser job that finds it held ends as `skipped`. The lock is best effort: it needs a shared, openable sidecar and a filesystem with working `flock`; where it cannot be taken the process proceeds unlocked and both can query Plex.

To find a Plex token, open an item in Plex Web, choose **Get Info → View XML**, and copy the `X-Plex-Token` value. The application sends it as a request header, not in the request URL.

### Ranking and classification

Copies are ranked best-first by resolution, then bitrate, then size. Resolution leads because a smaller modern encode can still be better than a larger low-resolution copy. Files that Plex reports as parts of the same `Media` are treated as one stacked logical copy; their sizes are summed for ranking. In the JSON every copy carries a `parts` array (`[{file, size}, …]`), always present and single-element for an unstacked copy, so each physical file and its own size can be found there. The terminal table prints per-part rows for a stacked reclaim candidate (a `tracked` one appears in the arr-tracked section instead, not twice) and lists every physical file in the mismatch and different-content review sections. In the reclaimable section it does not list a stacked keeper's part paths; use `keeper.parts` in the JSON for those.

| Classification | Meaning | Report treatment |
| --- | --- | --- |
| `identical` | Logical copies have the same normalized resolution and size | Candidate reclaim: keep the top-ranked copy |
| `upgrade` | Copies differ in normalized resolution or size | Candidate reclaim: keep the top-ranked copy |
| `mismatch` | File paths contain two distinct IDs in the same `{imdb-…}`, `{tmdb-…}`, or `{tvdb-…}` namespace | Review only; zero reclaimable bytes |
| `different-content` | Hashing proved an otherwise identical group contains different bytes | Review only; zero reclaimable bytes |

Mismatch detection is deliberately narrow: it catches conflicting external-ID tags embedded in paths within the same namespace. An IMDb tag on one path and a TMDB tag on another is not, by itself, a mismatch. Missing tags and other kinds of title mismatch cannot be proven automatically and still require operator review.

Depending on enabled features, the terminal and web reports show:

- candidate-reclaimable groups, with keeper and redundant copies;
- possible metadata/path mismatches excluded from reclaim;
- hash-proven different-content groups excluded from reclaim;
- Radarr/Sonarr-tracked or unknown copies requiring special handling; and
- overall totals and the sections that were scanned. The alternate keep-smallest estimate is in the JSON report (`totals.reclaimable_bytes_keep_smallest`) and the web UI, not the terminal table.

Treat `reclaimable` as eligible under the report's metadata rules, not as permission to delete blindly. With hashing off, `identical` means equal resolution and size—not proven byte identity. Without Radarr/Sonarr association, the report also cannot know which copy an automation service will replace.

<a id="radarrsonarr-tracking-optional"></a>

### Radarr and Sonarr association

Set both values for each service you want to use, as variables of the process that generates the report (container variables, or `export` them in a shell):

```ini
RADARR_URL=http://192.168.1.10:7878
RADARR_API_KEY=...
SONARR_URL=http://192.168.1.10:8989
SONARR_API_KEY=...
```

Each configured integration annotates physical copies and records the relevant `*arr` file ID that web reclaim deletes by. Before deleting, reclaim re-reads that ID and requires the live file's basename to match; it compares sizes only when both the report and the live record give a positive size, and never the full path or library item, so after restoring or reorganizing a library or its database, check the live ID's full path before confirming. An unreachable service adds a warning and leaves that library's associations `unknown` rather than failing the Plex report.

| Association | Meaning | Web-action treatment |
| --- | --- | --- |
| `tracked` | The copy matched a Radarr/Sonarr file under the rules below | Reclaim through that service's API, which updates the service's own file record; it does not change monitoring, so a still-monitored item can be searched for and downloaded again |
| `untracked` | Radarr confidently identified a redundant movie copy it does not track | Eligible for mapped filesystem reclaim |
| `unknown` | Tracking state could not be proved | Never auto-reclaimed |

The movie and episode joins are intentionally different:

- **Radarr movies:** Plex TMDB IDs anchor the movie match; a copy whose basename matches the tracked file unambiguously is `tracked`, while other copies in that confidently matched movie can be `untracked`.
- **Sonarr episodes:** matching is by tracked filename across Sonarr's whole library rather than one series. A copy whose filename Sonarr tracks, and which is the only logical copy in its Plex group with that name, is `tracked`; every other copy remains `unknown`. The report never labels a TV copy `untracked`. The label and the file ID used for deletion are separate: when Sonarr tracks that filename in several series, the copy is still `tracked` but no file ID is pinned, so web reclaim refuses it. When Sonarr tracks only one file with that name and returns a usable ID for it, that ID is attached even if the file belongs to a different series (with no usable ID the copy is still `tracked` and reclaim refuses it), so before a live episode reclaim check that the recorded Sonarr file ID's full path is the episode you mean when filenames can coincide across series.

In both, a tracked basename that more than one logical copy in the group shares cannot by itself identify a copy, so a copy matched only that way stays `unknown`; a stacked copy with another, uniquely matched part is still `tracked`. A reclaim of a `tracked` copy needs a usable, revalidated `*arr` file ID for every physical part of it, including a sibling part that did not match; if any part lacks one, the request for that copy is refused before anything is deleted.

In the terminal report, a reclaimable row whose redundant copy (the one to be deleted) is tracked is tagged `[arr:tracked]`, and that file is listed in the arr-tracked section; delete it through Radarr/Sonarr so their file record stays consistent, and check the item's monitoring and search settings if you need to prevent a replacement download, since a delete alone does not stop a monitored item from being grabbed again. Until `RADARR_*`/`SONARR_*` are set, that section shows a `Not configured` hint, which means tracking was never checked, not that nothing is tracked.

This is a prerequisite for browser reclaim, not just an optional badge. A Plex-only report has no association data, so its copies resolve to `unknown` and the action layer refuses them. Regenerate older reports after enabling `*arr` integration so tracked parts also carry current file IDs.

<a id="content-hash-confirmation-hash_mode"></a>
<a id="same-size-copies-inside-an-upgrade"></a>

### Content-hash confirmation

`HASH_MODE` adds an optional read-only media pass:

| Mode | Work | Result |
| --- | --- | --- |
| `off` | No media files are opened | Metadata/size-only report |
| `partial` | File size plus first and last 4 MiB of each part | Constant-cost strong signal; a match is `sample-match`, not proof |
| `full` | Streams each relevant file through SHA-256 | Byte-for-byte verdict: `confirmed` in `hash_status`, `[hash:confirmed]` in the CLI |

Hashing never mutates media. For an `identical` group, it can only make the action set more conservative: a mismatch changes the group to `different-content`, sets reclaimable bytes to zero, and removes it from web actions. The verdict is for the whole group and needs every copy to be readable and comparable: if any copy is unreadable, unmapped, missing, symlinked, a different size from the report when the hasher first checks every part, cut short while being read, or an incompatible stack, the group is `unhashable` and stays eligible under the original size-only rules, even when its readable copies differ. It is never presented as confirmed. A part that grows after that first check (even before the hasher opens it) is read only up to its reported size, so its extra content is not compared: hash stable files, and regenerate the report once an import or write in progress has finished.

For an `upgrade` group, only same-size buckets containing at least two logical copies are hashed. Their `confirmed`, `sample-match`, `different`, or `unhashable` annotation explains possible redundancy but does not change the keeper or reclaimable totals; unique-size copies are not read.

When `HASH_MODE` is on, the JSON gains a per-group `hash_status`, a `hash_buckets` list on an upgrade that has same-size buckets (each with its verdict and `redundant_count`, the copies that match a sibling), and hash totals including `hash_redundant_upgrade_count`, the number of upgrade groups holding redundancy. An `off` report is unchanged. Redundancy proven by a full hash is tagged `[hash:redundant=N]` in the CLI and badged `hash: redundant ×N` in the GUI; under `partial` it is `[hash:redundant-sampled=N]` and `hash: redundant ×N (sampled)`, so a sampled match is never shown as proof. A merely `different` bucket is left untagged and stays visible in `hash_buckets`.

The media must be mounted and mapped from the exact path Plex reports to the cleaner's path. A read-only mount is sufficient and recommended:

```text
Host:                  /mnt/user/Media
Plex sees it at:       /media
Cleaner sees it at:    /library
WEB_MEDIA_PATH_MAP:    /media:/library
```

```bash
HASH_MODE=partial \
WEB_MEDIA_PATH_MAP=/media:/library \
unraid-cache-cleaner plex-duplicates
```

Hashing is skipped with a warning, and the report stays size-only, only when the map is empty or none of its cleaner-side directories exists. A directory that exists but is not the mount you meant (an unmounted mountpoint, or an old copy of the library) is hashed as it is: missing files become `unhashable`, and an old copy with matching paths and sizes can come out `confirmed` for media Plex reads elsewhere. Check that Plex and the cleaner see the same underlying library before trusting a hash verdict or enabling filesystem reclaim. `HASH_CACHE=true` reuses digests from `HASH_CACHE_PATH` (default `/config/hash-cache.sqlite3`) when file size, mtime, ctime, inode, hash mode, and hash scheme still match. A cache hit only checks that each part can still be opened; it does not re-read the bytes. To re-read the current content of the copies the hash pass processes (an `identical` group, or a same-size bucket in an `upgrade`), regenerate with `HASH_MODE=full` and `HASH_CACHE=false` and check that run's own verdict in its JSON, not the terminal table (which cannot tell apart similar groups and shows only an aggregate for an upgrade): write the run to a fresh `PLEX_DUPLICATE_REPORT_PATH` used by nothing else, find the group by `rating_key`, check its keeper and target paths, and require `hash_status` to be `confirmed` for an `identical` group, or, for an `upgrade`, the bucket whose `hash_buckets[].part_ids` hold the copies you mean to have `status` `confirmed`. If another regeneration holds the report lock, the run logs that it skipped, prints no table and still exits `0`, and a report published meanwhile may use cached digests: retry once the lock clears. A copy whose size is unique within an `upgrade` group is never opened, so for such a keeper read every part yourself before reclaiming the redundant copy. A cache that cannot be read (corrupt or locked) falls back to live hashing. A failure to write new entries is only logged: those entries are lost, and verdicts already taken from the cache stand. Set `HASH_CACHE=false` to always read live.

<a id="web-gui-for-the-duplicate-report"></a>

### Web GUI

The `web` command serves the current JSON snapshot as HTML and JSON. A normal page load only reads local files/state; it never contacts Plex, qBittorrent, Radarr, or Sonarr. The separately authorized regeneration action described below can contact Plex from a POST request.

Generate a report first, then start the listener:

```bash
unraid-cache-cleaner plex-duplicates --json-only
WEB_BIND_ADDRESS=0.0.0.0 unraid-cache-cleaner web
```

The application default is `127.0.0.1:8080`. The included Unraid template and `.env.example` set `0.0.0.0:8080` so Docker port publishing works. Use an unused host port, for example `8090:8080`, if another application already owns host port 8080.

Alternatively, set `WEB_ENABLED=true` and the long-running `service` command starts the web server on a background thread. A web bind failure is logged but does not stop cleanup. The standalone `web` command ignores `WEB_ENABLED` and always starts the listener.

Every page shares one shell: a sidebar (a top bar on narrow screens) linking the pages this server actually serves — **Duplicates** always, **History** when the audit store is wired, **Regeneration** when the browser rescan is available, **Cleanup** always, **Extraction** when `EXTRACT_ENABLED=true` or its ledger still holds rows, and **Logs** when the log buffer is on. Sizes render in the largest binary unit that fits (whole bytes below 1 KiB, then `KiB`/`MiB`/`GiB`/`TiB` with one decimal), so a 52,428,800-byte reclaim reads `50.0 MiB`, not `0.0 GiB`; the JSON API always carries raw byte counts. The report leads with at most three headline tiles (reclaimable first) and collapses the content-hash counters into one line.

Core routes are:

| Route | Methods | Purpose |
| --- | --- | --- |
| `/`, `/index.html` | GET, HEAD | HTML duplicate report |
| `/api/report` | GET, HEAD | `{available, report}` JSON snapshot |
| `/healthz` | GET, HEAD | HTTP listener liveness only |
| `/actions`, `/api/actions` | GET, HEAD | HTML/JSON reclaim audit history |
| `/cleanup`, `/api/cleanup` | GET, HEAD | [Cleanup page](#operations-pages-cleanup-extraction-logs): last run, orphan candidates with grace/age timers, recent cleaner actions |
| `/extraction`, `/api/extraction` | GET, HEAD | Extraction page: each archive's status, extracted files and their protection windows (the claim token is never included) |
| `/logs`, `/api/logs` | GET, HEAD | Logs page: this process's recent log lines; `?level=WARNING` and `?logger=<prefix>` filter |
| `/actions/preview` | POST | Browser dry-run preview |
| `/actions/reclaim` | POST | Browser confirmation submit |
| `/api/reclaim` | POST | Token-authenticated JSON reclaim |
| `/actions/unlock` | POST | Mint a browser unlock session for gated read views |
| `/actions/rescan`, `/api/rescan` | GET, HEAD, POST | Regeneration status or authorized trigger |

Mutation routes are unavailable unless the action layer is enabled: with actions off, `POST /api/reclaim` and the other mutation routes return `405`. `POST /api/rescan` returns `202` (started), `409` (already running), `403` (rejected token), or `503` when actions are enabled but the web process has no Plex credentials; `POST /api/reclaim` refuses a missing or wrong token. Regeneration routes additionally require Plex credentials. A missing or not-yet-generated report, invalid JSON, or JSON that is not an object renders an empty state rather than causing a server error; a report file that is not valid UTF-8 can still produce a `500`.

`/healthz` proves only that the optional HTTP listener is answering. It does not prove qBittorrent connectivity, successful cleanup cycles, or report freshness, and the image does not define a Docker `HEALTHCHECK`.

<a id="reclaiming-duplicates-from-the-browser-phase-2"></a>

### Browser and API reclaim

Web reclaim is the feature that deletes copies listed in a Plex duplicate report. (qBittorrent cleanup can also delete library media if a library overlaps `WATCH_PATHS`; see the [safety model](#safety-model).) Start with this minimum:

```bash
export WEB_ENABLE_ACTIONS=true
export WEB_ACTIONS_DRY_RUN=true
export WEB_ACTION_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
```

In a Docker env file or the Unraid template, paste the generated value itself (run the `python3` command once and copy its output); never use a placeholder as the token.

Run the standalone `web` command, or also set `WEB_ENABLED=true` when using `service`; enabling actions alone does not start a listener.

Generate a token locally, for example:

```bash
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
```

`DRY_RUN` and `WEB_ACTIONS_DRY_RUN` are independent. The first controls qBittorrent cleanup and extraction. The second controls web reclaim deletion and purging of staging residue during startup reconciliation; crash recovery may still restore a staged file to its original name. Keep both true until you have reviewed their separate output.

Before a web reclaim can succeed:

1. Generate a current Plex report with the relevant Radarr/Sonarr integration enabled.
2. Keep `WEB_ACTIONS_DRY_RUN=true` and use the browser preview to verify selected targets.
3. For a `tracked` copy, keep the relevant `*arr` credentials configured; deletion is routed through its API.
4. For an `untracked` Radarr movie copy, mount the media read/write and configure `WEB_MEDIA_PATH_MAP` from the Plex path to the cleaner path.
5. Leave `unknown` copies for manual review; Sonarr's unmatched episode copies are always unknown.
6. Set `WEB_ACTIONS_DRY_RUN=false` only when you intend the confirmation step or JSON request to delete real media.

For both the browser preview and confirmation and the JSON API, the action service resolves every submitted `{rating_key, part_id}` against the server's report provider, which caches the parsed report keyed by the file's modification time and size: after restoring or replacing a report with one of the same size and modification time, restart the web process, or an earlier snapshot (and its `generated_at`) can still be accepted. It refuses a stale report timestamp, a group with no keeper record in that report, the keeper itself, a target whose Plex path equals the keeper's, `mismatch`, `different-content`, `unknown` associations, a selected part whose part ID or Plex path is missing or empty, and, for filesystem reclaim, paths with no `WEB_MEDIA_PATH_MAP` mapping (tracked deletes go through the `*arr` API and need no map). Keeper paths are compared within the target's own group only, as Plex reports them, before `WEB_MEDIA_PATH_MAP` translation. If two Plex prefixes map to the same cleaner directory, verify that distinct Plex paths in a group resolve to distinct files; and if two Plex items reference the same file, it can be one item's keeper and the other's reclaimable copy, so check other items that reference a file before reclaiming it live. The keeper is also checked as a record in the report, not as a file on disk: if the keeper file has gone, a redundant copy can still be deleted. Regenerating alone does not fix that: if Plex still lists the removed file, it can be chosen as keeper again, and with `HASH_MODE=off` generation never opens it. After moving or removing media, refresh the affected Plex library, regenerate the report, and before a live reclaim check that every part of the keeper it names (each `keeper.parts[].file`, at its reported size; `keeper.file` is only the first part of a stacked release) exists and is readable on the actual storage. The live checks below apply to each deletion target. Client-supplied paths, sizes, associations, and backends are never trusted. A malformed entry elsewhere in a stack (a `null` part, say) is skipped rather than refused, so the rest of the stack can still be reclaimed without the whole stack being validated: regenerate a report that looks malformed before reclaiming from it.

- **Tracked copy:** the saved Radarr/Sonarr file ID is fetched immediately before delete; a missing saved ID is refused with a hint to regenerate the report, and a changed basename or size is refused as drift (the saved ID may be stale or reused); after a drift refusal, regenerate the report before trying again. Sizes are compared only when both the report and the live `*arr` record give a positive size; a missing or non-positive report size skips that check rather than refusing the delete.
- **Stacked tracked copy:** all parts are prevalidated before any delete, but the Radarr/Sonarr DELETE requests then run sequentially and cannot be rolled back. If a later request fails, earlier parts remain deleted and the partial result is audited.
- **Untracked filesystem copy:** the `untracked` label is the one recorded when the report was generated; there is no live Radarr lookup at reclaim time, so regenerate the report after Radarr imports or tracking changes, and check the movie's current tracked path before confirming. The same holds for hash verdicts: even a full-hash `confirmed` describes the files as they were last hashed, which with the default `HASH_CACHE=true` can be an earlier run, and reclaim does not re-hash (see [Content-hash confirmation](#content-hash-confirmation) for re-reading them), so regenerate after media is replaced or edited in place, even at the same size. Every part must have a positive report size, resolve below a configured media root, and be a regular, non-symlink file of exactly that size when it is validated. Staging then renames each part by pathname without rechecking it, so a file that replaces a validated part in between is renamed and purged; keep target files and their parent directories stable while a live reclaim runs.
- **Stacked filesystem copy:** all parts are validated, renamed to in-place `.uncc-reclaim` siblings, and only then unlinked. A staging failure prevents the purge and attempts a rollback, but the rollback is best effort: if a part cannot be renamed back (for example, another process recreated its original path), it stays as an audited staging sibling for reconciliation.
- **Reserved suffix:** `.uncc-reclaim` is a reserved filename suffix in every mapped media root. Startup recovery acts on any regular file with that suffix, whether or not a reclaim created it, so check the mapped roots for existing `*.uncc-reclaim` files before enabling actions.
- **Recovery:** on every web start with actions enabled, `WEB_ACTION_TOKEN` set and `WEB_MEDIA_PATH_MAP` set, the server sweeps the mapped media roots for leftover `*.uncc-reclaim` siblings. If any directory entry exists at the original path (a dangling symlink counts), the sibling is treated as a completed delete's residue and removed; this checks only that the path exists, not its content, so after a rollback collision (another process recreated the original path) inspect both files before a live restart. If the original is missing, the audit trail decides: when it shows the enclosing reclaim committed, the sibling is removed. The audit identifies a path, not a particular staged file, so an old commit record can match a later staged file at the same path (one whose earlier sibling was removed by hand, or whose removal audit failed): when a path has earlier reclaim history and a staged file's origin is uncertain, inspect and back it up before a live restart. When the trail shows no commit, the sibling is renamed back to its original path. Only the latest 50 audit rows for that path are consulted, and every dry-run restart that skips such a leftover adds one, so after enough restarts an old commit record falls outside the window; a failed audit lookup is treated the same way. In both cases the sibling is restored, even in dry-run. `WEB_ACTIONS_DRY_RUN` suppresses both removals, but not the rename back. The rename happens after a separate check that the original is absent, so a file another program creates there in between is replaced: pause writers (Radarr/Sonarr imports, downloaders) to the affected media directories while the web process starts with staged files present, in dry-run too. A staged sibling that is a symlink to a file, or whose name is within a few bytes of the filesystem's name-length limit (the check is conservative, so a near-limit name is skipped even when the whole original name is visible), is left in place and logged and may need restoring by hand; a staged symlink to a directory is skipped without a log line or audit row. These appear in the action history as `web-reclaim:reconcile` rows.
- **Audit:** real deletes and partial failures are recorded in `state.sqlite3`, best effort: the record is written after the delete, and a full or locked database is logged and does not undo it, so a deletion missing from the history may be in the web process log. Successful filesystem deletion has no quarantine or undo.

The browser flow is always two-step: selection posts to a forced dry-run preview, then **Confirm** reruns all checks. A valid token mints an HMAC-signed `HttpOnly`, `SameSite=Strict` unlock session for `WEB_ACTION_SESSION_SECONDS`; rotating the token invalidates existing sessions. Cookies are not required for preview and confirmation: the confirm page also carries the same signed unlock value as a hidden `session` field, so the two-step flow works with cookies disabled while the report page is readable. With `WEB_ACTION_REPORT_AUTH=true`, unlocking the gated report through the browser form does need cookies. The field does not contain the raw token and comes only from an authenticated preview, but it is itself a reusable credential: protect the confirm page's HTML like the unlock cookie and do not share it. The session is deliberately reusable until it expires or the token rotates, so follow-up reclaims need no re-paste; confirmation still resolves every target again against the server's report provider (subject to the report-cache note above). The JSON API accepts the raw token in `X-Action-Token` (preferred) or a top-level `token` field in the JSON body; it does not use the browser unlock cookie for reclaim.

Example API request while `WEB_ACTIONS_DRY_RUN=true`:

```bash
curl -X POST http://192.168.1.10:8090/api/reclaim \
  -H 'Content-Type: application/json' \
  -H "X-Action-Token: $WEB_ACTION_TOKEN" \
  -d '{"report_generated_at": 1720000000.0, "targets": [{"rating_key": "900", "part_id": 2}]}'
```

Set the request's `report_generated_at` to `report.generated_at` from `/api/report` (or the top-level `generated_at` in `plex-duplicates.json`), and `rating_key` and `part_id` to the copy you mean from the same report. A stale timestamp is intentionally refused with `409`. (See the report-cache note above.)

### Web exposure and authentication

The built-in server has no native TLS, multi-user accounts, or password database. Keep it on a trusted network or place it behind a correctly configured TLS reverse proxy. It emits no external assets, escapes Plex-supplied content, and uses a restrictive Content Security Policy; optional enhancement scripts are nonce-scoped.

- The Python default bind is loopback. The Unraid/example configuration binds all interfaces.
- IP-literal and `localhost` Host headers are accepted. Any hostname such as `tower.local` must appear in `WEB_ALLOWED_HOSTS`; hostnames from `WEB_ALLOWED_ORIGINS` are also admitted.
- A browser form must carry a matching `Origin`, or, when `Origin` is missing, a same-origin `Referer`. On a non-loopback bind a form with neither is refused; on a loopback bind it is tolerated. A token-authenticated JSON request may omit `Origin`, but one it sends must match.
- With `WEB_ALLOWED_ORIGINS` empty, that origin must be the request's own direct HTTP origin. A non-empty `WEB_ALLOWED_ORIGINS` replaces that comparison: every listed origin is trusted for browser mutations (still subject to the credential and Host checks), whichever host the request was addressed to. Behind a TLS-terminating reverse proxy, add the external origin such as `https://media.example.com`.
- `X-Forwarded-*` headers are not trusted for Host/origin decisions.
- Service clients refuse redirects to another host, so qBittorrent cookies, Plex tokens, and Radarr/Sonarr API keys stay on the configured host. HTTPS is enforced through a redirect chain only when the configured base URL is `https://`: with an `http://` base, a same-host chain may move between HTTP and HTTPS. Configure HTTPS base URLs where the service supports them. `HTTP_MAX_ATTEMPTS` retries only GET/HEAD reads; qBittorrent login POSTs and Radarr/Sonarr DELETEs are never retried automatically.
- Report and action-history views expose absolute media paths and sizes, and the operations pages expose download paths and log lines. They are LAN-readable by default; `WEB_ACTION_REPORT_AUTH=true` gates the report and the operations pages, and `WEB_ACTION_HISTORY_AUTH=true` gates the history and the Logs page, behind the reclaim credential.
- The read-view auth switches fail closed when actions or the token are missing: the gated views return `403` to everyone, and the server logs a startup warning naming the misconfiguration, so check the log when a report or history view is unexpectedly locked. `/healthz` remains unauthenticated but is still subject to the Host allow-list.

`WEB_ACTION_INLINE_SCRIPT=true` adds nonce-authorized progressive enhancement: select-all/live totals on the reclaim form, which makes no `fetch` or XHR requests, and live regeneration-status polling. Only the in-flight regeneration status page gains a scoped `connect-src 'self'` so its poll can `fetch`; every other page keeps the strict policy. All browser flows continue to work without JavaScript.

<a id="regenerating-the-report-from-the-browser"></a>

### Regenerate from the browser

The application does not schedule Plex reports automatically. Generate them manually, from an external cron/User Scripts schedule, or from the web action below.

When `WEB_ENABLE_ACTIONS=true` and `PLEX_URL`/`PLEX_TOKEN` are available to the web process, the report page shows **Regenerate report**. It uses the same token/session, Host checks, and origin checks as reclaim, but it reads services and deletes no media.

`POST /api/rescan` returns `202` (started) at once while a background thread queries Plex and optional `*arr` services, or `409` if a regeneration is already running. `GET /api/rescan` is an in-memory read that never contacts Plex; it returns `running`, `last_status` (the outcome of the most recently finished run: `succeeded`, `failed`, or `skipped`, the last meaning the report lock was held by another run), `last_message`, `started_at`, and `finished_at`. Until a run has finished, `last_status` is `null`; before any run has started, `started_at` and `finished_at` are `null` too. The browser lands on a status page that refreshes itself without JavaScript until the run finishes. With `WEB_ACTION_INLINE_SCRIPT=true` a live poll updates it instead: a failing poll shows a "still checking…" hint, and after 15 consecutive failures it gives up and navigates to the status page, about a minute when polls fail fast. In a browser that supports `AbortController`, a poll that hangs is aborted at a four-second deadline and counted as a failure, so sustained hangs take about two minutes; without it a hung poll is not timed out and does not advance the count. The [report lock](#generate-a-report) keeps a simultaneous CLI/cron run from duplicating the work where it can be taken. Publication is atomic; a failed regeneration leaves the prior report intact.

```bash
# Trigger (202 started, 409 already running):
curl -X POST http://192.168.1.10:8090/api/rescan \
  -H "X-Action-Token: $WEB_ACTION_TOKEN"

# Poll status (in memory; never contacts Plex):
curl http://192.168.1.10:8090/api/rescan \
  -H "X-Action-Token: $WEB_ACTION_TOKEN"
```

### Action history

`GET /actions` renders recent `web-reclaim:*` rows, newest first; `GET /api/actions` returns them as `{available, actions}`. History stays readable after you turn actions off: with `WEB_ENABLE_ACTIONS=false` and `WEB_ACTION_HISTORY_AUTH=false`, the existing audit can still be inspected (with history auth on, the view needs actions and a token, so it is locked while actions are off). They show the time, backend, status, bytes, original path, and detail for real reclaims and reconciliation. Preview-only dry runs and validation refusals are not recorded as deletes. The reader reuses one long-lived, query-only SQLite connection and caps results at 200; a missing or legacy database returns `available: false`.

### Operations pages (cleanup, extraction, logs)

Three read-only pages cover the cleaner itself. None of them deletes, extracts, or triggers anything, and each states the time its data was read.

- **Cleanup** (`/cleanup`, `/api/cleanup`): the last run from `REPORT_PATH` (start and finish times, counts, dry-run flag, watch roots, warnings, errors and the run's own actions), every orphan candidate with its grace timer (`ORPHAN_GRACE_SECONDS` since first seen) and file-age timer (`MIN_FILE_AGE_SECONDS` since mtime), and the 200 most recent cleaner and extraction actions from the database. A candidate is shown as eligible once both timers pass, the same test the deletion query uses at scan time. A candidate whose mtime is in the future is flagged **future mtime — never eligible** with the earliest time it could become eligible (with a negative `MIN_FILE_AGE_SECONDS`, which can accept it before then, just **future mtime** and its real eligibility time), instead of a countdown that never seems to move. `report_available` reports a usable run file, `report_malformed` one that exists but does not have the shape the service writes, `report_unreadable` one this web process cannot read (permissions, or not a regular file), `state_available` the database, and `available` is true only when the report and the database are both usable; each half renders on its own when the other is missing or malformed. In dry-run mode every cycle records the files it would delete, so the action list repeats.
- **Extraction** (`/extraction`, `/api/extraction`): every archive with its status (extracted, claimed, claim expired, deferred, failed), its claimed and extracted times, size, a **future mtime** flag, and the latest outcome the service recorded with its time and detail message, plus each recorded extracted file and when its protection ends (`EXTRACT_PROTECT_SECONDS` after creation; see [RAR extraction](#rar-extraction) for when protection ends early). The ledger only records claims and completed extractions, so deferred and failed archives come from the outcome the `service` loop last recorded for them. An archive the ledger holds keeps the ledger's status; a deferral or failure recorded after its row (a new download reusing the path, or a dry run's check) is tagged **newer** beside it; the one-shot `extract` command records none. The claim token is never shown. With `EXTRACT_ENABLED=false` the page is hidden from the navigation unless the ledger still holds rows.
- **Logs** (`/logs`, `/api/logs`): this process's recent log lines, newest first, filtered by level and logger-name prefix with a plain GET form. The buffer (`WEB_LOG_BUFFER_LINES`, default 2000) keeps records at `LOG_LEVEL` but never below INFO. It holds only this process's records since it started: the single-container setup (`service` with `WEB_ENABLED=true`) shows everything, a standalone `web` container shows only its own lines, and a restart empties it. The configured credentials (`QBITTORRENT_PASSWORD`, `PLEX_TOKEN`, `RADARR_API_KEY`, `SONARR_API_KEY`, `WEB_ACTION_TOKEN`) are replaced with `[redacted]` before a line is kept, including inside exception text. `docker logs` remains the durable source.

Cleanup and Extraction compute their timers from the web process's own `ORPHAN_GRACE_SECONDS`, `MIN_FILE_AGE_SECONDS` and `EXTRACT_PROTECT_SECONDS`, and each page shows the values it used. In the single-container setup those are the cleaner's; a standalone `web` container must be given the same values as the cleaner, or its eligibility and protection times will not match what the cleaner does. Give it the cleaner's `EXTRACT_ENABLED` too: the Extraction page's banner and its navigation entry follow the web process's own setting. Cleanup and Extraction read the state database through a `mode=ro`, query-only connection that never creates the database or writes a row (SQLite may still create its `-wal`/`-shm` sidecars next to it); a missing database renders an empty state, never a `500`. `WEB_ACTION_REPORT_AUTH=true` gates all three pages together with the report, and `WEB_ACTION_HISTORY_AUTH=true` also gates the Logs page (JSON `403` for the `/api/*` routes, the unlock form for the pages).

## RAR Extraction

With `EXTRACT_ENABLED=true`, each `scan` or `service` cycle discovers RAR sets below the watch roots, integrity-tests them with `lsar`, and extracts them in place with `unar` before orphan deletion. If `EXTRACT_TOOL` cannot be found (a typo in its path, say), the cycle logs an error, skips extraction for that run, and carries on with cleanup, so an eligible orphan archive can be deleted without an extraction attempt: check the service log when extraction rows you expect are missing from `last-run.json`. The published image already contains both tools.

```bash
# Preview integrated extraction and cleanup:
EXTRACT_ENABLED=true DRY_RUN=true unraid-cache-cleaner scan

# Enable integrated extraction and cleanup:
EXTRACT_ENABLED=true DRY_RUN=false unraid-cache-cleaner service

# Run extraction without the qBittorrent cleanup pass:
EXTRACT_ENABLED=true DRY_RUN=false WATCH_PATHS=/data unraid-cache-cleaner extract
```

- Extraction is off by default and honors the main `DRY_RUN` switch. A dry run reports `would_extract` and writes no archive output.
- Successful archives are recorded in SQLite so later cycles do not extract them again. The record matches on the first volume's path and size and the newest discovered volume's mtime (older records without that fingerprint match on path alone): touching a volume can make a later live pass extract the same archive again over edited outputs, and a replacement archive that keeps that metadata is skipped. Identity-aware claims in the shared SQLite store keep a standalone `extract` process and `service` from doing the same work concurrently, provided both use the same `STATE_DB_PATH` and see each archive at the same absolute path (claims are keyed by path, so give every extracting container identical download mount destinations). A claim expires two hours (7,200 seconds) after the start of the extraction pass, not of that archive: the timestamp is taken once before discovery, so time spent on discovery and earlier archives counts. If a pass runs past that, another process can claim a later archive and extract it into the same destination, and the first process's completion may then go unrecorded even though it reports `extracted`: its outputs are protected for that scan only, and the archive can be extracted again.
- Recorded outputs are protected as exact paths in the current cleanup cycle and for up to `EXTRACT_PROTECT_SECONDS` afterward (24 hours by default), giving Radarr/Sonarr time to import them without protecting an entire watch root. If a different archive replaces the original at the same path and extracts successfully, its outputs supersede the earlier record, and a file only the first archive produced loses protection early.
- `name.partNN.rar` and legacy `name.rar` + `name.rNN` sets are treated as one archive. A failed integrity test or an unsettled set is deferred, and reconsidered on a later cycle if it is still there. If `unar` itself fails, the archive is reported `failed` and its claim released, so a later pass retries it if it is still present. A `failed` extraction can leave new or overwritten files in the destination that are not protected (depending on where it failed, for the current scan or at all), so they can be deleted in the same or a later live scan if they are eligible orphans: inspect the destination as well as the archive before a retry. A set is picked up from its lowest-numbered visible volume, which must be part 0 or part 1 (or the plain `.rar`), so a set missing both is not picked up at all until one appears. Neither deferral nor failure protects the archive's volumes from cleanup: an untracked archive that meets the cleanup thresholds can be deleted in the same live scan, before any retry.
- The integrity test is `lsar -test`. Its name is derived by replacing a trailing `unar` in `EXTRACT_TOOL`: when the derived name has no directory part (the default `unar`, and also `./unar`, whose `./` is dropped), `lsar` is looked up on `PATH` separately, so it need not sit beside `unar`; give an absolute `EXTRACT_TOOL` path to use the `lsar` in that same directory. The test is skipped and passes when no name can be derived (an `EXTRACT_TOOL` wrapper whose basename does not end in `unar`) or the derived executable cannot be found (possible on a source install), so a dry run's `would_extract` then says nothing about integrity and a live run finds corruption only while extracting.
- Integrated `scan`/`service` also defers archives beneath a torrent that qBittorrent reports as incomplete, when that torrent's content path is below a watch root. A torrent whose content path is the watch root itself is not used for this check (it would defer the whole root); archives there rely on the other checks below. Standalone `extract` has no qBittorrent client; it relies on explicit `WATCH_PATHS`, `EXTRACT_MIN_AGE_SECONDS`, first-volume detection, and the integrity test.
- `unar` runs in place with force-overwrite enabled and recursive extraction of nested archives disabled. Archive members are listed afterwards, during bookkeeping. The recorded outputs are the newly created files, the files whose size or mtime changed, and the existing files whose path matches a listed member. An overwritten file whose size and mtime come out unchanged is therefore missed, neither protected nor chowned, when the member list cannot be read or when its listed name differs from the name `unar` wrote (a member stored with a literal slash is listed as `sub/deep.mkv` but written on Linux as `sub_deep.mkv`); and in that second case an untouched file that happens to exist at the listed path can be recorded instead. A dry run stops before either step, so its output does not show which existing files an archive would overwrite: if collisions matter, compare the archive's member list (`lsar -no-recursion <archive>`, which lists a nested archive as one file, as `unar` extracts it) with the destination directory yourself before a live run. The listing is a guide, not a guarantee: a member stored with a literal slash can be listed as `sub/deep.mkv` but written by `unar` on Linux as `sub_deep.mkv`. Where overwriting an existing file is unacceptable, extract a copy of the archive into an empty directory first and compare the actual output paths.
- `EXTRACT_OWNER=99:100` performs a best-effort chown of produced files for the common Unraid `nobody:users` ownership. It does not change the container process user.

If you are migrating from an external `rar_extractor.sh` cron, enable this feature, observe a dry run, and remove the old cron so two extractors do not race. The old filename may remain in `EXCLUDED_GLOBS`, but it is no longer required.

<a id="packaging"></a>

## Packaging and Other Install Methods

<a id="hosted-container"></a>

### Published container

GitHub Actions publishes:

```text
ghcr.io/bwbama85/unraid-cache-cleaner:latest
ghcr.io/bwbama85/unraid-cache-cleaner:vX.Y.Z
ghcr.io/bwbama85/unraid-cache-cleaner:sha-<commit>
```

`latest` moves with every push to `main` (those builds are not signed) and with every release tag. A release build pushes its image and tags first and then tries to sign the digest, so a release image can be unsigned for a while, or for good if signing fails; check that the workflow's signing step succeeded and verify the exact digest you deploy. The bundled Unraid template installs `:latest`, so it needs no edit per release; pin a release tag in the template yourself if you want fixed versions. Release tags are SemVer builds; tag signing began with `v1.1.0`. A registry tag can be moved, so pin the image digest when strict reproducibility matters. The current workflow builds the GitHub-hosted runner's Linux/amd64 image and does not declare a multi-platform build.

<a id="docker"></a>

### Docker service

Copy [`.env.example`](.env.example) to a private host file and replace its example credentials and paths. Docker reads that file with `--env-file`; the Python application itself does not automatically load `.env` files.

If you want to use a qBittorrent container name in `QBITTORRENT_URL`, create or reuse a user-defined network and attach qBittorrent to it first:

```bash
docker network create media
docker network connect media qbittorrent
```

```bash
docker run -d \
  --name unraid-cache-cleaner \
  --restart unless-stopped \
  --network media \
  --env-file /opt/unraid-cache-cleaner.env \
  -v /srv/unraid-cache-cleaner:/config:rw \
  -v /srv/downloads:/data:rw \
  ghcr.io/bwbama85/unraid-cache-cleaner:latest service
```

To preview one cleanup scan with the image instead of starting the service, run `scan` once with the same network, env file, and mounts, and force dry-run:

```bash
docker run --rm \
  --network media \
  --env-file /opt/unraid-cache-cleaner.env \
  -e DRY_RUN=true \
  -v /srv/unraid-cache-cleaner:/config:rw \
  -v /srv/downloads:/data:rw \
  ghcr.io/bwbama85/unraid-cache-cleaner:latest scan
```

The `--network media` examples assume qBittorrent is on the same user-defined Docker network and `QBITTORRENT_URL` uses its container name. Otherwise remove the option and set the URL to a host/LAN IP plus qBittorrent's published WebUI port.

To expose the optional web UI from `service`, set `WEB_ENABLED=true` in the env file (`.env.example` ships it `false`), add `-p 8090:8080`, and keep `WEB_BIND_ADDRESS=0.0.0.0`. Here `8090` is an arbitrary unused host port and `8080` must match `WEB_PORT` inside the container. Dockerfile `EXPOSE` metadata does not publish the port on its own.

To run only the read-only report viewer, with no qBittorrent credentials or downloads mount, serve an existing report from `/config` with the `web` command:

```bash
docker run --rm -p 8080:8080 \
  -e WEB_BIND_ADDRESS=0.0.0.0 \
  -v /mnt/user/appdata/unraid-cache-cleaner:/config \
  ghcr.io/bwbama85/unraid-cache-cleaner:latest web
```

A minimal Compose service for the cleaner is equivalent to the `service` example above:

```yaml
services:
  cleaner:
    image: ghcr.io/bwbama85/unraid-cache-cleaner:latest
    container_name: unraid-cache-cleaner
    restart: unless-stopped
    command: service
    env_file:
      - /opt/unraid-cache-cleaner.env
    volumes:
      - /srv/unraid-cache-cleaner:/config:rw
      - /srv/downloads:/data:rw
    networks:
      - media
    # Add only when WEB_ENABLED=true:
    # ports:
    #   - "8090:8080"

networks:
  media:
    external: true
```

The external `media` network must already exist and qBittorrent must also be attached to it. If you use a host/LAN IP in `QBITTORRENT_URL`, remove the Compose `networks` blocks.

Build the current checkout locally with:

```bash
docker build -t unraid-cache-cleaner .
```

<a id="local"></a>

<a id="3-run-a-one-shot-dry-run"></a>

### Source installation

There is no PyPI publishing workflow. Install from a clone with Python 3.9 or newer:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
mkdir -p .local
export STATE_DB_PATH="$PWD/.local/state.sqlite3"
export REPORT_PATH="$PWD/.local/last-run.json"
export PLEX_DUPLICATE_REPORT_PATH="$PWD/.local/plex-duplicates.json"
export HASH_CACHE_PATH="$PWD/.local/hash-cache.sqlite3"
unraid-cache-cleaner --help
```

To preview a single cleanup scan straight from a checkout without installing, with the same overrides and the qBittorrent settings exported:

```bash
DRY_RUN=true PYTHONPATH=src python3 -m unraid_cache_cleaner scan
```

The path overrides avoid the container-oriented `/config` defaults on a normal workstation. Install `unar`/`lsar` locally only if you intend to use extraction or run its real-binary test.

### Unraid

Use the [Quick Start](#quick-start-on-unraid). Additional deployment background is in [docs/unraid.md](docs/unraid.md), and the bundled template is [contrib/unraid-cache-cleaner.xml](contrib/unraid-cache-cleaner.xml); the README is the current reference for newly added options.

## Operations and Troubleshooting

### Verify a healthy cleanup cycle

A running container is not proof that cleanup is succeeding. Service mode logs a failed cycle, sleeps for the poll interval, and tries again while the container remains running.

Verify all three:

1. logs contain a recent `Run complete` summary rather than repeating connection or mount errors;
2. `/config/last-run.json` has a recent timestamp and sensible torrent, watch-root, scanned-file, candidate, and eligible counts; and
3. dry-run actions match files you genuinely expect to be orphaned.

The optional `/healthz` route only checks HTTP-listener liveness. It does not validate qBittorrent, Plex, a cleanup cycle, or report freshness.

### Common problems

| Symptom | Check |
| --- | --- |
| `Name or service not known` for qBittorrent | Put both containers on the same user-defined network, or use the Unraid/LAN IP and published WebUI port |
| No valid watch roots | Confirm the host bind exists and the cleaner's in-container target exactly matches the path qBittorrent reports |
| Live torrent data appears orphaned | Stop at dry-run; compare both containers' mounts and qBittorrent `content_path` values |
| Candidates exist but eligible count is zero | Wait for both `ORPHAN_GRACE_SECONDS` and `MIN_FILE_AGE_SECONDS`; the first observation starts the grace clock |
| Web request by hostname returns 403 | Add the hostname, without a scheme, to `WEB_ALLOWED_HOSTS`; direct IP and localhost are accepted automatically |
| Reverse-proxied browser POST returns 403 | Add the external `https://host[:port]` origin to `WEB_ALLOWED_ORIGINS` |
| Viewer is empty or stale | Run/schedule `plex-duplicates`; page GETs do not regenerate reports |
| Regenerate button is absent, or `POST /api/rescan` returns `503` | Enable actions and provide the web process with `PLEX_URL` and `PLEX_TOKEN` |
| Hashing is skipped or shows `unhashable` | Verify the exact Plex-path-to-cleaner-path map, media mount, read permission, current file size, regular-file type, and stacked layout |
| Extraction remains deferred | Check archive age, first volume, integrity, and—in integrated mode—qBittorrent completion state |
| Permission denied | Confirm `/config` and every mutating target are read/write; hashing alone only needs media read access |

<a id="non-destructive-diagnostic-scripts"></a>

### Diagnostic scripts

The repository contains three host-side scripts, not copied into the container image. `inspect-mounts.sh` and `diagnose-unraid.sh` are read-only toward watched media. `fresh-check.sh` runs the container's own `scan`. It proceeds when the container's `DRY_RUN`, lowercased, is empty, `true`, `1`, `yes`, or `on`, treats a failed lookup as empty, and refuses any other value (including one with surrounding spaces, which the service itself would accept). So if the lookup fails on a container set to `DRY_RUN=false`, it can run a live scan and delete eligible files. When you need a guaranteed preview, use the one-shot `docker run --rm ... -e DRY_RUN=true ... scan` command under [Docker service](#docker-service) instead. Clone/download the repository on the Unraid host, then run them from `scripts/`. The example requires host `git`; `fresh-check.sh` also requires host `python3` and updates the cleaner's dry-run state/report.

| Script | Purpose |
| --- | --- |
| `inspect-mounts.sh` | Compare cleaner/qBittorrent networks and `/data` host sources |
| `diagnose-unraid.sh` | Compare current qBittorrent torrents with delete actions in an existing cleanup report |
| `fresh-check.sh` | Force a fresh scan, summarize would-delete paths, and inspect hardlink counts. It runs the container's own `scan`, so it inherits the container's `DRY_RUN`; it proceeds on an empty, `true`, `1`, `yes`, or `on` value (lowercased), treats a failed lookup as empty, and refuses anything else. For a guaranteed preview use the one-shot `docker run --rm ... -e DRY_RUN=true ... scan` example under [Docker service](#docker-service) |

```bash
git clone https://github.com/BWBama85/unraid-cache-cleaner.git
cd unraid-cache-cleaner/scripts
CLEANER=unraid-cache-cleaner QBIT=qbittorrent bash inspect-mounts.sh
CONTAINER=unraid-cache-cleaner bash diagnose-unraid.sh
CONTAINER=unraid-cache-cleaner bash fresh-check.sh
```

These scripts are diagnostic aids, not a substitute for reviewing the full report. `fresh-check.sh` attempts a fresh scan but carries on if the scan fails (for example, qBittorrent unreachable) and then reads the previous `last-run.json`; confirm the scan succeeded and check the report's timestamp before trusting its would-delete list. `inspect-mounts.sh` assumes the conventional `/data` destination, and `diagnose-unraid.sh` needs an existing `last-run.json`.

### Upgrades, backups, and rollback

- Back up the entire `/config` directory with the container stopped before a major upgrade or downgrade, plus any state, report or cache path you moved outside it (see [Persistent data](#persistent-data)).
- On Unraid, use the Docker update flow to pull and recreate the image. Refreshing the XML template does not automatically add newly introduced optional variables to an already-saved container; add desired opt-ins in **Edit Container**.
- With Docker/Compose, pull the chosen image and recreate the container while preserving the same mounts and environment configuration.
- Pin a release tag for predictable upgrades or a digest for strict reproducibility. To roll back, recreate with the previous tag/digest and the same `/config`; retain the pre-upgrade backup in case an older version cannot interpret newer state.
- State schema additions are applied automatically on startup. Do not delete `state.sqlite3` merely to update—the database carries the cleanup grace history and audits.

### Releases

Versioning follows [SemVer](https://semver.org/); the git tag is the single source of truth for a release. Pushing a `vX.Y.Z` tag triggers [`publish.yml`](.github/workflows/publish.yml), which builds, pushes, and signs the versioned image. The first release is `v1.0.0`.

Maintainers cut releases with the `/release` Claude Code skill ([`.claude/skills/release/SKILL.md`](.claude/skills/release/SKILL.md)). It runs preflight (on `main`, clean tree, in sync with `origin/main`, CI green on `HEAD`), bumps the version in `pyproject.toml` and `src/unraid_cache_cleaner/__init__.py` (the client `User-Agent` derives from `__version__`), prepends a `CHANGELOG.md` section, commits and annotated-tags on `main`, pushes, and creates the GitHub Release from that changelog section:

```text
/release [patch|minor|major]     # default: patch
/release --version v1.2.0        # explicit version
/release --auto-changelog        # draft the changelog from git log instead of authoring it
/release --dry-run minor         # preview the bump and changelog; no commit, tag, or push
```

The changelog is written by hand by default; `--auto-changelog` uses [`scripts/generate_changelog.py`](scripts/generate_changelog.py), which groups `git log` by conventional-commit type into a draft to refine before committing.

<a id="verifying-the-release-image"></a>

### Verify a signed release

Tagged images from `v1.1.0` onward are signed keylessly with GitHub Actions OIDC. `v1.0.0` is not signed, `latest` is unsigned whenever a `main` build last moved it, and a release image is signed only once its workflow's signing step has succeeded; verify the release tag or digest you deploy. Verify a release tag with [cosign](https://docs.sigstore.dev/):

```bash
cosign verify \
  --certificate-oidc-issuer "https://token.actions.githubusercontent.com" \
  --certificate-identity-regexp "(?i)^https://github\.com/BWBama85/unraid-cache-cleaner/\.github/workflows/publish\.yml@refs/tags/v" \
  ghcr.io/bwbama85/unraid-cache-cleaner:vX.Y.Z
```

A successful verification prints the signed claims and exits `0`; an unsigned image, a tampered one, or one not signed by this repository's publish workflow fails with a nonzero exit.

## Development

The quality gate is the standard-library unittest suite:

```bash
python3 -m compileall -q src tests
python3 -m unittest discover -s tests -v   # or: make test (unittest only)
```

CI runs on Python 3.9, 3.11, and 3.12 on Linux and installs `unar` for the real extraction test. Most tests use local fakes and require no live qBittorrent, Plex, Radarr, or Sonarr services.

Handled CLI outcomes are generally:

| Exit status | Meaning |
| --- | --- |
| `0` | Success, clean shutdown, intentionally skipped concurrent Plex generation, or disabled standalone extraction |
| `2` | qBittorrent/Plex/`*arr` client error (also used by `argparse` for invalid CLI syntax) |
| `3` | Runtime failure such as no usable watch root or failure to start standalone web |

Standalone `extract` exits `0` even when archives failed or were deferred; a scheduler should read the `failed` and `deferred` counts in its `Extract complete` log summary. A set with no first volume (only `movie.part02.rar`, say) is dropped during discovery and appears in neither count. Invalid environment values and unexpected errors may exit nonzero with a traceback. Logs are the authoritative detail.

See [docs/architecture.md](docs/architecture.md) for component design, [CHANGELOG.md](CHANGELOG.md) for release history, and the [issue tracker](https://github.com/BWBama85/unraid-cache-cleaner/issues) for bugs and feature requests. Do not include API keys, tokens, passwords, or private media paths in public issues.

## Project Layout

- `src/unraid_cache_cleaner/`: CLI, cleanup planner/service, API clients, extraction, hashing, duplicate analysis/reporting, state, and web/action code
- `tests/`: unit and integration-style tests using local fakes and temporary files
- `docs/architecture.md`: design and failure-model notes
- `docs/unraid.md`: detailed Unraid deployment and diagnostics
- `contrib/unraid-cache-cleaner.xml`: Unraid container template
- `scripts/`: template installer, diagnostics, and release/changelog helpers
- `.github/workflows/`: CI and GHCR publication/signing

<a id="important-behavior-notes"></a>

## Current Scope and Limitations

- qBittorrent is polled; push events are not used.
- Plex reports are manual, externally scheduled, or browser-triggered; cleanup polling does not automatically generate them.
- The web server is intended for a trusted LAN and has no native TLS or multi-user account system.
- Completed cleanup and media deletes have no quarantine or undo.
- There is no metrics endpoint or Docker health check.
- The published workflow currently targets Linux/amd64 rather than an explicit multi-platform image.

## License

MIT
