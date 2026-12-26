"""Off-volume copies of verified SQLite backups in a Railway Bucket (S3 API).

Scope: upload an already integrity-checked local backup, prove the bucket holds
exactly those bytes, apply a conservative retention policy, and download +
verify a copy for restore. Nothing here touches the live database.

Credentials come only from environment variables and never appear in logs,
exceptions or ``repr()``. Every boto3 call is synchronous; async callers use the
``a*`` wrappers (``asyncio.to_thread``).

Bucket layout (``<prefix>`` defaults to ``nilive-bot/production/sqlite``):
    <prefix>/backups/<nero_backup_...db>.gz   managed by retention
    <prefix>/historical/<name>.gz             one-off snapshots; never deleted here

Railway Buckets have no versioning or object lock, so retention is the only
thing standing between a bug and lost recovery points. It therefore:
  * only ever touches keys matching BACKUP_NAME_RE under ``<prefix>/backups/``;
  * always keeps the newest ``min_keep`` objects, whatever their age;
  * runs only after the just-uploaded object was verified AND is seen in a
    complete listing;
  * deletes at most ``max_deletes`` objects per run.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import gzip
import hashlib
import hmac
import os
import re
import shutil
import tempfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

BACKUP_NAME_RE = re.compile(r"^nero_backup_(\d{8})_(\d{6})_([0-9a-f]{8})\.db$")
_CHUNK = 1024 * 1024
_NOT_FOUND = {"404", "NoSuchKey", "NotFound"}


class RemoteConfigError(Exception):
    """Credentials/settings are present but incomplete or invalid."""


class RemoteBackupError(Exception):
    """A bucket operation failed. The message is already scrubbed of secrets."""


# --------------------------------------------------------------------------- config
@dataclass(frozen=True)
class RemoteConfig:
    endpoint: str
    bucket: str
    access_key_id: str = field(repr=False)
    secret_access_key: str = field(repr=False)
    region: str = "auto"
    prefix: str = "nilive-bot/production/sqlite"
    addressing: str = "auto"

    def __repr__(self) -> str:  # explicit: never print key material
        return (f"RemoteConfig(endpoint={self.endpoint!r}, bucket={self.bucket!r}, "
                f"prefix={self.prefix!r}, credentials=<hidden>)")

    @property
    def backups_prefix(self) -> str:
        return f"{self.prefix}/backups/"

    @property
    def historical_prefix(self) -> str:
        return f"{self.prefix}/historical/"


_REQUIRED = ("BACKUP_S3_ENDPOINT", "BACKUP_S3_BUCKET",
             "BACKUP_S3_ACCESS_KEY_ID", "BACKUP_S3_SECRET_ACCESS_KEY")


def load_config(env=None) -> RemoteConfig | None:
    """Return a config, ``None`` if no BACKUP_S3_* variable is set at all, or
    raise RemoteConfigError if the set is partial/invalid (fail closed)."""
    env = os.environ if env is None else env
    values = {k: (env.get(k) or "").strip() for k in _REQUIRED}
    if not any(values.values()) and not any(
            (env.get(k) or "").strip() for k in
            ("BACKUP_S3_REGION", "BACKUP_S3_PREFIX", "BACKUP_S3_ADDRESSING")):
        return None
    missing = [k for k, v in values.items() if not v]
    if missing:
        raise RemoteConfigError("Off-volume backup is partly configured; missing: "
                                + ", ".join(missing))
    parsed = urlparse(values["BACKUP_S3_ENDPOINT"])
    loopback = parsed.hostname in ("127.0.0.1", "localhost", "::1")
    if not parsed.hostname or parsed.scheme not in ("https", "http") or \
            (parsed.scheme == "http" and not loopback):
        raise RemoteConfigError("BACKUP_S3_ENDPOINT must be an https:// URL")
    prefix = (env.get("BACKUP_S3_PREFIX") or "nilive-bot/production/sqlite").strip().strip("/")
    if not prefix or ".." in prefix.split("/") or "//" in prefix:
        raise RemoteConfigError("BACKUP_S3_PREFIX is invalid")
    addressing = (env.get("BACKUP_S3_ADDRESSING") or "auto").strip().lower()
    if addressing not in ("auto", "virtual", "path"):
        raise RemoteConfigError("BACKUP_S3_ADDRESSING must be auto, virtual or path")
    return RemoteConfig(
        endpoint=values["BACKUP_S3_ENDPOINT"].rstrip("/"),
        bucket=values["BACKUP_S3_BUCKET"],
        access_key_id=values["BACKUP_S3_ACCESS_KEY_ID"],
        secret_access_key=values["BACKUP_S3_SECRET_ACCESS_KEY"],
        region=(env.get("BACKUP_S3_REGION") or "auto").strip() or "auto",
        prefix=prefix, addressing=addressing)


# --------------------------------------------------------------------------- plumbing
def _scrub(text: str, cfg: RemoteConfig | None) -> str:
    if cfg:
        for secret in (cfg.secret_access_key, cfg.access_key_id):
            if secret:
                text = text.replace(secret, "***")
    return text


@contextlib.contextmanager
def _sanitized(cfg: RemoteConfig | None):
    """Turn any boto/OS error into a RemoteBackupError without secrets or chained tracebacks."""
    try:
        yield
    except RemoteBackupError:
        raise
    except Exception as exc:  # noqa: BLE001 - deliberate boundary
        raise RemoteBackupError(_scrub(f"{type(exc).__name__}: {exc}", cfg)) from None


def _client(cfg: RemoteConfig):
    import boto3
    from botocore.config import Config
    return boto3.client(
        "s3", endpoint_url=cfg.endpoint, region_name=cfg.region,
        aws_access_key_id=cfg.access_key_id, aws_secret_access_key=cfg.secret_access_key,
        config=Config(
            signature_version="s3v4", s3={"addressing_style": cfg.addressing},
            retries={"max_attempts": 3, "mode": "standard"},
            connect_timeout=10, read_timeout=60,
            # boto3 >= 1.36 adds CRC32 trailers by default; some S3-compatible
            # stores reject them. We send Content-MD5 ourselves instead.
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required"))


def _head(client, cfg: RemoteConfig, key: str):
    from botocore.exceptions import ClientError
    try:
        return client.head_object(Bucket=cfg.bucket, Key=key)
    except ClientError as exc:
        if str(exc.response.get("Error", {}).get("Code")) in _NOT_FOUND:
            return None
        raise


def _hashes(path: str) -> tuple[str, str, int]:
    sha, md5, size = hashlib.sha256(), hashlib.md5(usedforsecurity=False), 0
    with open(path, "rb") as fh:
        while chunk := fh.read(_CHUNK):
            sha.update(chunk)
            md5.update(chunk)
            size += len(chunk)
    return sha.hexdigest(), md5.hexdigest(), size


def _gzip_file(src: str, dst: str) -> None:
    # mtime=0 and no embedded filename: identical input -> identical bytes, so a
    # repeated upload of the same backup is recognisable as a duplicate.
    with open(src, "rb") as fin, open(dst, "wb") as raw, \
            gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=6, mtime=0) as fout:
        shutil.copyfileobj(fin, fout, _CHUNK)


def backup_key(cfg: RemoteConfig, filename: str) -> str:
    return f"{cfg.backups_prefix}{filename}.gz"


def _stream_decompressed_sha256(client, cfg: RemoteConfig, key: str) -> tuple[str, int]:
    """Stream ``key`` back and SHA-256 its *decompressed* content.

    Bounded memory throughout: the body is read in ``_CHUNK`` pieces and
    decompression is capped with ``max_length``. Returns
    ``(src_sha256_hex, compressed_bytes_streamed)``. Raises
    RemoteBackupError on a corrupt/truncated gzip stream; transport errors
    propagate to the caller's _sanitized() boundary. Matching HEAD metadata
    alone never proves the stored bytes are intact — this content check does.
    """
    body = client.get_object(Bucket=cfg.bucket, Key=key)["Body"]
    hasher = hashlib.sha256()
    decompressor = zlib.decompressobj(wbits=31)
    total_compressed = 0
    try:
        while True:
            chunk = body.read(_CHUNK)
            if not chunk:
                break
            chunk = bytes(chunk)
            total_compressed += len(chunk)
            pending = chunk
            while pending:
                try:
                    out = decompressor.decompress(pending, _CHUNK)
                except zlib.error as exc:
                    raise RemoteBackupError(f"Corrupt gzip stream: {exc}") from exc
                if out:
                    hasher.update(out)
                if decompressor.eof:
                    pending = decompressor.unused_data
                    if pending:  # next gzip member
                        decompressor = zlib.decompressobj(wbits=31)
                        continue
                    break
                pending = decompressor.unconsumed_tail
                if not pending and not out:
                    break
    finally:
        close = getattr(body, "close", None)
        if callable(close):
            with contextlib.suppress(Exception):
                close()
    if not decompressor.eof:
        raise RemoteBackupError("Remote object stream is truncated (gzip end marker missing)")
    return hasher.hexdigest(), total_compressed


# --------------------------------------------------------------------------- upload
def upload_backup(cfg: RemoteConfig, local_path: str, *, key: str | None = None) -> dict:
    """Compress + upload ``local_path`` (caller already ran integrity_check) and
    verify the stored object. Never overwrites a key holding different content.

    Returns {"key", "status": "uploaded"|"exists", "size_bytes", "src_sha256"}.
    Raises RemoteBackupError on any failure (including verification mismatch).
    """
    filename = os.path.basename(local_path)
    key = key or backup_key(cfg, filename)
    with _sanitized(cfg):
        src_sha, _, src_size = _hashes(local_path)
        client = _client(cfg)
        # Decide duplicate-vs-conflict from the recorded source checksum BEFORE
        # compressing; a metadata match is then content-verified by streaming.
        existing = _head(client, cfg, key)
        if existing is not None:
            if existing.get("Metadata", {}).get("src-sha256") == src_sha:
                # Metadata matches, but that alone does not prove the stored
                # bytes are the recorded content: stream-verify before
                # reporting this copy as confirmed.
                actual_sha, streamed = _stream_decompressed_sha256(client, cfg, key)
                if streamed != existing["ContentLength"] or \
                        not hmac.compare_digest(actual_sha, src_sha):
                    raise RemoteBackupError(
                        "Existing remote object's content does not match its recorded "
                        "checksum; refusing to trust it")
                return {"key": key, "status": "exists", "size_bytes": existing["ContentLength"],
                        "src_sha256": src_sha}
            raise RemoteBackupError(
                "Refusing to overwrite an existing remote object with different content")
        with tempfile.TemporaryDirectory(prefix="nilive-bk-") as tmp:
            gz_path = os.path.join(tmp, filename + ".gz")
            _gzip_file(local_path, gz_path)
            _, gz_md5, gz_size = _hashes(gz_path)

            with open(gz_path, "rb") as body:
                client.put_object(
                    Bucket=cfg.bucket, Key=key, Body=body, ContentLength=gz_size,
                    ContentMD5=base64.b64encode(bytes.fromhex(gz_md5)).decode(),
                    ContentType="application/gzip",
                    Metadata={"src-sha256": src_sha, "src-size": str(src_size),
                              "integrity": "ok"})

            stored = _head(client, cfg, key)
            if stored is None:
                raise RemoteBackupError("Upload not visible after put (verification failed)")
            if stored["ContentLength"] != gz_size:
                raise RemoteBackupError(
                    f"Remote size {stored['ContentLength']} != local {gz_size}")
            if stored.get("Metadata", {}).get("src-sha256") != src_sha:
                raise RemoteBackupError("Remote checksum metadata mismatch")
            etag = str(stored.get("ETag", "")).strip('"')
            if re.fullmatch(r"[0-9a-f]{32}", etag) and etag != gz_md5:
                raise RemoteBackupError("Remote ETag does not match uploaded content")
            # Definitive check: stream the stored object back and hash the
            # decompressed content. HEAD size/ETag/metadata alone do not
            # prove the bytes the bucket actually holds are intact.
            actual_sha, streamed = _stream_decompressed_sha256(client, cfg, key)
            if streamed != gz_size or not hmac.compare_digest(actual_sha, src_sha):
                raise RemoteBackupError(
                    "Uploaded object's content does not match the local source checksum")
            return {"key": key, "status": "uploaded", "size_bytes": gz_size,
                    "src_sha256": src_sha}


def is_confirmed(cfg: RemoteConfig, local_path: str) -> bool:
    """True only if the bucket provably holds this local file's content.

    Requires ALL of: the object exists, its ``src-sha256`` metadata equals
    the local file's hash, a streamed download decompresses to bytes
    hashing to that same SHA-256, and the streamed compressed size matches
    HEAD ContentLength. Metadata alone NEVER suffices — it can survive
    while the object bytes are corrupted. Used (in cogs/backup.py) to
    decide whether a local file may be pruned; any error raises
    RemoteBackupError via _sanitized() and callers must treat that as
    "not confirmed".
    """
    key = backup_key(cfg, os.path.basename(local_path))
    with _sanitized(cfg):
        client = _client(cfg)
        head = _head(client, cfg, key)
        if head is None or head["ContentLength"] <= 0:
            return False
        expected_sha = _hashes(local_path)[0]
        metadata_sha = head.get("Metadata", {}).get("src-sha256") or ""
        if not hmac.compare_digest(metadata_sha.lower(), expected_sha.lower()):
            return False
        try:
            actual_sha, streamed = _stream_decompressed_sha256(client, cfg, key)
        except RemoteBackupError:
            return False  # corrupt/truncated stored bytes: definitively not confirmed
        return streamed == head["ContentLength"] and \
            hmac.compare_digest(actual_sha, expected_sha)


# --------------------------------------------------------------------------- listing / retention
@dataclass(frozen=True)
class RemoteObject:
    key: str
    name: str
    taken_at: datetime
    size: int


def parse_backup_time(name: str) -> datetime | None:
    m = BACKUP_NAME_RE.match(name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def list_backups(cfg: RemoteConfig) -> tuple[list[RemoteObject], int]:
    """Newest-first managed backups plus a count of unrecognised keys (ignored)."""
    found, ignored = [], 0
    with _sanitized(cfg):
        pages = _client(cfg).get_paginator("list_objects_v2").paginate(
            Bucket=cfg.bucket, Prefix=cfg.backups_prefix)
        for page in pages:
            for obj in page.get("Contents", []):
                name = obj["Key"][len(cfg.backups_prefix):]
                ts = parse_backup_time(name[:-3]) if name.endswith(".gz") and "/" not in name else None
                if ts is None:
                    ignored += 1
                else:
                    found.append(RemoteObject(obj["Key"], name[:-3], ts, int(obj["Size"])))
    found.sort(key=lambda o: (o.taken_at, o.name), reverse=True)
    return found, ignored


@dataclass(frozen=True)
class RetentionPolicy:
    min_keep: int = 7          # newest N are never deleted, whatever their age
    recent_hours: int = 48     # keep every backup this young (restarts/manual runs)
    daily_days: int = 14       # then the newest of each UTC day
    weekly_weeks: int = 12     # then the newest of each ISO week
    monthly_months: int = 6    # then the newest of each calendar month
    max_deletes: int = 10      # hard cap per run


def select_deletions(objects: list[RemoteObject], now: datetime,
                     policy: RetentionPolicy = RetentionPolicy()) -> list[RemoteObject]:
    """Pure function: which objects retention would delete (oldest first)."""
    ordered = sorted(objects, key=lambda o: (o.taken_at, o.name), reverse=True)
    if len(ordered) <= policy.min_keep:
        return []
    keep = {o.key for o in ordered[:policy.min_keep]}
    days, weeks, months = set(), set(), set()
    for o in ordered:  # newest first, so the first hit per bucket is the newest
        age = now - o.taken_at
        iso = o.taken_at.isocalendar()
        day, week, month = o.taken_at.date(), (iso[0], iso[1]), (o.taken_at.year, o.taken_at.month)
        if age <= timedelta(hours=policy.recent_hours):
            keep.add(o.key)
        if age <= timedelta(days=policy.daily_days) and day not in days:
            days.add(day)
            keep.add(o.key)
        if age <= timedelta(weeks=policy.weekly_weeks) and week not in weeks:
            weeks.add(week)
            keep.add(o.key)
        if age <= timedelta(days=31 * policy.monthly_months) and month not in months:
            months.add(month)
            keep.add(o.key)
    doomed = [o for o in reversed(ordered) if o.key not in keep]
    return doomed[:policy.max_deletes]


def apply_retention(cfg: RemoteConfig, *, required_key: str, now: datetime | None = None,
                    policy: RetentionPolicy = RetentionPolicy()) -> dict:
    """Delete per policy, but only if a complete listing contains ``required_key``
    (the object we just verified). Any doubt -> delete nothing."""
    now = now or datetime.now(timezone.utc)
    objects, ignored = list_backups(cfg)
    if required_key not in {o.key for o in objects}:
        raise RemoteBackupError("Retention skipped: freshly uploaded backup not found in listing")
    doomed = select_deletions(objects, now, policy)
    deleted = []
    with _sanitized(cfg):
        client = _client(cfg)
        for obj in doomed:
            if not obj.key.startswith(cfg.backups_prefix) or obj.key == required_key \
                    or not BACKUP_NAME_RE.match(obj.name):
                continue  # defence in depth; select_deletions never yields these
            client.delete_object(Bucket=cfg.bucket, Key=obj.key)
            deleted.append(obj.name)
    return {"listed": len(objects), "ignored": ignored, "deleted": deleted,
            "kept": len(objects) - len(deleted)}


# --------------------------------------------------------------------------- download
def _refuse_stale_sidecars(out_path: str) -> None:
    """Refuse any ``-wal``/``-shm``/``-journal`` that is not an absent or empty
    regular file (checked with ``lstat``; symlinks are never followed)."""
    from utils.backup_restore import UnsafeSidecarError, assert_destination_sidecars_safe
    try:
        assert_destination_sidecars_safe(out_path, refuse_nonempty=True)
    except UnsafeSidecarError as exc:
        raise RemoteBackupError(str(exc)) from None


def download_backup(cfg: RemoteConfig, key: str, out_path: str, *, force: bool = False,
                    live_db_path=None, validate=None) -> dict:
    """Fetch ``key``, verify transport + content checksums, gunzip to ``out_path``.
    Writes via a private temp directory next to the destination; a failed call
    installs nothing at ``out_path``. Without ``force`` an existing destination
    is never overwritten, even one created during the download.
    ``validate(temp_path)`` runs before installing; if it raises, the existing
    destination is left as it was. A non-empty ``-wal``/``-shm``/``-journal``
    beside the destination is refused, because SQLite would apply it to the new
    file; so is any sidecar that is a symlink (even dangling or to an empty
    file) or not a regular file.

    ``out_path`` may never be the live database or a SQLite sidecar
    (``-wal``/``-shm``/``-journal``) under any spelling/symlink, and
    ``force`` cannot bypass that check (enforced before any network or
    file write; see utils.backup_restore).
    """
    try:
        from utils.backup_restore import (
            ProtectedLiveDatabaseError,
            assert_destination_not_live_database,
        )
        out_path = assert_destination_not_live_database(out_path, live_db_path=live_db_path)
    except ProtectedLiveDatabaseError as exc:
        raise RemoteBackupError(str(exc)) from None
    exists_message = f"Destination exists: {out_path} (use force)"
    if os.path.exists(out_path) and not force:
        raise RemoteBackupError(exists_message)
    _refuse_stale_sidecars(out_path)
    parent = os.path.dirname(out_path)
    os.makedirs(parent, exist_ok=True)
    # A private (0700), randomly named directory per call: nobody can pre-plant
    # a symlink at a temp path, and concurrent downloads never share files.
    with _sanitized(cfg), tempfile.TemporaryDirectory(prefix=".nilive-dl-", dir=parent) as tmp:
        gz_tmp = os.path.join(tmp, "download.gz")
        db_tmp = os.path.join(tmp, "download.part")
        client = _client(cfg)
        head = _head(client, cfg, key)
        if head is None:
            raise RemoteBackupError("Remote object not found")
        client.download_file(cfg.bucket, key, gz_tmp)
        _, gz_md5, gz_size = _hashes(gz_tmp)
        if gz_size != head["ContentLength"]:
            raise RemoteBackupError("Downloaded size differs from remote size")
        etag = str(head.get("ETag", "")).strip('"')
        if re.fullmatch(r"[0-9a-f]{32}", etag) and etag != gz_md5:
            raise RemoteBackupError("Downloaded content does not match ETag")
        expected = head.get("Metadata", {}).get("src-sha256")
        if not expected:
            raise RemoteBackupError("Remote object has no recorded checksum; not a managed backup")
        sha = hashlib.sha256()
        # "x" = O_CREAT|O_EXCL: fails on anything already there, symlinks included.
        with gzip.open(gz_tmp, "rb") as fin, open(db_tmp, "xb") as fout:
            while chunk := fin.read(_CHUNK):
                sha.update(chunk)
                fout.write(chunk)
            fout.flush()
            os.fsync(fout.fileno())
        if sha.hexdigest() != expected:
            raise RemoteBackupError("Decompressed content does not match recorded SHA-256")
        if validate is not None:
            validate(db_tmp)
        size = os.path.getsize(db_tmp)
        # Re-check: the destination may have changed while we were downloading.
        assert_destination_not_live_database(out_path, live_db_path=live_db_path)
        _refuse_stale_sidecars(out_path)
        if force:
            os.replace(db_tmp, out_path)
        else:
            try:
                os.link(db_tmp, out_path)  # atomic, and never overwrites
            except FileExistsError:
                raise RemoteBackupError(exists_message) from None
        return {"key": key, "path": out_path, "sha256": expected, "size_bytes": size}


# --------------------------------------------------------------------------- async wrappers
async def aupload_backup(cfg, local_path, *, key=None):
    return await asyncio.to_thread(upload_backup, cfg, local_path, key=key)


async def ais_confirmed(cfg, local_path):
    return await asyncio.to_thread(is_confirmed, cfg, local_path)


async def aapply_retention(cfg, *, required_key, now=None, policy=RetentionPolicy()):
    return await asyncio.to_thread(apply_retention, cfg, required_key=required_key,
                                   now=now, policy=policy)
