# ceph-pruner

Frees space on a Ceph pool that holds a media library when the pool nears
nearfull. It watches the pool's fill level on the Ceph mgr's Prometheus
endpoint and, between a HIGH and a LOW watermark, deletes in two stages:

1. **Orphaned torrents** (through Flood): every file under `ORPHAN_DIRS`, not
   hardlinked anywhere else (`nlink == 1`), at least `MIN_SEED_DAYS` old (newest
   file mtime, since rTorrent's own timestamps reset when torrents are re-added),
   and, with `REQUIRE_IMPORTED`, present in Radarr's or Sonarr's import history.
   Never-imported torrents can be the only copy of something.
2. **Library items** from Maintainerr collections whose title starts with
   `COLLECTION_PREFIX` (default `Prune:`). The rule groups decide what may go;
   the pruner ranks by last activity (later of date added and last played in
   Tautulli), oldest first. Selected items are announced in a daily report at
   `REPORT_TIME` and deleted through Maintainerr `GRACE_HOURS` after the first
   report that listed them, if they're still needed then. An item that stops
   being needed for a while keeps its notice period. Maintainerr's Postpone
   delays an item by that many days; Reset restarts its notice period.

CephFS frees deleted files in the background, so bytes deleted in the last
`PENDING_HOURS` count as freed. Notices go to stdout and, if a webhook is
mounted, to Discord: the daily report (only when something is scheduled),
plus deletions, start/stop and Postpone/Reset right away (the same message at
most once a day). `DRY_RUN=true`
(the default) only logs. Stdlib-only Python; state in `/state/state.json`.

## Settings

| Variable | Default | |
|---|---|---|
| `MGR_URLS` | required | Comma-separated mgr `/metrics` URLs (standby mgrs answer empty) |
| `POOL` | required | Pool name, as in `ceph df` |
| `HIGH` / `LOW` | `0.85` / `0.80` | Start / stop at this `ceph_pool_percent_used` |
| `MAX_TIB_PER_RUN` | `1` | Most data deleted per run |
| `INTERVAL` | `900` | Seconds between runs |
| `PENDING_HOURS` | `12` | How long deleted bytes count as "on their way out" |
| `DRY_RUN` | `true` | Log only |
| `ORPHAN_DIRS` | required | Torrent folders that may be removed from; nothing else is touched |
| `MIN_SEED_DAYS` | `60` | Minimum torrent age |
| `REQUIRE_IMPORTED` | `true` | Only torrents Radarr/Sonarr imported |
| `FLOOD_URL`, `FLOOD_USER` | required | Flood base URL, e.g. `https://host/flood` |
| `RADARR_URL`, `SONARR_URL` | required with `REQUIRE_IMPORTED` | Base URLs incl. URL base |
| `MAINTAINERR_URL` | `http://maintainerr:6246` | |
| `COLLECTION_PREFIX` | `Prune:` | |
| `LIBRARY_DIRS` | required | Library roots; items outside them are skipped |
| `TAUTULLI_URL` | required | Tautulli base URL incl. HTTP root |
| `GRACE_HOURS` | `72` | Notice before a library item is deleted |
| `REPORT_TIME` | `12:00` | Daily report of scheduled deletions, local time (set `TZ`) |

Secrets are files (override the paths with `*_FILE` variables):
`/run/secrets/flood_password`, `tautulli_api_key`, `radarr_api_key`,
`sonarr_api_key`, and optionally `discord_webhook`.

Mount the media filesystem read-only at the same path Flood, Plex and the
*arrs use, so file paths line up.
