#!/usr/bin/env python3
"""ceph-pruner: frees space on the Ceph media pool when it nears nearfull.

Every INTERVAL seconds:
  1. Read the pool's fill level from the Ceph mgr Prometheus endpoint
     (tries each MGR_URLS entry; the standby mgr answers with an empty body).
  2. Hysteresis: start pruning at HIGH, keep going until LOW.
  3. Deficit = bytes to free to reach LOW, minus bytes deleted in the last
     PENDING_HOURS (CephFS purges deleted files asynchronously, so the pool
     lags behind).
  4. Stage 1 (orphans): torrents whose payload lies entirely under
     ORPHAN_DIRS (Downloads/rtorrent/tv and /movies only; everything else is
     never touched) and whose files all have nlink == 1, i.e. not hardlinked
     into the library any more, and that completed at least MIN_SEED_DAYS ago
     (newest file mtime), and that Radarr/Sonarr imported at some point
     (REQUIRE_IMPORTED). Removed with their data through Flood, oldest first.
     Nobody can watch these, so no grace period.
  5. Stage 2 (library): items in Maintainerr collections whose title starts
     with COLLECTION_PREFIX (the rule groups pick what's eligible). Ranked by
     last activity = max(added, last played) from Tautulli, oldest first.
     Selected items are announced in a daily report at REPORT_TIME and only
     deleted GRACE_HOURS after the report that first listed them. Deletion goes through Maintainerr (POST
     /api/collections/media/handle), which runs the collection's *arr action.
     Their torrents become orphans and are removed by stage 1 later, under the
     same folder and age rules.

DRY_RUN=true (default) only logs. Stdlib only.
"""
from http.cookiejar import CookieJar
import hashlib
import json
import logging
import os
import re
import signal
import sys
import time
import urllib.parse
import urllib.request

log = logging.getLogger("ceph-pruner")


def env(name, default=None, cast=str):
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    if cast is bool:
        return v.lower() in ("1", "true", "yes", "on")
    return cast(v)


CFG = dict(
    mgr_urls=[u for u in env("MGR_URLS", "").split(",") if u],
    pool=env("POOL"),
    high=env("HIGH", 0.85, float),
    low=env("LOW", 0.80, float),
    interval=env("INTERVAL", 900, int),
    pending_hours=env("PENDING_HOURS", 12, float),
    max_bytes_per_run=env("MAX_TIB_PER_RUN", 1.0, float) * 2**40,
    dry_run=env("DRY_RUN", True, bool),
    state_file=env("STATE_FILE", "/state/state.json"),
    # Flood (stage 1)
    flood_url=(env("FLOOD_URL") or "").rstrip("/"),
    flood_user=env("FLOOD_USER"),
    flood_password_file=env("FLOOD_PASSWORD_FILE", "/run/secrets/flood_password"),
    orphan_dirs=[d.rstrip("/") for d in env("ORPHAN_DIRS", "").split(",") if d],
    min_seed_days=env("MIN_SEED_DAYS", 60, float),
    # only remove torrents Radarr/Sonarr imported at some point (by download id
    # in their history). Never-imported torrents may be the only copy.
    require_imported=env("REQUIRE_IMPORTED", True, bool),
    arrs=[a for a in (
        ("radarr", env("RADARR_URL"), env("RADARR_API_KEY_FILE", "/run/secrets/radarr_api_key")),
        ("sonarr", env("SONARR_URL"), env("SONARR_API_KEY_FILE", "/run/secrets/sonarr_api_key")),
    ) if a[1]],
    # Maintainerr + Tautulli (stage 2)
    maintainerr_url=env("MAINTAINERR_URL", "http://maintainerr:6246").rstrip("/"),
    collection_prefix=env("COLLECTION_PREFIX", "Prune:"),
    library_dirs=[d.rstrip("/") for d in env("LIBRARY_DIRS", "").split(",") if d],
    tautulli_url=(env("TAUTULLI_URL") or "").rstrip("/"),
    tautulli_key_file=env("TAUTULLI_API_KEY_FILE", "/run/secrets/tautulli_api_key"),
    grace_hours=env("GRACE_HOURS", 72, float),
    report_time=env("REPORT_TIME", "12:00"),  # local time (TZ) of the daily report
    discord_webhook_file=env("DISCORD_WEBHOOK_FILE", "/run/secrets/discord_webhook"),
)

TIB = 2**40


def fmt(b):
    return f"{b / TIB:.2f} TiB" if abs(b) >= TIB / 10 else f"{b / 2**30:.1f} GiB"


