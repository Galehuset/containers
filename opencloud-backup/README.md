# opencloud-backup

Encrypted offsite backup of OpenCloud (storage driver `decomposeds3`) to
Backblaze B2, with integrity checks and Prometheus metrics (Pushgateway).
Deployed by `kubeinetes/kustomize/opencloud/backup.yaml` in Galehuset/k8s.

OpenCloud keeps file contents as immutable blobs in an S3 bucket (RGW) and the
tree/metadata on a PVC. They only make sense together, so a run:

1. **`run`** (orchestrator CronJob): VolumeSnapshot of the metadata PVC ->
   clone PVC -> starts the upload Job from a suspended CronJob template ->
   waits -> deletes clone + snapshot. Pushes `step=run` metrics and, if all
   went well, `step=success` (`opencloud_backup_last_success_timestamp_seconds`).
2. **`upload`** (mounts the clone at `/snapshot`, scratch at `/scratch`):
   - scans `data/storage/users/spaces/**/*.mpk` for every referenced blob
     (current files, versions `.REV.`, trash `.T.`): `user.oc.blobid` /
     `user.oc.blobsize`, S3 key `<spaceid>/<id[0:2]>/<id[2:4]>/<id[4:6]>/<id[6:8]>/<id[8:]>`;
   - `rclone sync` RGW bucket -> crypt remote `b2:<bucket>/<prefix>/blobs`
     (size-only: blobs are never rewritten). Removed blobs are only *hidden* in
     B2; `--max-delete` stops a bad source listing from hiding the copy;
   - tars `data/` + `config/` (minus the rebuildable `data/search`) with zstd,
     writes `manifest.json` (counts, sha256) and copies both to
     `b2:<bucket>/<prefix>/metadata/<UTC timestamp>/`;
   - verifies, **without downloading anything**:
     - metadata archive: `rclone cryptcheck` against B2's stored SHA1;
     - inventory: every RGW object is in B2 with the same size;
     - restorability: every blob the archived metadata references is in B2 at
       the recorded size;
     - content: `rclone cryptcheck` (encrypts the source with each remote
       file's nonce and compares with B2's SHA1) for blobs uploaded this run,
       and for all blobs on `FULL_VERIFY_DAY` (default the 1st) or with
       `FULL_VERIFY=1`.
   - pushes `step=upload` metrics (and `step=fullverify` after a clean full check).
   Exit code 1 on any failure or integrity problem.

B2 keeps a whole-file SHA1 only for single-part uploads, so the upload cutoff
is raised to 4600 MiB. Larger files are uploaded in parts (B2 checks each
part's SHA1 on upload) and afterwards only size-checked; they are counted in
`opencloud_backup_unverifiable_files`. Mismatches are reported, not repaired:
without a download there is no telling which side is wrong.

## Settings (environment)

| Variable | Default | |
|---|---|---|
| `NAMESPACE` | (required, run) | namespace of the PVC/CronJobs |
| `SOURCE_PVC` | `opencloud-data` | metadata PVC |
| `SNAPSHOT_CLASS` | `csi-rbd-snapclass` | VolumeSnapshotClass |
| `CLONE_STORAGE_CLASS` | `csi-rbd-sc-ephemeral` | StorageClass for the clone (reclaim Delete) |
| `SNAPSHOT_NAME` / `CLONE_PVC` | `opencloud-backup` / `opencloud-backup-clone` | |
| `UPLOAD_CRONJOB` | `opencloud-backup-upload` | suspended CronJob used as Job template |
| `UPLOAD_TIMEOUT_SECONDS` | 259200 | how long `run` waits for the upload |
| `RGW_ENDPOINT`, `RGW_ACCESS_KEY`, `RGW_SECRET_KEY`, `RGW_BUCKET` | | source |
| `B2_KEY_ID`, `B2_APP_KEY`, `B2_BUCKET`, `B2_PREFIX` (`opencloud`) | | destination |
| `CRYPT_PASSWORD`, `CRYPT_SALT` | | rclone crypt password / password2, plaintext |
| `PUSHGATEWAY_URL` | (unset: print metrics) | e.g. `http://pushgateway.observability.svc:9091` |
| `TRANSFERS` / `CHECKERS` | 4 / 16 | rclone parallelism |
| `BWLIMIT` | | rclone `--bwlimit`, e.g. `50M` or `08:00,20M 23:00,off` |
| `MAX_DELETE_PERCENT` | 5 | max share of remote blobs one sync may hide (min 50) |
| `FULL_VERIFY_DAY` / `FULL_VERIFY` | 1 / | day of month for the full content check / force it |

The B2 application key needs `listBuckets, listFiles, readFiles, writeFiles`
only. Without `deleteFiles` the job (or anyone holding its key) can hide but
never destroy versions; the bucket's lifecycle rules do the deleting.

Crypt settings: `filename_encryption = standard`, `directory_name_encryption
= true`, `filename_encoding = base32`. Restore needs the same password + salt.
