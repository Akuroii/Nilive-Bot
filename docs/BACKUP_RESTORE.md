# Backup and verified restore

## What is implemented

- `cogs/backup.py` creates online SQLite backups and runs `PRAGMA integrity_check` on every new primary backup before recording it in `backup_log`.
- If `SECONDARY_BACKUP_DIR` is configured, the copied backup is integrity-checked too. An invalid secondary copy is removed and reported as failed; the verified primary backup remains usable.
- Seven primary and secondary copies are retained by the existing pruning policy (with a bucket configured, a copy is pruned only after its remote content verifies — see below).
- `utils/backup_restore.py` provides read-only verification and an explicitly targeted restore. `scripts/restore_backup.py` is the operator CLI. Restores refuse to target the live database or its `-wal`/`-shm`/`-journal` sidecars under any spelling, even with `--force`.

## Restore procedure

1. Stop the bot and Dashboard. Do not restore while either process can write to the destination database.
2. Choose the backup and destination explicitly. The CLI has no default production path.
3. Optionally restore to a new directory first and inspect it. To replace an existing destination, add `--force`.

```bash
python3 scripts/restore_backup.py \
  --backup /app/data/backups/nero_backup_EXAMPLE.db \
  --dest /app/data/restored/nero.db \
  --confirm-stopped
```

The command verifies the source, copies it through SQLite's online backup API into a temporary file in the destination directory, verifies that copy, and only then atomically replaces the destination. It refuses source/destination identity, accidental overwrite without `--force`, and any restore not explicitly confirmed after shutdown.

## Guarantees and limits

- A verified restore establishes SQLite structural integrity, not application-level semantic correctness or Discord state reconciliation.
- Restoring an older snapshot rolls back all database-backed state after that snapshot. Review the operational impact before starting services.
- Backups on the same volume do not protect against loss of that volume. Use the off-volume bucket (below) and/or `SECONDARY_BACKUP_DIR` on independent storage, and test access to it.
- Automated regression tests create and restore only temporary databases. No production restore or recovery is performed by this change.

## If a restore is killed mid-run

An interrupted restore leaves a `<db>.restore-journal.json` next to the database.
Do NOT start the bot or dashboard in that state: `init_db()` would create a fresh
empty database. Re-run the same `scripts/restore_backup.py` command first; it
detects the journal, rolls the old database (main, WAL and SHM) back into place,
and then proceeds.

## Off-volume backups (Railway Bucket)

`cogs/backup.py` can also copy every verified backup to a Railway Bucket (S3 API) via `utils/backup_remote.py`. It is **off until `BACKUP_S3_*` is set**; unset, behaviour is unchanged.

### What happens on each backup (daily loop, `/backup_now`, dashboard button)

1. Another run in progress (any thread/process) → refused (`BackupInProgress`), nothing changes.
2. Free-space guard: refuse if the volume (the filesystem holding the backup directory — the bucket is *not* local disk) would be left with less than `BACKUP_MIN_FREE_MB` (default 32) after the backup. A full volume breaks the live database, so skipping a backup is the lesser harm. Nothing is deleted by the guard itself; however, before refusing, any safe (content-verified) pruning is attempted so cleanup is never blocked by a low-space refusal. Malformed values (empty, non-numeric, zero/negative) never crash startup: they fall back to 32 with a `[BACKUP][WARNING]` log line. Only valid positive integers are honored.
3. Online SQLite backup → `PRAGMA integrity_check` → `backup_log` row (as before).
4. Gzip, upload with `Content-MD5`, then verify the stored object: `HEAD` size/ETag/recorded source SHA-256 **and** a streamed re-download whose decompressed bytes must hash to that SHA-256 (bounded memory). Metadata alone never proves the bytes are intact. A key that already holds different content is never overwritten.
5. Only then is the backup reported as off-volume. Upload failure → reported as **FAILED** (Discord message, dashboard 502, `[BACKUP][ERROR]` log line); the local backup stays.
6. Older local backups with no bucket copy are verified and uploaded (this uploads the existing seven on the first run).
7. Retention runs only if the fresh upload appears in a complete listing.

Local pruning (still `KEEP_BACKUPS = 7`) now deletes a file only when the bucket provably holds identical content: before deleting the primary copy, the secondary copy (`SECONDARY_BACKUP_DIR`) or the `backup_log` row, the remote object is streamed back and its decompressed SHA-256 must match the surviving local copy (whichever of primary/secondary still exists). A failed upload, a bucket outage or a half-set configuration therefore never costs a local backup. The price: during a long outage local files accumulate; the free-space guard is what stops the volume from filling.

