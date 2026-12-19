#!/usr/bin/env python3
"""OpenCloud (decomposeds3) offsite backup to Backblaze B2, encrypted with rclone crypt.

Two subcommands, run as two Kubernetes Jobs (see README.md):

  run     Orchestrator (CronJob). Snapshots the metadata PVC, restores the
          snapshot into a throwaway clone PVC, starts the upload Job (from a
          suspended CronJob used as a template) that mounts the clone, waits
          for it, cleans up, pushes run metrics.
  upload  Mounts the clone. Scans the metadata for referenced blobs, syncs the
          RGW bucket to B2, uploads a metadata archive + manifest, verifies the
          result against B2's stored SHA1s (no download), pushes metrics.

Order matters: the snapshot is taken before the blobs are copied, so every
blob the archived metadata refers to is already in B2 (blobs are immutable;
OpenCloud never rewrites one). Blobs deleted later are only hidden in B2 and
kept by the bucket's lifecycle rule for longer than metadata archives live.
"""

import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ENV = os.environ


def env(name, default=None):
    v = ENV.get(name, default)
    if v is None:
        sys.exit(f"missing environment variable {name}")
    return v


def log(msg):
    print(f"{dt.datetime.now(dt.timezone.utc):%Y-%m-%dT%H:%M:%SZ} {msg}", flush=True)


# --------------------------------------------------------------------------
# Metrics (Pushgateway, text format). One grouping key per step, so a failed
# run never wipes the last-success timestamp (each PUT replaces its group).
# --------------------------------------------------------------------------

PREFIX = "opencloud_backup_"
HELP = {
    "last_run_timestamp_seconds": "Start of the last backup run",
    "last_run_success": "1 if the last run completed and every check passed",
    "last_success_timestamp_seconds": "Start of the last fully successful run",
    "last_full_verify_timestamp_seconds": "Start of the last run that content-verified every blob",
    "duration_seconds": "Time spent per phase",
    "transferred_bytes": "Bytes uploaded to B2 per phase",
    "transferred_files": "Files uploaded to B2 per phase",
    "speed_bytes_per_second": "Average upload speed per phase",
    "hidden_files": "Blobs removed from RGW and hidden (kept as old versions) in B2 this run",
    "transfer_errors": "rclone errors per phase",
    "source_objects": "Objects in the RGW bucket",
    "source_bytes": "Bytes in the RGW bucket",
    "remote_objects": "Blob objects in B2 (current versions, decrypted view)",
    "remote_bytes": "Blob bytes in B2 (decrypted sizes)",
    "metadata_nodes": "Nodes in the snapshot's metadata by kind",
    "referenced_blobs": "Blobs referenced by the snapshot's metadata",
    "referenced_bytes": "Bytes referenced by the snapshot's metadata",
    "metadata_archive_bytes": "Size of the metadata archive (before encryption)",
    "referenced_hidden_after_snapshot": "Referenced blobs deleted between snapshot and sync (hidden in B2, still restorable)",
    "check_issues": "Integrity problems found by kind (0 = good)",
    "verified_files": "Files content-verified against B2's stored SHA1 by result",
    "unverifiable_files": "Files too large to have a SHA1 in B2 (size-checked only)",
}


def fmt_metrics(samples):
    """samples: list of (name, labels dict, value)."""
    # A metric's samples must be contiguous in the text format.
    by_name = {}
    for name, labels, value in samples:
        by_name.setdefault(name, []).append((labels, value))
    out = []
    for name, rows in by_name.items():
        out.append(f"# HELP {PREFIX}{name} {HELP.get(name, name)}")
        out.append(f"# TYPE {PREFIX}{name} gauge")
        for labels, value in rows:
            out.append(_sample(name, labels, value))
    return "\n".join(out) + "\n"


def _sample(name, labels, value):
    lab = ",".join(f'{k}="{v}"' for k, v in sorted(labels.items()))
    return f"{PREFIX}{name}{{{lab}}} {float(value)}" if lab else f"{PREFIX}{name} {float(value)}"


def push(step, samples):
    url = ENV.get("PUSHGATEWAY_URL")
    if not url:
        log(f"PUSHGATEWAY_URL unset, metrics for step {step}:\n{fmt_metrics(samples)}")
        return
    target = f"{url.rstrip('/')}/metrics/job/opencloud-backup/step/{step}"
    req = urllib.request.Request(target, data=fmt_metrics(samples).encode(), method="PUT")
    try:
        urllib.request.urlopen(req, timeout=30).read()
    except Exception as e:  # metrics must never fail the backup itself
        log(f"pushing metrics to {target} failed: {e}")