def read_secret(path):
    try:
        with open(path) as f:
            return f.read().strip() or None
    except OSError:
        return None


def http(method, url, data=None, headers=None, opener=None, timeout=60):
    body = None
    headers = {"User-Agent": "ceph-pruner/1.0", **(headers or {})}
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    with (opener or urllib.request.build_opener()).open(req, timeout=timeout) as r:
        raw = r.read()
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return raw.decode(errors="replace")


# ---------------------------------------------------------------- state

def load_state():
    try:
        with open(CFG["state_file"]) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"active": False, "deleted": [], "selected": {}}


def save_state(st):
    tmp = CFG["state_file"] + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, CFG["state_file"])


NOTIFIED = {}  # message hash -> ts, persisted in state; set by main()


def notify(msg, dedupe=True):
    """Log, and post to Discord unless the same message went out in the last
    24 h (the dry-run loop would otherwise repeat itself every tick)."""
    log.info("%s", msg)
    hook = read_secret(CFG["discord_webhook_file"])
    if not hook:
        return
    now = time.time()
    for k in [k for k, ts in NOTIFIED.items() if now - ts > 86400]:
        del NOTIFIED[k]
    key = hashlib.sha256(msg.encode()).hexdigest()[:16]
    if dedupe and key in NOTIFIED:
        return
    text = ("[dry-run] " if CFG["dry_run"] else "") + msg
    chunks, cur = [], ""
    for line in text.split("\n"):  # Discord limit is 2000 chars per message
        if len(cur) + len(line) + 1 > 1900:
            chunks.append(cur)
            cur = ""
        cur += ("\n" if cur else "") + line[:1900]
    chunks.append(cur)
    try:
        for c in chunks:
            http("POST", hook, {"username": "ceph-pruner", "content": c})
        NOTIFIED[key] = now
    except Exception as e:  # never fail a run because of Discord
        log.warning("discord webhook failed: %s", e)


# ---------------------------------------------------------------- ceph

METRIC_RE = re.compile(r'^(ceph_pool_(?:metadata|stored|max_avail|percent_used))\{([^}]*)\}\s+(\S+)$')


def pool_usage():
    for url in CFG["mgr_urls"]:
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                text = r.read().decode()
        except Exception as e:
            log.debug("mgr %s: %s", url, e)
            continue
        if not text.strip():
            continue  # standby mgr
        vals, pool_id = {}, None
        for line in text.splitlines():
            m = METRIC_RE.match(line)
            if not m:
                continue
            labels = dict(re.findall(r'(\w+)="([^"]*)"', m.group(2)))
            if m.group(1) == "ceph_pool_metadata":
                if labels.get("name") == CFG["pool"]:
                    pool_id = labels.get("pool_id")
            else:
                vals[(m.group(1), labels.get("pool_id"))] = float(m.group(3))
        if pool_id is None:
            raise RuntimeError(f"pool {CFG['pool']} not in {url}")
        stored = vals[("ceph_pool_stored", pool_id)]
        avail = vals[("ceph_pool_max_avail", pool_id)]
        pct = vals[("ceph_pool_percent_used", pool_id)]
        return stored, avail, pct
    raise RuntimeError("no active mgr answered")


# ---------------------------------------------------------------- flood (stage 1)

class Flood:
    def __init__(self):
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
        pw = read_secret(CFG["flood_password_file"])
        if not CFG["flood_user"] or not pw:
            raise RuntimeError("FLOOD_USER / flood password not set")
        http("POST", CFG["flood_url"] + "/api/auth/authenticate",
             {"username": CFG["flood_user"], "password": pw}, opener=self.opener)

    def torrents(self):
        return http("GET", CFG["flood_url"] + "/api/torrents", opener=self.opener)["torrents"]

    def contents(self, h):
        return http("GET", f"{CFG['flood_url']}/api/torrents/{h}/contents", opener=self.opener)

    def delete(self, hashes):
        http("POST", CFG["flood_url"] + "/api/torrents/delete",
             {"hashes": hashes, "deleteData": True}, opener=self.opener)


def under(path, dirs):
    path = os.path.normpath(path)
    return any(path == d or path.startswith(d + "/") for d in dirs)


def imported_download_ids():
    """Upper-case torrent hashes Radarr/Sonarr have ever imported. Raises if
    an *arr can't be read, so stage 1 is skipped rather than run blind."""
    ids = set()
    for name, url, keyfile in CFG["arrs"]:
        key = read_secret(keyfile)
        if not key:
            raise RuntimeError(f"no API key for {name}")
        events = http("GET", f"{url.rstrip('/')}/api/v3/history/since?date=2000-01-01T00:00:00Z&eventType=3",
                      headers={"X-Api-Key": key}, timeout=300)
        ids |= {e["downloadId"].upper() for e in events if e.get("downloadId")}
    return ids


