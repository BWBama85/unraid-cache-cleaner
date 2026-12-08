# Architecture

## Goal

Delete leftover cache/download files that qBittorrent failed to remove, without needing to copy code into the qBittorrent container and without deleting files that still belong to a live torrent.

## Core Design Choices

### Container-first, not plugin-first

This project is designed as an Unraid companion container. That keeps it decoupled from the qBittorrent image, easier to update, and easier to deploy through a Community Applications template.

### qBittorrent is the source of truth

The service polls the qBittorrent WebUI API. If a torrent still exists in qBittorrent, its content remains protected.

### Directory protection beats file matching for active content

The old script matched individual files. That is fragile for RAR and extraction workflows because extracted content may never appear in qBittorrent's tracked file list.

This implementation protects:

- full content directories for multi-file torrents
- the exact file for single-file torrents
- optionally the parent directory for single-file torrents when the torrent lives in its own subdirectory

### Time-based deletion

A file is not deleted the first time it appears orphaned. It must:

1. be outside all protected paths
2. remain untracked for `ORPHAN_GRACE_SECONDS`
3. be older than `MIN_FILE_AGE_SECONDS`

That gives qBittorrent, unpackers, and external movers time to settle before the file is touched.

## Main Components

### `http_client.py`

The shared `urllib` JSON-over-HTTP base (`JsonHttpClient`) that `qbittorrent.py`, `plex.py`, and `arr.py` subclass. It owns opener construction (the fail-closed `HostBoundRedirectHandler` from `http_redirect.py` + the TLS-verify toggle + a User-Agent), the request/read/JSON-decode path, and the `HTTPError`/`URLError`/`OSError` → `*ClientError` taxonomy. A subclass sets `service_name` + `error_class`, supplies its credential via `_auth_headers()` (never in a URL), and overrides an `_on_*_error` hook only where it needs a status-specific message. This is where a cross-cutting fix (redirect-guard policy, connect-timeout tuning, a token-in-logs guarantee) lands once for all three clients.

### `qbittorrent.py`

Minimal authenticated client (subclass of `JsonHttpClient`) for:

- `POST /api/v2/auth/login`
- `GET /api/v2/app/defaultSavePath`
- `GET /api/v2/torrents/info`

Adds a session `CookieJar` (via `_extra_handlers`) and keeps its own `_request` for the form-encoded login POST and one-shot 403 re-authentication.

### `planner.py`

Builds the protection plan:

- exact tracked files
- protected directories
- root collapsing and path normalization

### `scanner.py`

Recursively scans watch roots while skipping protected subtrees and excluded system/temp files.

### `state.py`

Stores the live orphan candidate set in SQLite so the service can apply a grace window across polling cycles.

### `service.py`

Coordinates one scan cycle or an endless polling loop, applies deletion policy, removes empty directories, and writes the latest report.

## Plex duplicate reporting

A separate, **read-only** capability that reports reclaimable disk space from duplicate media. It never deletes. Run it with `unraid-cache-cleaner plex-duplicates`.

### `plex.py`

Minimal token-authenticated Plex Web API client — a `JsonHttpClient` subclass with an `X-Plex-Token` auth header. Fetches library sections and the raw duplicate `Metadata` for a section, paging via `X-Plex-Container-Start/Size`. Also holds `build_duplicate_group`, the pure parser that turns one raw `Metadata` item (`Media → Part`, plus `Guid` external ids) into a `DuplicateGroup`, collapsing a `Media`'s parts under a shared `media_id`.

### `dedupe.py`

Pure, dependency-free analysis over the Plex models — no I/O. It:

- ranks the copies in a group best-first by `(resolution_rank, bitrate, size)`, so a smaller-but-better encode (e.g. 1080p x265 under a 720p copy) is still kept;
- merges stacked parts (copies sharing a Plex `media_id`) into a single logical copy, summing their sizes, so a split-file title is not mistaken for a duplicate — while `rank_copies_with_parts`/`rank_physical_copies` expose the underlying physical part files so the report can show each part's true path and size without changing the analysis math;
- classifies each group as `identical`, `upgrade`, or `mismatch` — where `mismatch` means the copies' file paths carry different `{imdb-…}`/`{tmdb-…}` ids (Plex merged different titles);
- computes reclaimable bytes under the hard safety rule that **mismatch groups are never counted as reclaimable**, and summarizes totals per section (`kind`) and overall.