**Retention trade-off (deliberately unchanged):** keeping the newest 7 backups locally is the fast local recovery path and bounds how much can be lost if the bucket is unreachable. It also means the Volume always carries up to 7 full local backups, so this change does **not** by itself shrink the local footprint below that — Volume relief comes from older history living only in the bucket instead of accumulating locally without bound, and from verified files being prunable promptly. Lowering the local keep-count (e.g. to the newest 2–3, since older copies are verified remotely) is a possible follow-up, but it needs real Volume measurements and an owner decision; it is not changed here.

### When bucket configuration is missing or invalid

- **Nothing set:** off-volume is disabled; behaviour is exactly the pre-bucket local-only behaviour (7 local backups, no remote calls).
- **Partially set / invalid** (e.g. a missing key, a non-HTTPS endpoint): fail-closed. Backups still run locally, are reported as **NOT off-volume** (Discord warning, dashboard 502 with `local_ok: true`, `[BACKUP][ERROR]` logs), and local pruning is suspended entirely. Fix the variables; the next run retries uploads/heals automatically.
- **Bucket unreachable/wrong credentials:** same fail-closed reporting; no local deletion on upload failure, ever. Credentials are read only from environment variables and are scrubbed from all logs/errors.

### Bucket retention (applied only to `<prefix>/backups/nero_backup_*.db.gz`)

| Rule | Value |
|---|---|
| Always keep the newest | 7 backups, whatever their age |
| Keep every backup younger than | 48 hours (bot restarts and manual runs each make one) |
| Then the newest of each UTC day, up to | 14 days |
| Then the newest of each ISO week, up to | 12 weeks |
| Then the newest of each month, up to | 6 months |
| Max deletions per run | 10 |

Never touched: keys that do not match the managed name pattern, anything outside `<prefix>/backups/`, and `<prefix>/historical/`. Railway Buckets have no versioning or object lock, so **do not add a bucket lifecycle rule**: it ages out by modification time and would delete every backup if the bot ever stopped uploading.

### Railway configuration (owner steps; nothing here is done by the code)

1. Production environment → Create → **Bucket** (e.g. `nilive-backups`; pick a region near the service, it cannot be changed later). No lifecycle rule.
2. On service `Nilive-Bot` only (not `Nilive-Bot Copy`) add variables, referencing the bucket's names:

```
BACKUP_S3_ENDPOINT=${{nilive-backups.ENDPOINT}}
BACKUP_S3_BUCKET=${{nilive-backups.BUCKET}}
BACKUP_S3_ACCESS_KEY_ID=${{nilive-backups.ACCESS_KEY_ID}}
BACKUP_S3_SECRET_ACCESS_KEY=${{nilive-backups.SECRET_ACCESS_KEY}}
BACKUP_S3_REGION=${{nilive-backups.REGION}}
```