def orphan_torrents(flood):
    """Torrents that may be removed: payload entirely inside ORPHAN_DIRS, not
    hardlinked anywhere else (every file nlink == 1), and older than
    MIN_SEED_DAYS.

    Age is the newest payload file mtime, i.e. when the download finished.
    rtorrent's own timestamps (Flood dateAdded/dateFinished) are NOT used:
    they were reset in bulk when torrents were re-added during the client
    migrations (Nov/Dec 2026). Rechecks and hardlinking don't change mtime.

    With REQUIRE_IMPORTED (default), the torrent must also appear in Radarr's
    or Sonarr's import history: imported once and linked by nothing now means
    the library copy was deleted or replaced on purpose.

    Returns [(completed_ts, size, hash, name)], oldest first.
    """
    now = time.time()
    min_age = CFG["min_seed_days"] * 86400
    imported = imported_download_ids() if CFG["require_imported"] else None
    out = []
    for h, t in flood.torrents().items():
        if t.get("percentComplete", 0) < 100:
            continue
        if imported is not None and h.upper() not in imported:
            continue  # never imported: could be the only copy
        directory = os.path.realpath(t.get("directory") or "/nonexistent")
        if not under(directory, CFG["orphan_dirs"]):
            continue
        files = flood.contents(h) or []
        size, newest, ok = 0, 0, bool(files)
        for f in files:
            p = os.path.realpath(os.path.join(directory, f["path"]))  # Flood: paths relative to d.directory
            if not under(p, CFG["orphan_dirs"]):
                ok = False  # never touch anything outside TV/Movies
                break
            try:
                st = os.lstat(p)
            except FileNotFoundError:
                continue  # already gone; doesn't block the torrent
            except OSError:
                ok = False
                break
            if st.st_nlink > 1:
                ok = False
                break
            size += st.st_size
            newest = max(newest, st.st_mtime)
        if ok and size > 0 and newest and now - newest >= min_age:
            out.append((newest, size, h, t.get("name", h)))
    out.sort()
    return out


# ---------------------------------------------------------------- maintainerr + tautulli (stage 2)

def tautulli(cmd, **params):
    key = read_secret(CFG["tautulli_key_file"])
    q = urllib.parse.urlencode(dict(apikey=key, cmd=cmd, **params))
    return http("GET", f"{CFG['tautulli_url']}/api/v2?{q}", timeout=300)["response"]["data"]


def library_candidates(st):
    """[(last_activity_ts, size, collection_id, media_server_id, title)], oldest first."""
    m = CFG["maintainerr_url"]
    cols = [c for c in http("GET", m + "/api/collections")
            if c["title"].startswith(CFG["collection_prefix"]) and c.get("isActive")]
    if not cols:
        return []
    # last played per item (all users, incl. unfinished); refresh=true, else
    # Tautulli's cached table misses items added since its last scan
    played = {}
    for section in {c["libraryId"] for c in cols}:
        data = tautulli("get_library_media_info", section_id=section, length=100000, refresh="true")
        for r in data["data"]:
            played[str(r["rating_key"])] = int(r.get("last_played") or 0)
    out = []
    now = time.time()
    seen = st.setdefault("add_dates", {})       # key -> collection addDate last seen
    postponed = st.setdefault("postponed", {})  # key -> ts until which it's left alone
    current = set()
    for c in cols:
        for media in http("GET", f"{m}/api/collections/media?collectionId={c['id']}"):
            msid = str(media["mediaServerId"])
            key = f"{c['id']}:{msid}"
            current.add(key)
            # Maintainerr's Postpone / Reset only move the item's addDate in the
            # collection (postpone by N days: addDate += N; reset: addDate =
            # today). Detect the jump and translate it.
            add = to_ts(media.get("addDate"))
            prev = seen.get(key)
            seen[key] = add
            if prev is not None and add > prev + 3600:
                try:
                    name = http("GET", f"{m}/api/media-server/meta/{msid}").get("title") or msid
                except Exception:
                    name = msid
                if add <= now and now - add < 36 * 3600:
                    st["selected"].pop(key, None)  # reset timer: restart the grace period
                    notify(f"{name}: deletion timer reset in Maintainerr: new {CFG['grace_hours']:.0f} h notice from the next daily report")
                else:
                    postponed[key] = now + (add - prev)
                    notify(f"{name}: postponed in Maintainerr until {time.strftime('%Y-%m-%d', time.localtime(postponed[key]))}")
            if postponed.get(key, 0) > now:
                st["selected"].pop(key, None)
                continue
            postponed.pop(key, None)
            try:
                meta = http("GET", f"{m}/api/media-server/meta/{msid}")
            except Exception as e:
                log.warning("no metadata for %s in %s (%s), skipping", msid, c["title"], e)
                continue
            path = meta.get("path") or ""
            if os.path.isfile(path):
                path = os.path.dirname(path)  # movie: count the whole movie folder
            size = folder_size(path)
            if size <= 0:
                log.warning("%s: path %r not under %s or empty, skipping", meta.get("title"), path, CFG["library_dirs"])
                continue
            added = to_ts(meta.get("addedAt"))
            last = max(added, played.get(msid, 0))
            out.append((last, size, c["id"], msid, meta.get("title") or msid))
    # forget items that left the collections (watched, excluded, deleted)
    for d in (seen, postponed):
        for k in [k for k in d if k not in current]:
            del d[k]
    out.sort()
    return out


