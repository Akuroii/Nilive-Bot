# Backup and verified restore

## What is implemented

- `cogs/backup.py` creates online SQLite backups and runs `PRAGMA integrity_check` on every new primary backup before recording it in `backup_log`.
- If `SECONDARY_BACKUP_DIR` is configured, the copied backup is integrity-checked too. An invalid secondary copy is removed and reported as failed; the verified primary backup remains usable.
- Seven primary and secondary copies are retained by the existing pruning policy.
- `utils/backup_restore.py` provides read-only verification and an explicitly targeted restore. `scripts/restore_backup.py` is the operator CLI.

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
- Backups on the same volume do not protect against loss of that volume. Configure `SECONDARY_BACKUP_DIR` on independent storage and test access to it.
- Automated regression tests create and restore only temporary databases. No production restore or recovery is performed by this change.

## If a restore is killed mid-run

An interrupted restore leaves a `<db>.restore-journal.json` next to the database.
Do NOT start the bot or dashboard in that state: `init_db()` would create a fresh
empty database. Re-run the same `scripts/restore_backup.py` command first; it
detects the journal, rolls the old database (main, WAL and SHM) back into place,
and then proceeds.
