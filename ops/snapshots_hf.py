#!/usr/bin/env python3
"""Upload the snapshots/ folder directly to a Hugging Face dataset (no rclone/Drive).

Usage:
  python3 ops/snapshots_hf.py                 # upload files older than 15 minutes
  python3 ops/snapshots_hf.py --delete-local  # delete local files after a successful commit
  python3 ops/snapshots_hf.py --dry-run       # only show the plan

Optional env vars: SNAP_DIR, SNAP_REPO, SNAP_TOKEN_FILE, SNAP_MIN_AGE_MIN, SNAP_BATCH
"""
import argparse
import fcntl
import os
import sys
import time
from pathlib import Path

HOME = Path.home()
SNAP_DIR = Path(os.environ.get("SNAP_DIR", str(HOME / "updown-5m-predictor" / "data" / "snapshots")))
REPO_ID = os.environ.get("SNAP_REPO", "Fahri-5/snapshots")
TOKEN_FILE = Path(os.environ.get("SNAP_TOKEN_FILE", str(HOME / ".config" / "hf_token")))
MIN_AGE = int(os.environ.get("SNAP_MIN_AGE_MIN", "15")) * 60
BATCH = int(os.environ.get("SNAP_BATCH", "200"))
STATE = Path(os.environ.get("SNAP_STATE", str(HOME / "hf-v2-state" / "snapshots_uploaded.txt")))


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--delete-local", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    from huggingface_hub import CommitOperationAdd, HfApi

    STATE.parent.mkdir(parents=True, exist_ok=True)
    lock = open(STATE.parent / "snapshots.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("lock busy, skipping this run")
        return

    if not SNAP_DIR.is_dir():
        log(f"folder does not exist: {SNAP_DIR}")
        sys.exit(1)

    done = set(STATE.read_text().split("\n")) if STATE.exists() else set()
    now = time.time()
    files = []
    for p in sorted(SNAP_DIR.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(SNAP_DIR).as_posix()
        if rel in done or now - p.stat().st_mtime < MIN_AGE:
            continue
        files.append((rel, p))

    log(f"{len(files)} files ready to upload to {REPO_ID}")
    if a.dry_run or not files:
        return

    api = HfApi(token=TOKEN_FILE.read_text().strip())
    api.create_repo(REPO_ID, repo_type="dataset", private=True, exist_ok=True)

    for i in range(0, len(files), BATCH):
        chunk = files[i:i + BATCH]
        ops = [CommitOperationAdd(path_in_repo=rel, path_or_fileobj=str(p)) for rel, p in chunk]
        api.create_commit(repo_id=REPO_ID, repo_type="dataset", operations=ops,
                          commit_message=f"snapshots {time.strftime('%Y-%m-%d %H:%M')} ({len(ops)} file)")
        with open(STATE, "a") as f:
            f.write("\n".join(rel for rel, _ in chunk) + "\n")
        if a.delete_local:
            for _, p in chunk:
                p.unlink(missing_ok=True)
        log(f"commit OK: {len(ops)} files")


if __name__ == "__main__":
    main()