def to_ts(v):
    if not v:
        return 0
    if isinstance(v, (int, float)):
        return int(v / 1000 if v > 1e11 else v)
    try:
        from datetime import datetime
        return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def folder_size(path):
    """Apparent size of all files under path (hardlinked ones included: their
    torrents get removed afterwards). 0 if path is outside LIBRARY_DIRS."""
    path = os.path.realpath(path) if path else ""
    if not path or not under(path, CFG["library_dirs"]) or path in CFG["library_dirs"]:
        return 0
    total = 0
    for dp, _, fn in os.walk(path):
        for f in fn:
            try:
                total += os.lstat(os.path.join(dp, f)).st_size
            except OSError:
                pass
    return total


def handle_in_maintainerr(collection_id, msid):
    http("POST", CFG["maintainerr_url"] + "/api/collections/media/handle",
         {"collectionId": collection_id, "mediaId": msid}, timeout=600)


# ---------------------------------------------------------------- main loop

def report_due(st, now):
    """True once per day, on the first tick at or after REPORT_TIME (local)."""
    h, m = (int(x) for x in CFG["report_time"].split(":"))
    t = time.localtime(now)
    target = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, h, m, 0, 0, 0, -1))
    if now < target:
        target = time.mktime((t.tm_year, t.tm_mon, t.tm_mday - 1, h, m, 0, 0, 0, -1))
    return st.get("last_report", 0) < target