### `plex_report.py`

The read-only orchestrator (`PlexDuplicateReporter`), mirroring `service.py`'s `run_once → write_report → log_report` shape. It resolves the video sections to scan (explicit `--section`/`PLEX_SECTIONS` ids, or auto-detected movie/TV libraries), fetches and parses each section's duplicates, analyzes them with `dedupe`, then writes a stable `sort_keys` JSON report and renders a reclaimable-sorted table. The renderer is pure (`DuplicateReport → str`), and the reporter takes an injectable `clock` so the JSON is byte-identical across runs on the same input. Stacked multi-part copies are represented faithfully: each JSON copy carries a `parts` array of its physical files and true per-file sizes, and a `mismatch` group's `copies` are the physical parts (unmerged) so the review view surfaces each conflicting file rather than one stack-merged row. The subcommand is wired in `cli.py` (`plex-duplicates`), which builds a `PlexClient` without touching the qBittorrent client or state DB.

### `arr.py` (optional)

An optional Radarr/Sonarr association layer that enriches the report with whether each copy is `*arr`-tracked — so a redundant copy Radarr/Sonarr tracks is flagged as "delete via the `*arr` or it re-downloads", while an untracked copy is confirmed safe. Two thin clients (`RadarrClient`, `SonarrClient`) subclass the shared `JsonHttpClient` base — custom `ArrClientError`, TLS-verify toggle, timeouts, `X-Api-Key` header (never in a URL). `annotate` is a pure transform over analyzed `DuplicateGroup`s. Each tracked file's `*arr` id is captured in the same fetch and attached per physical part (`MediaCopy.arr_file_id`), so the report can serialize it and the action layer can reclaim by id (#61) instead of re-resolving live at delete time; an id that can't be pinned unambiguously stays `None`.

The join differs by kind, because the two id joins are not equally reliable. **Movies** are *id-anchored*: Plex's `tmdb://` guid is the same TMDB id Radarr keys on, so within a group whose id Radarr tracks, the basename-matching copy is `tracked` and the other redundant copies are `untracked` (safe); if the id is absent, not in Radarr, or no basename matches, every copy is `unknown`. **Episodes** match by *basename only*: Plex's episode `Guid`s are episode-level, not the series TVDB id Sonarr keys on, so a copy whose basename Sonarr tracks is `tracked` and any other copy is `unknown` — never falsely `untracked`. The reporter constructs a client only when both its URL and API key are set; an unconfigured layer leaves the report byte-identical to a Plex-only run, and a configured-but-unreachable `*arr` logs a warning and degrades that kind to `unknown` rather than failing the report.

### `web/` (viewer + HTTP wiring)

