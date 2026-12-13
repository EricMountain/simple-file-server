#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = ["boto3>=1.44"]
# ///
"""Incremental one-way sync of a local tree to the site bucket.

A local SQLite cache records what was last uploaded (size, mtime, sha256), so a
run only stats the tree and touches S3 for files that changed: no bucket listing,
unlike `aws s3 sync`. A file whose mtime changed but whose content didn't is not
re-uploaded. Deleted local files are deleted remotely: the local tree is the
reference, and the bucket is a mirror, not a backup.

After syncing it writes _index/manifest.json, which the browser app reads.

  sync.py SOURCE_DIR [--bucket B] [--dry-run] [--verify] [--exclude GLOB]...

--verify lists the bucket and repairs drift (missing or extra objects); run it
occasionally, or after the cache was lost.
"""

from __future__ import annotations

import argparse
import fcntl
import fnmatch
import gzip
import hashlib
import json
import mimetypes
import os
import sqlite3
import subprocess
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

import boto3
from boto3.s3.transfer import TransferConfig

ROOT = Path(__file__).resolve().parent.parent
FILES_PREFIX = "files/"
MANIFEST_KEY = "_index/manifest.json"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "simple-file-server"

DEFAULT_EXCLUDES = [
    ".DS_Store", "._*", ".localized", "Icon\r", ".Trash*", ".Spotlight-V100",
    ".fseventsd", ".TemporaryItems", "*.tmp", "*.swp", "~$*", ".~lock.*",
]

TRANSFER = TransferConfig(multipart_threshold=64 * 2**20, multipart_chunksize=64 * 2**20, max_concurrency=4)


@dataclass
class Local:
    rel: str  # NFC, '/'-separated, relative to source
    path: Path
    size: int
    mtime_ns: int


def log(msg: str) -> None:
    print(msg, flush=True)


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def tf_output(name: str) -> str:
    try:
        return subprocess.check_output(
            ["terraform", f"-chdir={ROOT / 'terraform'}", "output", "-raw", name], text=True
        ).strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        sys.exit(f"cannot read terraform output {name!r}; pass --bucket")


def walk(source: Path, excludes: list[str]) -> list[Local]:
    out: list[Local] = []

    def excluded(name: str) -> bool:
        return any(fnmatch.fnmatchcase(name, pat) for pat in excludes)

    def rec(d: Path, rel: str) -> None:
        try:
            entries = list(os.scandir(d))
        except PermissionError as e:
            log(f"! skipped {d}: {e}")
            return
        for e in entries:
            if excluded(e.name):
                continue
            r = f"{rel}{e.name}"
            if e.is_symlink():
                log(f"! skipped symlink {r}")
            elif e.is_dir(follow_symlinks=False):
                rec(Path(e.path), r + "/")
            elif e.is_file(follow_symlinks=False):
                st = e.stat(follow_symlinks=False)
                # macOS may hand back NFD names; S3 keys and URLs want NFC.
                out.append(Local(unicodedata.normalize("NFC", r), Path(e.path), st.st_size, st.st_mtime_ns))

    rec(source, "")
    return out


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while chunk := f.read(2**20):
            h.update(chunk)
    return h.hexdigest()