def tick(st):
    now = time.time()
    # Library items are only announced in the daily report. Mark it done even if
    # this tick doesn't get to stage 2 (nothing to prune right now): new items
    # then wait for tomorrow's report instead of going out at a random hour.
    report = report_due(st, now)
    if report:
        st["last_report"] = now
    stored, avail, pct = pool_usage()
    st["deleted"] = [d for d in st["deleted"] if now - d["ts"] < CFG["pending_hours"] * 3600]
    pending = sum(d["bytes"] for d in st["deleted"])
    target_stored = CFG["low"] * (stored + avail)
    deficit = stored - target_stored - pending
    log.info("pool %s %.1f%% used (stored %s, max avail %s), active=%s, pending purge %s, deficit %s",
             CFG["pool"], pct * 100, fmt(stored), fmt(avail), st["active"], fmt(pending), fmt(max(deficit, 0)))

    if not st["active"] and pct >= CFG["high"]:
        st["active"] = True
        notify(f"{CFG['pool']} at {pct * 100:.1f}% (>= {CFG['high'] * 100:.0f}%), pruning down to {CFG['low'] * 100:.0f}%: need {fmt(deficit)}")
    elif st["active"] and pct <= CFG["low"]:
        st["active"] = False
        st["selected"] = {}
        notify(f"{CFG['pool']} back at {pct * 100:.1f}%, pruning stopped")
    if not st["active"] or deficit <= 0:
        if not st["active"]:
            st["selected"] = {}
        return

    budget = min(deficit, CFG["max_bytes_per_run"])
    freed = 0
    flood = None
    try:
        flood = Flood()
    except Exception as e:
        log.warning("stage 1 skipped: %s", e)

    # Stage 1: orphaned torrents
    try:
        orphans = orphan_torrents(flood) if flood else []
    except Exception as e:
        log.warning("stage 1 skipped: %s", e)
        orphans = []
    if orphans:
        victims = []
        for finished, size, h, name in orphans:
            if freed >= budget:
                break
            victims.append((h, name, size, finished))
            freed += size
        if victims:
            lines = "\n".join(f"- {n} ({fmt(s)}, completed {time.strftime('%Y-%m-%d', time.localtime(f))})" for h, n, s, f in victims)
            notify(f"removing {len(victims)} orphaned torrent(s), {fmt(freed)}:\n{lines}")
            if not CFG["dry_run"]:
                flood.delete([h for h, *_ in victims])
                st["deleted"].append({"ts": now, "bytes": freed, "what": "orphans"})

    if freed >= budget:
        return

    # Stage 2: library items, with grace period.
    # st["selected"]: key -> ts of the daily report that first listed it (0 =
    # not reported yet). Items that drop out of the chosen set while still in
    # a Prune collection keep their entry, so a deficit that wobbles around
    # doesn't restart their notice period; they're only deleted while chosen.
    cands = library_candidates(st)
    chosen, acc = [], freed
    for last, size, cid, msid, title in cands:
        if acc >= budget:
            break
        chosen.append((last, size, cid, msid, title))
        acc += size
    keys = {f"{c[2]}:{c[3]}" for c in cands}
    st["selected"] = {k: v for k, v in st["selected"].items() if k in keys}
    for c in chosen:
        st["selected"].setdefault(f"{c[2]}:{c[3]}", 0)

    grace = CFG["grace_hours"] * 3600
    due = [c for c in chosen if 0 < st["selected"][f"{c[2]}:{c[3]}"] <= now - grace]
    if due:
        lines = "\n".join(f"- {t} ({fmt(s)})" for _, s, _, _, t in due)
        notify(f"deleting {len(due)} library item(s), {fmt(sum(c[1] for c in due))}:\n{lines}")
        if not CFG["dry_run"]:
            done = 0
            for last, size, cid, msid, title in due:
                try:
                    handle_in_maintainerr(cid, msid)
                    done += size
                    st["selected"].pop(f"{cid}:{msid}", None)
                except Exception as e:
                    log.error("maintainerr handle %s (%s) failed: %s", title, msid, e)
            if done:
                st["deleted"].append({"ts": now, "bytes": done, "what": "library"})
            # The torrents these items were hardlinked to are orphans now; stage 1
            # removes them on a later tick, under the same TV/Movies + age rules.

    if not report:
        return
    upcoming = []
    for c in chosen:
        k = f"{c[2]}:{c[3]}"
        if k not in st["selected"]:
            continue  # deleted above
        new = not st["selected"][k]
        if new:
            st["selected"][k] = now
        upcoming.append((st["selected"][k] + grace, new, c))
    if not upcoming:
        return
    upcoming.sort(key=lambda u: (u[0], u[2][0]))
    lines = "\n".join(
        f"- {t} ({fmt(s)}, last activity {time.strftime('%Y-%m-%d', time.localtime(l))}): "
        f"{time.strftime('%a %d %b %H:%M', time.localtime(when))}{' (new)' if new else ''}"
        for when, new, (l, s, _, _, t) in upcoming)
    notify(f"{CFG['pool']} at {pct * 100:.1f}%, {fmt(sum(u[2][1] for u in upcoming))} scheduled for deletion "
           f"unless watched or excluded in Maintainerr:\n{lines}", dedupe=False)


def main():
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    missing = [n for n, v in (("MGR_URLS", CFG["mgr_urls"]), ("POOL", CFG["pool"]),
                              ("ORPHAN_DIRS", CFG["orphan_dirs"]), ("LIBRARY_DIRS", CFG["library_dirs"]),
                              ("FLOOD_URL", CFG["flood_url"]), ("TAUTULLI_URL", CFG["tautulli_url"])) if not v]
    if CFG["require_imported"] and len(CFG["arrs"]) < 2:
        missing.append("RADARR_URL/SONARR_URL (or REQUIRE_IMPORTED=false)")
    if missing:
        sys.exit("missing settings: " + ", ".join(missing))
    log.info("starting, dry_run=%s high=%.2f low=%.2f pool=%s", CFG["dry_run"], CFG["high"], CFG["low"], CFG["pool"])
    once = "--once" in sys.argv
    while True:
        st = load_state()
        NOTIFIED.clear()
        NOTIFIED.update(st.get("notified", {}))
        try:
            tick(st)
        except Exception as e:
            log.exception("tick failed: %s", e)
        st["notified"] = dict(NOTIFIED)
        save_state(st)
        if once:
            return
        time.sleep(CFG["interval"])


if __name__ == "__main__":
    main()