# --------------------------------------------------------------------------
# rclone
# --------------------------------------------------------------------------

def rclone_env():
    """Remotes from env: rgw (S3), b2, and two crypt remotes on top of b2."""
    e = dict(ENV)
    bucket = env("B2_BUCKET")
    prefix = ENV.get("B2_PREFIX", "opencloud").strip("/")
    obscure = lambda s: subprocess.run(["rclone", "obscure", "-"], input=s, capture_output=True,
                                       text=True, check=True).stdout.strip()
    pw, salt = obscure(env("CRYPT_PASSWORD")), obscure(env("CRYPT_SALT"))
    e.update({
        "RCLONE_CONFIG_RGW_TYPE": "s3",
        "RCLONE_CONFIG_RGW_PROVIDER": "Ceph",
        "RCLONE_CONFIG_RGW_ENDPOINT": env("RGW_ENDPOINT"),
        "RCLONE_CONFIG_RGW_ACCESS_KEY_ID": env("RGW_ACCESS_KEY"),
        "RCLONE_CONFIG_RGW_SECRET_ACCESS_KEY": env("RGW_SECRET_KEY"),
        "RCLONE_CONFIG_B2_TYPE": "b2",
        "RCLONE_CONFIG_B2_ACCOUNT": env("B2_KEY_ID"),
        "RCLONE_CONFIG_B2_KEY": env("B2_APP_KEY"),
        # Deletes only hide (the key has no deleteFiles capability anyway);
        # the bucket's lifecycle rule removes hidden versions later.
        "RCLONE_CONFIG_B2_HARD_DELETE": "false",
    })
    for name, sub in (("OCBLOBS", "blobs"), ("OCMETA", "metadata")):
        e.update({
            f"RCLONE_CONFIG_{name}_TYPE": "crypt",
            f"RCLONE_CONFIG_{name}_REMOTE": f"b2:{bucket}/{prefix}/{sub}",
            f"RCLONE_CONFIG_{name}_PASSWORD": pw,
            f"RCLONE_CONFIG_{name}_PASSWORD2": salt,
            f"RCLONE_CONFIG_{name}_FILENAME_ENCRYPTION": "standard",
            f"RCLONE_CONFIG_{name}_DIRECTORY_NAME_ENCRYPTION": "true",
            f"RCLONE_CONFIG_{name}_FILENAME_ENCODING": "base32",
        })
    return e


# B2 stores a whole-file SHA1 only for single-part uploads when the source
# (crypt) has no SHA1 of its own; single-part is allowed up to 5 GB. Files
# above the cutoff are uploaded in parts (each part SHA1-checked by B2 on
# upload) and can only be size-checked afterwards.
CUTOFF = 4600 * 1024 * 1024


def common_flags():
    flags = [
        "--fast-list",
        f"--b2-upload-cutoff={CUTOFF}",
        f"--transfers={ENV.get('TRANSFERS', '4')}",
        f"--checkers={ENV.get('CHECKERS', '16')}",
        "--retries=5",
        "--low-level-retries=20",
    ]
    if ENV.get("BWLIMIT"):
        flags.append(f"--bwlimit={ENV['BWLIMIT']}")
    return flags