def open_state(source: Path, bucket: str) -> tuple[sqlite3.Connection, object]:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    ident = hashlib.sha1(f"{source}\0{bucket}".encode()).hexdigest()[:12]
    db_path = STATE_DIR / f"state-{ident}.sqlite"
    lock = open(db_path.with_suffix(".lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("another sync of this tree is running")
    db = sqlite3.connect(db_path)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS files (
          rel TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER, sha256 TEXT, uploaded_at INTEGER);
        CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
        """
    )
    return db, lock


def verify(db: sqlite3.Connection, s3, bucket: str, dry: bool) -> set[str]:
    """Drop cache rows whose object is missing or the wrong size; return remote keys."""
    remote: dict[str, int] = {}
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=FILES_PREFIX):
        for o in page.get("Contents", []):
            remote[o["Key"][len(FILES_PREFIX):]] = o["Size"]
    stale = [rel for rel, size in db.execute("SELECT rel, size FROM files") if remote.get(rel) != size]
    log(f"verify: {len(remote)} remote objects, {len(stale)} cache entries stale")
    if not dry:
        db.executemany("DELETE FROM files WHERE rel = ?", [(r,) for r in stale])
        db.commit()
    return set(remote)


def upload(s3, bucket: str, f: Local, sha: str) -> None:
    ctype = mimetypes.guess_type(f.rel)[0] or "application/octet-stream"
    if ctype.startswith("text/"):
        ctype += "; charset=utf-8"
    s3.upload_file(
        str(f.path), bucket, FILES_PREFIX + f.rel,
        ExtraArgs={"ContentType": ctype, "Metadata": {"sha256": sha, "mtime": str(f.mtime_ns // 10**9)}},
        Config=TRANSFER,
    )


def delete_keys(s3, bucket: str, rels: list[str]) -> list[str]:
    done = []
    for i in range(0, len(rels), 1000):
        batch = rels[i:i + 1000]
        out = s3.delete_objects(
            Bucket=bucket, Delete={"Objects": [{"Key": FILES_PREFIX + r} for r in batch], "Quiet": True}
        )
        failed = {e["Key"][len(FILES_PREFIX):] for e in out.get("Errors", [])}
        for e in out.get("Errors", []):
            log(f"! delete failed {e['Key']}: {e.get('Message')}")
        done += [r for r in batch if r not in failed]
    return done


def write_manifest(db: sqlite3.Connection, s3, bucket: str, dry: bool) -> None:
    rows = db.execute("SELECT rel, size, mtime_ns FROM files ORDER BY rel").fetchall()
    files = [[rel, size, mtime_ns // 10**9] for rel, size, mtime_ns in rows]
    body = json.dumps({"v": 1, "files": files}, separators=(",", ":"), ensure_ascii=False).encode()
    digest = hashlib.sha256(body).hexdigest()
    last = db.execute("SELECT v FROM meta WHERE k = 'manifest_sha256'").fetchone()
    if last and last[0] == digest:
        log("manifest unchanged")
        return
    log(f"manifest: {len(files)} files, {human(sum(f[1] for f in files))}")
    if dry:
        return
    s3.put_object(
        Bucket=bucket, Key=MANIFEST_KEY, Body=gzip.compress(body, mtime=0),
        ContentType="application/json; charset=utf-8", ContentEncoding="gzip", CacheControl="no-cache",
    )
    db.execute("INSERT OR REPLACE INTO meta VALUES ('manifest_sha256', ?)", (digest,))
    db.commit()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", type=Path)
    ap.add_argument("--bucket", help="default: terraform output bucket")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verify", action="store_true", help="list the bucket and repair drift")
    ap.add_argument("--exclude", action="append", default=[], metavar="GLOB", help="extra name patterns to skip")
    ap.add_argument("--jobs", type=int, default=8, help="parallel file uploads")
    args = ap.parse_args()

    source = args.source.expanduser().resolve()
    if not source.is_dir():
        sys.exit(f"{source} is not a directory")
    bucket = args.bucket or tf_output("bucket")
    dry = args.dry_run
    s3 = boto3.client("s3")
    db, _lock = open_state(source, bucket)
    t0 = time.monotonic()

    remote_keys = verify(db, s3, bucket, dry) if args.verify else None

    local = walk(source, DEFAULT_EXCLUDES + args.exclude)
    seen = {f.rel for f in local}
    cache = {rel: (size, mtime, sha) for rel, size, mtime, sha in db.execute("SELECT rel, size, mtime_ns, sha256 FROM files")}
    candidates = [f for f in local if cache.get(f.rel, (None, None))[:2] != (f.size, f.mtime_ns)]
    log(f"scan: {len(local)} files, {len(candidates)} new or modified ({time.monotonic() - t0:.1f}s)")

    def process(f: Local) -> tuple[Local, str, bool]:
        sha = sha256_file(f.path)
        prev = cache.get(f.rel)
        if prev and prev[0] == f.size and prev[2] == sha:
            return f, sha, False  # touched, not changed
        if not dry:
            upload(s3, bucket, f, sha)
        return f, sha, True

    uploaded = bytes_up = 0
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = [pool.submit(process, f) for f in candidates]
        for fut in as_completed(futures):
            try:
                f, sha, sent = fut.result()
            except Exception as e:  # keep going; the file is retried next run
                log(f"! failed: {e}")
                continue
            if sent:
                uploaded += 1
                bytes_up += f.size
                log(f"{'would upload' if dry else 'uploaded'} {f.rel} ({human(f.size)})")
            if dry:
                continue
            # If the file changed while we read it, don't record it: next run retries.
            st = f.path.stat()
            if (st.st_size, st.st_mtime_ns) != (f.size, f.mtime_ns):
                log(f"! {f.rel} changed during upload; will retry next run")
                continue
            db.execute(
                "INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?)",
                (f.rel, f.size, f.mtime_ns, sha, int(time.time())),
            )
            db.commit()

    gone = sorted(set(cache) - seen)
    if remote_keys is not None:
        gone = sorted(set(gone) | (remote_keys - seen))
    if gone:
        for r in gone:
            log(f"{'would delete' if dry else 'deleted'} {r}")
        if not dry:
            deleted = delete_keys(s3, bucket, gone)
            db.executemany("DELETE FROM files WHERE rel = ?", [(r,) for r in deleted])
            db.commit()

    write_manifest(db, s3, bucket, dry)
    log(
        f"done: {uploaded} uploaded ({human(bytes_up)}), {len(gone)} deleted, "
        f"{time.monotonic() - t0:.1f}s{' [dry run]' if dry else ''}"
    )


if __name__ == "__main__":
    main()