Optional: `BACKUP_S3_PREFIX` (default `nilive-bot/production/sqlite`; set a different one for any non-production deploy sharing a bucket), `BACKUP_S3_ADDRESSING` (`auto`; use `path` only for a bucket created before Railway's virtual-hosted change), `BACKUP_MIN_FREE_MB` (32).

Where each value comes from: open the bucket's **Credentials** tab in the Railway dashboard (endpoint, S3 bucket name and keys are shown there; for a local workstation `railway bucket credentials` prints the same values). Railway exposes them as variable references you can wire into the service (table above: `ENDPOINT`, `BUCKET`, `ACCESS_KEY_ID`, `SECRET_ACCESS_KEY`, `REGION`). Current buckets use virtual-hosted–style URLs, so the base endpoint from the Credentials tab (e.g. `https://t3.storageapi.dev`) plus `BACKUP_S3_ADDRESSING=auto` is the standard setup; only buckets created before that change may need `path` (the Credentials tab says which style yours uses). The region value Railway hands out is `auto` (signing only; buckets are pinned to their creation region). **Never paste real secrets into docs, tickets or logs** — only variable references. Each Railway environment gets its own bucket instance and credentials, so staging/PR environments cannot touch production objects. No additional Volume is needed for the bucket: it is external object storage reached over the S3 API, while the existing Volume keeps only the live DB and recent local backups.

3. In the bucket's Credentials tab add **read-only credentials**; use those for restore tests from a workstation.

### Monitoring Volume usage

Watch the Volume's used space in the Railway dashboard (service → its Volume) or with `railway metrics --volume`; alerting thresholds are available on plans that offer them. The trend to watch after enabling the bucket is: local backup files plateau at the newest 7 verified copies instead of growing with every run, while bucket storage grows slowly under the retention policy above. Do not claim Volume relief is "solved" from code alone — confirm with those measurements.

### Restore from the bucket

```bash
export BACKUP_S3_ENDPOINT=... BACKUP_S3_BUCKET=... BACKUP_S3_ACCESS_KEY_ID=... BACKUP_S3_SECRET_ACCESS_KEY=...
python3 scripts/backup_bucket.py status
python3 scripts/backup_bucket.py list
# non-destructive validation: downloads to a temp dir, hash + integrity_check, row counts
python3 scripts/backup_bucket.py restore-test --latest --json
# fetch a copy (hashes + gunzip + integrity_check); refuses to write over the live DB path
python3 scripts/backup_bucket.py download --key <prefix>/backups/nero_backup_....db.gz --out /app/data/restored/nero.db
```

`status`/`list` use the read-only credentials safely (they never print keys). Downloads and `scripts/restore_backup.py` both refuse any destination that resolves to the live database **or its `-wal`/`-shm`/`-journal` sidecars** — direct, relative, `..`-traversal and symlinked spellings included — and `--force` cannot bypass that check; it runs before any network/file write (and again before the final replace in downloads). Downloads use a private, randomly named temp directory next to the destination, and without `--force` install with a hard link so an existing file is never overwritten (the destination filesystem must support hard links). Residual risk: a symlink swapped in the instant *between* the last check and the install (TOCTOU), or a hostile process running as the same user, is not defended against; destinations are operator-controlled while services are stopped. Always download to a separate staging directory first.

`download` runs `integrity_check` before writing `--out`, so a failed check leaves an existing file as it was. It also refuses a destination with a non-empty `-wal`, `-shm` or `-journal` beside it, and any such sidecar that is a symlink (even a dangling one or one pointing at an empty file) or not a regular file; links are checked with `lstat` and never followed, and `--force` does not bypass this. `restore_backup.py --force` applies the same type check before it opens any database, then moves the old regular `-wal`/`-shm`/`-journal` aside together with the old database; a non-empty sidecar with no main file beside it is refused rather than deleted. Only one restore can run per destination folder; a second one is refused. Recovery after a killed restore only renames files. If it leaves a `.<name>.restore-*` folder behind, check it and remove it by hand.

Security boundary: these checks do not protect against an account that can write to the destination folder, which can replace the database there directly. Use a folder only the operator can write to.

Known limitations (existing, not addressed by the sidecar validation):

- Restore locking uses `fcntl.flock` and is Unix-only. It is not available on Windows, so run `scripts/restore_backup.py` on Linux/macOS (the production Railway container is Linux).
- The sidecar validation covers only the `-wal`/`-shm`/`-journal` files. A symlinked or dangling *main* destination database file is not validated and remains outside this protection: its behaviour is unchanged. Only the live-database check applies to it, and that check refuses a destination that resolves to the live database or its sidecars. Restore and download to a fresh staging path, not to an existing symlink.

If a restore stops with `Untrusted restore journal`, nothing was changed. The `rollback_dir` named in `<dest>.restore-journal.json` must be a real `.<dest name>.restore-<32 hex>` folder beside the destination, holding regular files only. Inspect both by hand before removing the journal; the old database may still be inside that folder.

Before any production restore: stop the bot **and** dashboard; run `restore-test` (and `--compare` against a known-good local DB) before trusting a bucket copy; restore to a staging path with `scripts/restore_backup.py --confirm-stopped`; verify `integrity_check` and spot-check row counts/content; only then move the staged file into place manually and restart services. An older snapshot rolls back all DB state written after it.

Replacing the production database is still the separate, explicit procedure above (`scripts/restore_backup.py`, services stopped).

### Uploading the existing local and historical snapshots

```bash
# dry run (default): integrity-checks each file and prints the target key
python3 scripts/backup_bucket.py upload-existing /app/data/backups
python3 scripts/backup_bucket.py upload-existing /path/to/pre_migration.db --historical
# add --apply to upload; nothing local is modified or deleted
```