def rclone(args, renv, check=True, stats=False):
    """Run rclone; with stats=True return the final stats object from the JSON log."""
    cmd = ["rclone", *args]
    if stats:
        cmd += ["--use-json-log", "--stats=1m", "--stats-log-level=NOTICE", "--log-level=NOTICE"]
    log("$ " + " ".join(cmd))
    out_chunks, last_stats = [], {}
    if stats:
        # sync/copy print nothing on stdout; stderr is the JSON log.
        p = subprocess.Popen(cmd, env=renv, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        for line in p.stderr:
            try:
                j = json.loads(line)
            except ValueError:
                print(line, end="", file=sys.stderr)
                continue
            if "stats" in j:
                last_stats = j["stats"]
                s = last_stats
                log(f"  {s.get('bytes', 0) / 2**30:.2f} GiB, {s.get('transfers', 0)} files, "
                    f"{s.get('speed', 0) / 2**20:.1f} MiB/s, {s.get('errors', 0)} errors")
            elif j.get("level") in ("error", "warning", "notice"):
                log(f"  rclone {j.get('level')}: {j.get('msg', '').strip()}")
    else:
        p = subprocess.Popen(cmd, env=renv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        o, err = p.communicate()
        out_chunks.append(o)
        if err.strip():
            print(err, end="", file=sys.stderr)
    rc = p.wait()
    if check and rc != 0:
        raise RuntimeError(f"rclone {args[0]} failed with exit code {rc}")
    return rc, "".join(out_chunks), last_stats


def avg_speed(st):
    """Average over the whole phase (rclone's own 'speed' is a recent rate)."""
    secs = st.get("elapsedTime") or 0
    return st.get("bytes", 0) / secs if secs else 0


def lsjson(remote, renv):
    rc, out, _ = rclone(["lsjson", "-R", "--files-only", "--fast-list", "--no-modtime", "--no-mimetype", remote],
                        renv, check=False)
    if rc == 3:  # directory not found: nothing uploaded there yet
        return {}
    if rc != 0:
        raise RuntimeError(f"rclone lsjson {remote} failed with exit code {rc}")
    return {o["Path"]: o["Size"] for o in json.loads(out or "[]")}


def read_combined(path):
    """rclone --combined report: '<sym> <path>' per line."""
    res = {}
    p = Path(path)
    if p.exists():
        for line in p.read_text().splitlines():
            if len(line) > 2:
                res.setdefault(line[0], []).append(line[2:])
    return res


# --------------------------------------------------------------------------
# Metadata scan (decomposedfs, messagepack backend)
# --------------------------------------------------------------------------

def pathify(blob_id):
    return "/".join([blob_id[0:2], blob_id[2:4], blob_id[4:6], blob_id[6:8], blob_id[8:]])


def scan_metadata(spaces_dir):
    """Return (referenced {s3 key: size}, node counts by kind)."""
    import msgpack

    referenced = {}
    kinds = {"file": 0, "directory": 0, "revision": 0, "trashed": 0, "space": 0, "other": 0}
    for mpk in Path(spaces_dir).glob("*/*/nodes/**/*.mpk"):
        rel = mpk.relative_to(spaces_dir).parts  # (sp[:2], sp[2:], 'nodes', ...)
        space_id = rel[0] + rel[1]
        try:
            attrs = msgpack.unpackb(mpk.read_bytes(), raw=False)
        except Exception as e:
            raise RuntimeError(f"cannot decode {mpk}: {e}")
        name = mpk.name
        ntype = attrs.get("user.oc.type", b"")
        if ".REV." in name:
            kind = "revision"
        elif ".T." in name:
            kind = "trashed"
        elif ntype == b"1":
            kind = "file"
        elif ntype == b"2":
            kind = "directory"
        elif "user.oc.space.id" in attrs:
            kind = "space"
        else:
            kind = "other"
        kinds[kind] += 1
        blob_id = attrs.get("user.oc.blobid", b"").decode()
        if blob_id:
            size = int(attrs.get("user.oc.blobsize", b"0") or 0)
            # Empty files have a blob id but OpenCloud stores no object for them.
            if size > 0:
                referenced[f"{space_id}/{pathify(blob_id)}"] = size
    return referenced, kinds


# --------------------------------------------------------------------------
# upload
# --------------------------------------------------------------------------

def cmd_upload():
    started = time.time()
    snap = Path(env("SNAPSHOT_DIR", "/snapshot"))
    scratch = Path(env("SCRATCH_DIR", "/scratch"))
    rgw_bucket = env("RGW_BUCKET", "opencloud")
    full_verify = ENV.get("FULL_VERIFY") == "1" or dt.date.today().day == int(ENV.get("FULL_VERIFY_DAY", "1"))
    renv = rclone_env()
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")
    m, issues, ok = [], {}, True

    def phase(name, t0):
        m.append(("duration_seconds", {"phase": name}, time.time() - t0))

    try:
        # 1. What the snapshot needs.
        t0 = time.time()
        referenced, kinds = scan_metadata(snap / "data/storage/users/spaces")
        for k, v in kinds.items():
            m.append(("metadata_nodes", {"kind": k}, v))
        m.append(("referenced_blobs", {}, len(referenced)))
        m.append(("referenced_bytes", {}, sum(referenced.values())))
        log(f"metadata: {kinds}, {len(referenced)} blobs referenced, {sum(referenced.values()) / 2**30:.2f} GiB")
        phase("scan", t0)

        # 2. Blobs: RGW -> B2. Blob keys are unique and never rewritten, so
        # size-only comparison is enough and skips per-object modtime reads.
        t0 = time.time()
        source = lsjson(f"rgw:{rgw_bucket}", renv)
        m.append(("source_objects", {}, len(source)))
        m.append(("source_bytes", {}, sum(source.values())))
        if referenced and not source:
            raise RuntimeError("RGW bucket lists empty but metadata references blobs; refusing to sync")
        if source and not referenced:
            raise RuntimeError("metadata references no blobs but the bucket has objects; metadata layout changed?")
        remote_before = lsjson("ocblobs:", renv)
        # A bad source listing must not hide the whole remote copy.
        max_delete = max(50, len(remote_before) * int(ENV.get("MAX_DELETE_PERCENT", "5")) // 100)
        combined = scratch / "blobs.combined"
        rc, _, st = rclone(["sync", f"rgw:{rgw_bucket}", "ocblobs:", "--size-only", f"--max-delete={max_delete}",
                            f"--combined={combined}", *common_flags()], renv, check=False, stats=True)
        rep = read_combined(combined)
        new_blobs = rep.get("+", []) + rep.get("*", [])
        m += [("transferred_bytes", {"phase": "blobs"}, st.get("bytes", 0)),
              ("transferred_files", {"phase": "blobs"}, st.get("transfers", 0)),
              ("speed_bytes_per_second", {"phase": "blobs"}, avg_speed(st)),
              ("transfer_errors", {"phase": "blobs"}, st.get("errors", 0)),
              ("hidden_files", {}, st.get("deletes", 0))]
        phase("blobs", t0)
        if rc != 0:
            raise RuntimeError(f"blob sync failed (rclone exit {rc}; 7 = --max-delete={max_delete} reached)")

        # 3. Metadata archive + manifest. search/ is a rebuildable index
        # (`opencloud search index --all-spaces`).
        t0 = time.time()
        out = scratch / "out"
        out.mkdir(parents=True, exist_ok=True)
        archive = out / "metadata.tar.zst"
        tar = subprocess.Popen(["tar", "-C", str(snap), "--exclude=./data/search", "-cf", "-", "./data", "./config"],
                               stdout=subprocess.PIPE)
        subprocess.run(["zstd", "-q", "-T0", "-6", "-f", "-o", str(archive)], stdin=tar.stdout, check=True)
        if tar.wait() != 0:
            raise RuntimeError("tar of the snapshot failed")
        sha = hashlib.sha256()
        with archive.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                sha.update(chunk)
        manifest = {
            "created": stamp,
            "archive": archive.name,
            "archive_bytes": archive.stat().st_size,
            "archive_sha256": sha.hexdigest(),
            "nodes": kinds,
            "referenced_blobs": len(referenced),
            "referenced_bytes": sum(referenced.values()),
            "rgw_bucket": rgw_bucket,
            "rgw_objects": len(source),
            "rgw_bytes": sum(source.values()),
            "restore": "rclone copy ocblobs: rgw:<bucket>; untar metadata.tar.zst onto the OpenCloud PVC root "
                       "(data/ = OC_BASE_DATA_PATH, config/ = OC_CONFIG_DIR); then `opencloud search index --all-spaces`",
        }
        (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        m.append(("metadata_archive_bytes", {}, archive.stat().st_size))
        _, _, st = rclone(["copy", str(out), f"ocmeta:{stamp}", *common_flags()], renv, stats=True)
        m += [("transferred_bytes", {"phase": "metadata"}, st.get("bytes", 0)),
              ("transferred_files", {"phase": "metadata"}, st.get("transfers", 0)),
              ("speed_bytes_per_second", {"phase": "metadata"}, avg_speed(st)),
              ("transfer_errors", {"phase": "metadata"}, st.get("errors", 0))]
        phase("metadata", t0)

        # 4. Verification, all against what B2 reports (listing + stored SHA1);
        # nothing is downloaded.
        t0 = time.time()
        # 4a. The archive just uploaded: content check against B2's SHA1.
        cc = scratch / "meta.cryptcheck"
        if archive.stat().st_size > CUTOFF:
            issues["metadata_unverifiable"] = 1
        rc, _, _ = rclone(["cryptcheck", str(out), f"ocmeta:{stamp}", f"--combined={cc}"], renv, check=False)
        r = read_combined(cc)
        issues["metadata_mismatch"] = len(r.get("*", [])) + len(r.get("-", [])) + len(r.get("!", []))
        if len(r.get("=", [])) != 2:  # metadata.tar.zst + manifest.json, nothing else counts as a pass
            issues["metadata_mismatch"] = max(issues["metadata_mismatch"], 1)

        # 4b. Inventory: every RGW object in B2 with the same size, nothing extra.
        remote = lsjson("ocblobs:", renv)
        m.append(("remote_objects", {}, len(remote)))
        m.append(("remote_bytes", {}, sum(remote.values())))
        issues["missing_in_remote"] = sum(1 for k in source if k not in remote)
        issues["size_mismatch"] = sum(1 for k, s in source.items() if k in remote and remote[k] != s)
        issues["extra_in_remote"] = sum(1 for k in remote if k not in source)

        # 4c. Restorability: every blob the archived metadata needs is in B2
        # at the recorded size. A blob deleted from RGW between snapshot and
        # sync is hidden (still restorable) in B2; count it separately.
        missing_ref = [k for k in referenced if k not in remote]
        gone_after_snapshot = [k for k in missing_ref if k not in source]
        issues["referenced_missing"] = len(missing_ref) - len(gone_after_snapshot)
        issues["referenced_size_mismatch"] = sum(1 for k, s in referenced.items() if k in remote and remote[k] != s)
        m.append(("referenced_hidden_after_snapshot", {}, len(gone_after_snapshot)))
        for k in missing_ref[:20]:
            log(f"  referenced blob missing in B2: {k}")

        # 4d. Content: new blobs every run, all blobs on the full-verify day.
        # cryptcheck encrypts the source with each remote file's nonce and
        # compares with B2's stored SHA1; large (multi-part) files have none.
        targets = sorted(source) if full_verify else sorted(set(new_blobs) & set(source))
        checkable = [k for k in targets if source[k] <= CUTOFF]
        m.append(("unverifiable_files", {}, sum(1 for k in source if source[k] > CUTOFF)))
        results = {"match": 0, "differ": 0, "error": 0}
        if checkable:
            lst = scratch / "verify.list"
            lst.write_text("\n".join(checkable) + "\n")
            cc = scratch / "blobs.cryptcheck"
            rc, _, _ = rclone(["cryptcheck", f"rgw:{rgw_bucket}", "ocblobs:", f"--files-from={lst}", "--one-way",
                               f"--combined={cc}", f"--checkers={ENV.get('CHECKERS', '16')}", "--fast-list"],
                              renv, check=False)
            r = read_combined(cc)
            results = {"match": len(r.get("=", [])), "differ": len(r.get("*", [])) + len(r.get("-", [])),
                       "error": len(r.get("!", []))}
            # Every checked file must be accounted for; a cryptcheck that
            # died early (auth, network) must not look like a pass.
            unaccounted = len(checkable) - sum(results.values())
            if unaccounted > 0 or (rc != 0 and not results["differ"] and not results["error"]):
                results["error"] += max(unaccounted, 1)
            for k in (r.get("*", []) + r.get("-", []) + r.get("!", []))[:20]:
                log(f"  content check failed: {k}")
        for k, v in results.items():
            m.append(("verified_files", {"result": k, "mode": "full" if full_verify else "new"}, v))
        issues["content_mismatch"] = results["differ"]
        issues["content_error"] = results["error"]
        phase("verify", t0)

        for k, v in issues.items():
            m.append(("check_issues", {"kind": k}, v))
        bad = {k: v for k, v in issues.items() if v and k not in ("extra_in_remote", "metadata_unverifiable")}
        log(f"checks: {issues}; content {results} ({'full' if full_verify else 'new blobs'})")
        if bad:
            ok = False
            log(f"INTEGRITY PROBLEMS: {bad}")
        elif full_verify:
            push("fullverify", [("last_full_verify_timestamp_seconds", {}, started)])
    except Exception as e:
        ok = False
        log(f"FAILED: {e}")
    m.append(("duration_seconds", {"phase": "upload_total"}, time.time() - started))
    m.append(("last_run_success", {"step": "upload"}, 1 if ok else 0))
    push("upload", m)
    return 0 if ok else 1


# --------------------------------------------------------------------------
# run (orchestrator)
# --------------------------------------------------------------------------

def kubectl(*args, input=None, check=True):
    p = subprocess.run(["kubectl", *args], input=input, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)}: {p.stderr.strip()}")
    return p.stdout


def wait_for(desc, fn, timeout, interval=5):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(interval)
    raise RuntimeError(f"timed out after {timeout}s waiting for {desc}")


def cmd_run():
    started = time.time()
    ns = env("NAMESPACE")
    src_pvc = env("SOURCE_PVC", "opencloud-data")
    snap = env("SNAPSHOT_NAME", "opencloud-backup")
    clone = env("CLONE_PVC", "opencloud-backup-clone")
    template = env("UPLOAD_CRONJOB", "opencloud-backup-upload")
    upload_timeout = int(env("UPLOAD_TIMEOUT_SECONDS", str(3 * 86400)))
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")
    job = f"{template}-{stamp.lower().replace(':', '')}"[:63].rstrip("-")
    m, ok = [("last_run_timestamp_seconds", {}, started)], False
    k = lambda *a, **kw: kubectl("-n", ns, *a, **kw)

    upload_sel = f"app.kubernetes.io/name={template}"

    def cleanup():
        # A finished upload pod still counts as using the clone, so the PVC
        # stays Terminating until the Job and its pod are gone.
        k("delete", "jobs", "-l", upload_sel, "--ignore-not-found", "--cascade=foreground",
          "--wait=true", "--timeout=5m", check=False)
        k("delete", "pvc", clone, "--ignore-not-found", "--wait=true", "--timeout=5m", check=False)
        k("delete", "volumesnapshot", snap, "--ignore-not-found", "--wait=true", "--timeout=5m", check=False)

    try:
        cleanup()  # leftovers from an interrupted run
        t0 = time.time()
        k("apply", "-f", "-", input=json.dumps({
            "apiVersion": "snapshot.storage.k8s.io/v1", "kind": "VolumeSnapshot",
            "metadata": {"name": snap, "labels": {"app.kubernetes.io/part-of": "opencloud"}},
            "spec": {"volumeSnapshotClassName": env("SNAPSHOT_CLASS", "csi-rbd-snapclass"),
                     "source": {"persistentVolumeClaimName": src_pvc}}}))
        size = wait_for("snapshot readyToUse", lambda: (lambda s: s.get("restoreSize") if s.get("readyToUse") else None)(
            json.loads(k("get", "volumesnapshot", snap, "-o", "json")).get("status", {})), 600)
        log(f"snapshot {snap} ready ({size})")
        k("apply", "-f", "-", input=json.dumps({
            "apiVersion": "v1", "kind": "PersistentVolumeClaim",
            "metadata": {"name": clone, "labels": {"app.kubernetes.io/part-of": "opencloud"}},
            "spec": {"accessModes": ["ReadWriteOnce"], "storageClassName": env("CLONE_STORAGE_CLASS", "csi-rbd-sc-ephemeral"),
                     "resources": {"requests": {"storage": size}},
                     "dataSource": {"apiGroup": "snapshot.storage.k8s.io", "kind": "VolumeSnapshot", "name": snap}}}))
        wait_for("clone PVC Bound", lambda: k("get", "pvc", clone, "-o", "jsonpath={.status.phase}") == "Bound", 600)
        m.append(("duration_seconds", {"phase": "snapshot"}, time.time() - t0))
        snap_bytes = json.loads(k("get", "pvc", clone, "-o", "json"))["status"]["capacity"]["storage"]
        log(f"clone {clone} bound ({snap_bytes})")

        k("create", "job", job, f"--from=cronjob/{template}")
        log(f"started upload job {job}")

        def job_done():
            st = json.loads(k("get", "job", job, "-o", "json")).get("status", {})
            for c in st.get("conditions", []):
                if c.get("status") == "True" and c.get("type") in ("Complete", "Failed"):
                    return c["type"]
            return None
        result = wait_for(f"job {job}", job_done, upload_timeout, interval=30)
        log(f"upload job {job}: {result}")
        # Keep the upload log in this Job's log: cleanup deletes the upload pod.
        sys.stdout.write(k("logs", f"job/{job}", "--tail=-1", check=False))
        sys.stdout.flush()
        ok = result == "Complete"
    except Exception as e:
        log(f"FAILED: {e}")
    finally:
        cleanup()
    m.append(("duration_seconds", {"phase": "total"}, time.time() - started))
    m.append(("last_run_success", {"step": "run"}, 1 if ok else 0))
    push("run", m)
    if ok:
        push("success", [("last_success_timestamp_seconds", {}, started)])
    return 0 if ok else 1


if __name__ == "__main__":
    cmds = {"run": cmd_run, "upload": cmd_upload}
    if len(sys.argv) != 2 or sys.argv[1] not in cmds:
        sys.exit(f"usage: {sys.argv[0]} {{{'|'.join(cmds)}}}")
    sys.exit(cmds[sys.argv[1]]())