A package (#115), so a new page is a module plus one route-table entry:

| Module | Responsibility |
| --- | --- |
| `server.py` | `_Handler`, the GET route table (`_GET_ROUTES`: paths, handler, auth gate, optional nav entry — `NAV_ENTRIES` is derived from it), POST dispatch, headers/CSP, `DuplicateReportServer`, `build_server` |
| `security.py` | Pure CSP, CSRF/origin (#63) and Host/DNS-rebinding (#67) policy |
| `viewer.py` | `ReportProvider`/`ActionHistoryProvider`, `file_report_provider`, `DuplicateReportViewer` |
| `operations.py` | `OperationsViewer`: the cleanup (#116), extraction (#117) and logs (#118) payloads, computed against one injected `now` per request |
| `layout.py` | The shell (`_page`): design-token CSS, sidebar/top-bar nav, footers; `NavEntry`/`NavState` |
| `components.py` | Escaping, `_fmt_bytes` + its JS twin `JS_FORMAT_BYTES`, tiles, stat lines, demoted paths |
| `pages/` | One module per page — `duplicates` (report + reclaim flow), `actions` (history), `rescan`, `cleanup`, `extraction`, `logs` each export a renderer, `PATH`, and `NAV` entry; `unlock` holds the locked pages and unlock form, which have no nav entry of their own |

Adding a page is a page module plus one `_GET_ROUTES` entry whose `nav` is the module's
`NAV`. Each `NAV` entry carries an enabled-predicate over `NavState` (is the history
store wired? is a rescan service attached? — read from the server's attached services); the server filters the registry per request
and passes the visible entries to the renderer, which marks its own path
`aria-current="page"`. Nav visibility never decides routing or auth — a hidden page's
route still answers exactly as before. The package `__init__` re-exports the public
names (`build_server`, `file_report_provider`, `DuplicateReportServer`, the renderers) so
`cli.py` and callers keep importing `unraid_cache_cleaner.web`.

The project's **first inbound listener** — every other surface is an outbound
client. A stdlib `ThreadingHTTPServer` + `BaseHTTPRequestHandler` (no
Flask/FastAPI, per the stdlib-only rule) that serves the on-disk
`plex_duplicate_report_path` snapshot as a browsable HTML page (`/`) and a JSON
API (`/api/report`), plus a `/healthz` liveness route and a read-only
action-history view (`/actions` + `/api/actions`). The GET path is rigorously
read-only: it constructs **no** Plex/`*arr`/qBittorrent client and never
regenerates the report — a page load only reads a file the `plex-duplicates`
subcommand (or a cron) already wrote, so it can never fan out to Plex. The GETs that
touch SQLite (the history view, `/cleanup`, `/extraction`, and the Extraction nav check
on every page when `EXTRACT_ENABLED=false`) are SELECTs over
long-lived connections opened `mode=ro` with `PRAGMA query_only` (opened once, reused,
never creating or migrating the DB, each read one transaction so related tables come
from one WAL snapshot), so a page load is a pure SELECT that never checkpoints
(`state._ReadOnlyStore` and its readers `WebActionHistoryReader`, `CleanupStateReader`,
`ExtractionLedgerReader`). The history view and the cleanup page's recent actions are
row-capped (200 by default) and the nav check is short `EXISTS` lookups: one when `extractions` has a row, two when it is empty and the outputs table is absent (a pre-#41 schema), and three when it is empty and the outputs table exists; the candidate, archive and
output lists are not capped, and each archive's latest outcome is ranked over the whole
`extract` action history on every request. Those two history views are LAN-readable
by default but can be opt-in gated behind the reclaim credential with
`WEB_ACTION_HISTORY_AUTH=true` (#82) — the handler runs `ReclaimService.authorized`
(token or unlock session) *before* the provider touches SQLite, and fails closed when no
token/service is available (denied to everyone, with a startup warning). The **report**
surface (`/` + `/index.html` + `/api/report`) has the same opt-in gate under
`WEB_ACTION_REPORT_AUTH=true` (#85), evaluated in the same `_resolve` choke point (so GET
and HEAD share it) *before* the viewer reads the report provider, and independent of the
history gate — set both to gate the whole read surface. Because `/` is the page a browser
unlocks through, gating it exposes a no-JS unlock entry point: the 403 page carries a bare
token form posting to `POST /actions/unlock`, which validates the token via
`ReclaimService.authorized` (never reading the report), mints the `ucc_session`, and
`303`-redirects back (`next` is restricted to an allow-list of the gated pages, never an open
redirect). The operations pages `/cleanup`, `/extraction`, `/logs` and their `/api/*` twins sit
behind the same report gate: they expose download paths and log lines, the report's exposure class. Every dynamic response also carries `Cache-Control: no-store` so a shared proxy
cannot replay a cookie-authorized report to an unauthenticated client. The
rendering functions are pure over the report dict, and the report is supplied by
an injectable provider (the default reads the file; tests inject a fake), so the
server is unit-tested end-to-end on an ephemeral port without any network
service. Safety envelope: every Plex-supplied string is HTML-escaped, routes are
explicit (no directory serving/CORS/external assets) under a strict
`Content-Security-Policy` — `default-src 'none'` with scripts blocked entirely, unless the
opt-in `WEB_ACTION_INLINE_SCRIPT=true` admits a single self-contained enhancement script
via a fresh per-response `script-src 'nonce-…'` (no `'unsafe-inline'`, no external `src`).
Two pages carry one: the reclaim form's select-all + live total (#80, no `fetch`/XHR), and
the in-flight report-regeneration status page's live-poll of `GET /api/rescan` (#90), which
reflects completion without the no-JS full-page meta-refresh (a persistent poll failure —
15 consecutive non-2xx/rejected polls, e.g. a lapsed unlock session mid-scan — navigates to
the status/locked page instead of retrying forever, #96; a poll that *hangs* is aborted at
its interval-length deadline via a per-poll `AbortController` so it rejects into that same
budget rather than stalling the chain silently, #100, and the page shows a fixed
`textContent` "still checking…" hint while it degrades, #99). Only that rescan page also
gets a narrowly scoped `connect-src 'self'` so its poll may `fetch` — every other response,
including the report page and the JSON APIs, leaves `default-src 'none'` to block all
fetch/XHR. Both enhancements degrade to their no-JS behavior with scripts disabled (the form
submits; the status page still meta-refreshes, gated behind `<noscript>` so it never competes
with the poll). A missing/truncated/malformed report degrades to an empty-state page rather
than a `500`. When no action layer is attached (the
default), every non-`GET` verb is `405`. Run it standalone with the `web`
subcommand, or fold it into the `service` loop on a daemon thread with
`WEB_ENABLED=true`. To keep concurrent reads safe, both report writers (the Plex report
and the cleaner's `last-run.json`) publish through `fileio.atomic_write_text` (temp file +
`os.replace`), so the viewer never observes a half-written file.

#### Operations pages and the log buffer (#116-#118)

`/cleanup` joins the cleaner's `last-run.json` with every row of the live `candidates`
table and the 200 most recent `delete`/`rmdir`/`extract` `actions` rows; each candidate's grace and file-age timers use the same
two comparisons as `StateStore.get_eligible_candidates`, and a future mtime is flagged
with its earliest eligible time. `/extraction` merges the `extractions` ledger (which only
ever holds `claimed` or `extracted`) with each archive's latest recorded `extract` outcome
over the whole history, because a deferral never claims and a failure releases its claim. The
status is the ledger row's whenever the ledger holds the archive; a deferral or failure
recorded after the row (a replacement download, or a dry run's check, which the actions table
cannot tell apart) is tagged beside it, and the latest recorded outcome of any kind is shown as
an observation. Archives the ledger does not hold take their status from their latest outcome
other than a dry run's `would_extract`. No list is row-capped; the claim
token is never selected. `/logs` reads `logbuffer.RingBufferHandler`, a bounded deque on the root logger
that `cli.configure_logging` installs (after the stderr handler) only for the `web`
command and `service` with `WEB_ENABLED=true`. It formats each record at emit time under
the handler lock and floors at INFO, so the DEBUG access log and request URLs are never
retained; `snapshot()` copies under the same lock. Its filter is a GET form, so that one
response's CSP carries `form-action 'self'` even with actions off.

### `web_actions.py` (action layer, opt-in)

The **first outside-triggered mutation of media**, off unless
`WEB_ENABLE_ACTIONS=true`. `web/server.py` parses the reclaim request (`POST /api/reclaim`
JSON, or the no-JS `POST /actions/reclaim` browser form) into
`{rating_key, part_id}` targets and hands them to `ReclaimService`, which owns the
entire safety envelope and is constructed with injected collaborators (report
provider, filesystem deleter, Radarr/Sonarr clients, audit sink, clock) so every
path is fake-tested without a real socket or disk write. The browser flow is
two-step (#62): the report form posts to `POST /actions/preview`, which runs a
request-scoped forced dry run (`ReclaimService.preview`) and renders a confirmation
page before `POST /actions/reclaim` performs the delete. Authorization for the
browser is an HMAC-signed unlock session (#68) — minted by `mint_session` only after
a real token is accepted, keyed by `WEB_ACTION_TOKEN`, carried as an
`HttpOnly`/`SameSite=Strict` cookie so the confirm submit need not re-paste the
token and the secret never lands in page HTML; when cookies are unavailable the same
signed value rides a hidden `session` form field on the confirm page (#79) — a
cookie-less fallback that is no weaker (identical HMAC, only obtainable from an
already-authenticated preview, and the confirm re-validates every target regardless).
The session lifetime is `WEB_ACTION_SESSION_SECONDS` (#79, default one hour; a
non-positive value falls back to that default), driving both the cookie `Max-Age` and
the signed expiry. The session is deliberately *replay-until-expiry* rather than
single-use (#83): it authorizes being unlocked for the window so follow-up reclaims stay
paste-free — single-use would need new server-side nonce state and regress that UX, while
a captured confirm is already bounded by `SameSite=Strict` + the origin check + the HMAC
credential + the `generated_at` freshness match + per-target re-validation, so a replay
can only delete a copy the fresh report still marks reclaimable. The JSON API stays
token-only via `X-Action-Token` and never consults the cookie or the hidden field. Fail-closed on every
axis: disabled + dry-run by default; a shared `WEB_ACTION_TOKEN` is required
(enabling actions without one refuses every request); on top of the token a
CSRF/origin check scales with the bind address — loopback stays permissive (the
default), but a non-loopback bind requires a browser reclaim *form* to present a
matching `Origin`/`Referer` (a cross-site form POST is refused even without
`Origin`), while the JSON API stays token-only when no `Origin` is sent, and a
`WEB_ALLOWED_ORIGINS` allow-list covers a TLS-terminating reverse proxy;
independently, a `Host`-header allow-list (#67) refuses an unrecognized *hostname* on
every route before it routes — the DNS-rebinding defense that scopes even the
unauthenticated read surface (`/`, `/api/report`, `/actions`) — while always accepting
IP-literal/`localhost` hosts (config-free direct-LAN-by-IP) and the hostnames of
`WEB_ALLOWED_HOSTS` + `WEB_ALLOWED_ORIGINS` (`X-Forwarded-*` is never trusted); targets
are resolved only against a *fresh* server-side report snapshot
(client-supplied path/association/size/backend are never trusted) and a stale
`generated_at` is a `409`; the keeper, `mismatch` groups, and `unknown`
associations are refused; one lock serializes snapshot → validate → delete →
audit. Routing is by association — an `untracked` copy is a filesystem delete
(only when `WEB_MEDIA_PATH_MAP` resolves the Plex path to a *mounted* container
file, re-`lstat`'d for a matching size and a regular non-symlink file under the
media root — TOCTOU), a `tracked` copy is a Radarr/Sonarr `DELETE` by the `*arr`
file id the report records for it (#61), re-validated by a single by-id `GET`
immediately before the delete — refused on a 404 or a current-basename mismatch
(`*arr`-side drift), and refused with a regenerate hint if the report predates the
serialized id (no full-library fan-out). A stacked copy's parts are all
prevalidated before any is deleted; a filesystem copy is then removed with a
two-phase move — every part is staged aside (an in-place rename to a
`*.uncc-reclaim` sibling, atomic within the directory) and only unlinked once all
parts stage, so a mid-operation failure rolls the staged parts back with nothing
deleted (a `*arr` delete cannot be rolled back, so its parts are deleted
independently and a mid-delete failure is surfaced as a `partial` error). Every
real delete (or partial failure) is persisted via `ActionRecord` in the SQLite
`actions` table, always under the original media path.

The two-phase rollback is in-process only, so two residues can outlive it: a crash
mid-move, and a post-commit purge failure (a later part left staged after an earlier
unlink already committed — enumerated as explicit committed-leftover audit rows rather
than left silent). `ReclaimService.reconcile_staging` reconciles both. It runs at web
startup (under the reclaim lock, before the socket serves) over the mapped media
roots: a sibling whose original is **present** is **removed** (deferred under dry-run),
and an ambiguous sibling — a symlink, or a name near `NAME_MAX` that can't be
reconstructed un-truncated — is left in place and audited `skipped`. A sibling whose
original is **missing** is disambiguated by the `actions` audit trail (#74): both the
crash-mid-move and the post-commit purge windows land as "original missing", so the
filesystem alone can't tell them apart. The sweep looks up the recent `web-reclaim:*`
rows for that path and **removes** the sibling only when the trail carries a distinct
committed-leftover marker for that exact staging path (proving an earlier part already
committed and the marker hasn't been consumed by a prior sweep) — completing the
interrupted delete; otherwise it **restores** the file (crash-mid-move recovery). The
marker is deliberately distinct from the zero-commit rollback-orphan message, so the
"left staged" case where nothing was deleted and the staged file is the only surviving
copy is always restored, never removed. Fail-closed: no lookup wired, no/ambiguous
evidence, or a lookup failure all fall through to restore. The lookup is a bounded,
`ix_actions_path`-indexed read; its outcomes land in the same `actions` table under a
distinct `web-reclaim:reconcile` action.

### `web_rescan.py` (report regeneration, opt-in)

Regenerating *our* duplicate report from the browser (#77) — a POST-only, authorized
exception to "a GET never reaches Plex". `web/server.py` routes `POST /api/rescan` (JSON) and
the no-JS `POST /actions/rescan` (report-page button) through the same token/unlock gate
and origin/`Host` hardening as a reclaim, then calls `ReportRescanService.trigger`, which
hands the (minutes-long, Plex-fanning) work to a background daemon thread and returns
immediately — the HTTP worker is never pinned. Single-flight is two-layered: an
in-process lock/flag collapses concurrent clicks (a second trigger is `409`), and an
advisory `flock` on a stable `<report>.rescan.lock` sidecar (`report_generation_lock`,
reused by the `plex-duplicates` CLI so a manual run and a web rescan never both fan out)
serializes across processes/containers — the loser records `skipped`. The injected
`regenerate` reuses the reporter's generate→atomic-write sequence, so a failed
generation leaves the previous report untouched (failure-retention); it builds its
Plex/`*arr` clients per run, so no client exists until a rescan runs (preserving the
credential-less viewer). The service holds no reclaim lock — a long scan never blocks a
reclaim request thread. `GET /api/rescan` / `GET /actions/rescan` return the in-memory
status (running / last outcome) and never touch Plex; the browser status page
auto-refreshes while a run is in flight.

## Failure Model

The service fails closed:

- missing credentials stops the run
- missing watch roots stop the run
- files are only removed in non-dry-run mode
- failed deletes are logged and kept in state for later retries

## Current Scope

This version focuses on safe orphan cleanup for qBittorrent download/cache paths. It ships a web viewer for the Plex duplicate report (`web/`) and an opt-in, fail-closed action layer to reclaim duplicates from the browser (`web_actions.py`, `WEB_ENABLE_ACTIONS=true`), but does not yet:

- subscribe to qBittorrent push events
- trigger a Plex *library* rescan from the web UI (the authorized `Regenerate report` action rebuilds this tool's duplicate report, not Plex's library)
- offer an undo/quarantine for a completed delete (a read-only action-history UI exists at `/actions`, backed by the audited `web-reclaim:*` rows, but a delete is not reversible)
- publish metrics

### Opt-in RAR extraction

Module `extractor.py` detects RAR archives under the watch roots, integrity-tests
them via the free `unar`/`lsar` binaries, and extracts them in place so
Radarr/Sonarr can import — the first-party replacement for the external
`rar_extractor.sh` cron. It is **off by default** (`EXTRACT_ENABLED=false`),
honors `DRY_RUN`, and reuses `scan_filesystem` for archive discovery so it
inherits the same symlink-skipping and excluded-glob behavior as the cleaner. The
archive tool is injected via the constructor, so tests pass a fake and
`unrar`/`p7zip` can be adapted later.

Extraction is folded into `CleanerService.run_once`, running **before** the
orphan-deletion pass. Each successful extraction's output files are persisted in
an `extraction_outputs` SQLite table and injected into that cycle's
`ProtectionPlan` as first-party tracked files, so freshly extracted media is
never deletable in the run that created it — or in any run for
`EXTRACT_PROTECT_SECONDS` afterward, which covers the single-file `.rar`,
loose-archive-at-the-watch-root, and torrent-deregistration cases the [directory
protection](#directory-protection-beats-file-matching-for-active-content) model
alone does not. Protection is by **exact file path**, not by directory, so an
archive extracted at the watch root does not protect (and disable cleanup of) the
whole mount. An `extractions` table records claims and completions: a
claim-before-extract guard stops a one-shot `extract` from colliding with a
running `service`, and completed archives are skipped on later cycles. The
standalone `extract` subcommand runs the same engine against `WATCH_PATHS` alone.

