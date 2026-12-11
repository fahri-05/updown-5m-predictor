#!/usr/bin/env python3
"""
hf_v2.py - raw feed (JSONL) -> Parquet -> Hugging Face, langsung dari VPS.

Layout (HFV2_LAYOUT): "flat" (default) = btc/TGL.parquet dan polymarket/TGL.parquet, skema sama dengan jalur
lama (v1). "v2" = v2/<tabel>/TGL.parquet (tabel per jenis event).

Subcommand:
  convert    ubah file raw jam-an yang sudah selesai jadi Parquet staging (jalankan tiap jam)
  publish    gabung staging jadi 1 file/tabel/hari, upload 1 commit ke HF, salin ke Drive (harian)
  status     ringkasan kondisi (tempel output ini ke chat kalau ada masalah)
  compare D  bandingkan jumlah baris layout lama (v1) vs v2 untuk tanggal D
  backfill D...  bangun v2 dari file v1 di HF untuk tanggal D (raw sudah tidak ada)
  cardsnippet    cetak baris YAML config untuk dataset card (hanya layout v2)
  migrate D... [--from-hf]  ubah staging layout v2 jadi flat; --from-hf: bangun dari v2/<tabel>/D.parquet di HF
  selftest   uji end-to-end dengan data sintetis (tanpa jaringan)

Variabel lingkungan opsional: HFV2_DATA_DIR, HFV2_STAGING, HFV2_STATE, HFV2_REPO,
HFV2_TOKEN_FILE, HFV2_DRIVE, HFV2_DRIVE_KEEP_DAYS, HFV2_CHUNK_MB, HFV2_LAYOUT, HFV2_KEEP_TICK.
"""
from __future__ import annotations

import argparse
import fcntl
import gzip
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.json as paj
import pyarrow.parquet as pq

# ----------------------------------------------------------------------------- config
DATA_DIR = Path(os.environ.get("HFV2_DATA_DIR", str(Path.home() / "updown-5m-predictor" / "data")))
STAGING = Path(os.environ.get("HFV2_STAGING", str(Path.home() / "hf-v2-staging")))
STATE_DIR = Path(os.environ.get("HFV2_STATE", str(Path.home() / "hf-v2-state")))
REPO_ID = os.environ.get("HFV2_REPO", "Fahri-5/updown-5m-polymarket-raw")
TOKEN_FILE = Path(os.environ.get("HFV2_TOKEN_FILE", str(Path.home() / ".config" / "hf_token")))
DRIVE_REMOTE = os.environ.get("HFV2_DRIVE", "gdrive:updown-5m-predictor-backup/parquet")
DRIVE_KEEP_DAYS = int(os.environ.get("HFV2_DRIVE_KEEP_DAYS", "7"))
CHUNK_BYTES = int(os.environ.get("HFV2_CHUNK_MB", "80")) * 1024 * 1024
MIN_FREE_GB = 8.0
CATEGORIES = ("btc", "polymarket")
LAYOUT = os.environ.get("HFV2_LAYOUT", "flat")
assert LAYOUT in ("flat", "v2"), "HFV2_LAYOUT harus flat atau v2"
KEEP_TICK = os.environ.get("HFV2_KEEP_TICK", "") == "1"  # simpan tickSize/minOrderSize/negRisk (menambah kolom)
REPO_PREFIX = "" if LAYOUT == "flat" else "v2"
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
HOUR_RE = re.compile(r"(\d\d)\.jsonl(\.gz)?")

F64, I64, STR = pa.float64(), pa.int64(), pa.string()
LEVEL = pa.struct([("price", F64), ("size", F64)])
CANON = {
    "timestampMs": I64, "exchangeTimestampMs": I64, "receivedTimestampMs": I64,
    "serverTimestampMs": I64, "tradeId": I64, "updateId": I64,
    "bidPrice": F64, "bidSize": F64, "askPrice": F64, "askSize": F64,
    "bestBid": F64, "bestAsk": F64, "bidQuantity": F64, "askQuantity": F64,
    "price": F64, "quantity": F64, "size": F64,
    "isBuyerMaker": pa.bool_(),
    "type": STR, "timestampUtc": STR, "symbol": STR, "source": STR, "eventType": STR,
    "outcome": STR, "marketId": STR, "conditionId": STR, "tokenId": STR, "hash": STR,
    "fullAccuracyValue": STR, "side": STR,
    "bids": pa.list_(LEVEL), "asks": pa.list_(LEVEL),
}
EXPLICIT = pa.schema([pa.field(k, v) for k, v in CANON.items()])

# Skema jalur lama (v1), disalin dari btc/2026-11-08.parquet dan polymarket/2026-11-08.parquet di HF.
BOOL = pa.bool_()
LEVEL_L = pa.list_(pa.field("element", LEVEL))
OLD_BTC = pa.schema([
    ("type", STR), ("timestampUtc", STR), ("timestampMs", I64), ("symbol", STR),
    ("bidPrice", F64), ("bidQuantity", F64), ("askPrice", F64), ("askQuantity", F64),
    ("source", STR), ("receivedTimestampMs", I64), ("updateId", I64), ("price", F64),
    ("quantity", F64), ("exchangeTimestampMs", I64), ("tradeId", I64), ("isBuyerMaker", BOOL),
    ("serverTimestampMs", I64), ("fullAccuracyValue", STR),
])
OLD_PM = pa.schema([
    ("type", STR), ("timestampUtc", STR), ("timestampMs", I64), ("marketId", STR),
    ("conditionId", STR), ("tokenId", STR), ("outcome", STR), ("askPrice", F64), ("askSize", F64),
    ("bestBid", F64), ("bestAsk", F64), ("source", STR), ("exchangeTimestampMs", I64),
    ("receivedTimestampMs", I64), ("eventType", STR), ("hash", STR), ("bidPrice", F64),
    ("bidSize", F64), ("tradePrice", F64), ("tradeSize", F64), ("tradeSide", STR),
    ("transactionHash", STR), ("bids", LEVEL_L), ("asks", LEVEL_L),
    ("tickSize", pa.null()), ("minOrderSize", pa.null()),
])
KNOWN_DROP = {"tickSize", "minOrderSize", "negRisk", "ts"}
_WARNED: set = set()


def flat_schema(cat: str) -> pa.Schema:
    if cat == "btc":
        return OLD_BTC
    if not KEEP_TICK:
        return OLD_PM
    fields = [pa.field(f.name, F64) if f.name in ("tickSize", "minOrderSize") else f for f in OLD_PM]
    return pa.schema(fields + [pa.field("negRisk", BOOL)])


# ----------------------------------------------------------------------------- util
def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def log(msg: str) -> None:
    print(f"[{utcnow():%Y-%m-%dT%H:%M:%SZ}] {msg}", flush=True)


def alert(msg: str) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / "ALERT.txt", "a") as f:
        f.write(f"[{utcnow():%Y-%m-%dT%H:%M:%SZ}] {msg}\n")
    log(f"ALERT: {msg}")


def read_token() -> str:
    return TOKEN_FILE.read_text().strip()


def load_published() -> set[str]:
    p = STATE_DIR / "published.txt"
    return set(p.read_text().split()) if p.exists() else set()


def mark_published(d: str) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / "published.txt", "a") as f:
        f.write(d + "\n")


def start_date() -> str:
    """Tanggal pertama yang boleh diproses (hindari hari parsial). Default: besok."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    p = STATE_DIR / "start_date.txt"
    if not p.exists():
        p.write_text((utcnow().date() + timedelta(days=1)).isoformat())
    return p.read_text().strip()


def free_gb() -> float:
    return shutil.disk_usage("/").free / 1e9


class Lock:
    def __init__(self, wait_s: int):
        self.wait_s = wait_s
        self.f = None

    def __enter__(self):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.f = open(STATE_DIR / "lock", "w")
        deadline = time.time() + self.wait_s
        while True:
            try:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.time() >= deadline:
                    log("proses lain masih jalan (lock sibuk), lewati run ini.")
                    sys.exit(0)
                time.sleep(10)

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


# ----------------------------------------------------------------------------- parsing
def iter_chunks(fh, chunk_bytes: int = CHUNK_BYTES):
    buf, size = [], 0
    for line in fh:
        buf.append(line)
        size += len(line)
        if size >= chunk_bytes:
            yield b"".join(buf)
            buf, size = [], 0
    if buf:
        yield b"".join(buf)


def _parse(raw: bytes) -> pa.Table:
    try:
        opts = paj.ParseOptions(explicit_schema=EXPLICIT, unexpected_field_behavior="infer")
        return paj.read_json(io.BytesIO(raw), parse_options=opts)
    except Exception:
        return paj.read_json(io.BytesIO(raw))


def parse_chunk(raw: bytes):
    """Return (table|None, bad_lines). Baris korup dilewati."""
    try:
        return _parse(raw), 0
    except Exception:
        pass
    good, bad = [], 0
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            json.loads(line)
            good.append(line)
        except Exception:
            bad += 1
    if not good:
        return None, bad
    return _parse(b"\n".join(good) + b"\n"), bad


def count_lines(raw: bytes) -> int:
    return sum(1 for ln in raw.splitlines() if ln.strip())


def _as_chunked(x, n: int):
    if x is None:
        return pa.chunked_array([pa.nulls(n, type=pa.string())])
    return x.cast(pa.string())


def kind_keys(category: str, t: pa.Table):
    n = t.num_rows

    def col(name):
        return _as_chunked(t.column(name) if name in t.column_names else None, n)

    if category == "polymarket":
        keys = col("eventType")
    else:
        keys = pc.binary_join_element_wise(
            col("source"), col("type"), "_", null_handling="replace", null_replacement="unknown"
        )
    return pc.fill_null(keys, "unknown")


def slug(key: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_") or "unknown"


def normalize(t: pa.Table) -> pa.Table:
    for name in list(t.column_names):
        want = CANON.get(name)
        if want is None:
            continue
        col = t.column(name)
        if col.type != want:
            try:
                t = t.set_column(t.schema.get_field_index(name), name, col.cast(want))
            except Exception:
                pass
    return t


def add_ts(t: pa.Table) -> pa.Table:
    if "timestampMs" not in t.column_names or "ts" in t.column_names:
        return t
    col = t.column("timestampMs")
    for tp in (pa.timestamp("ms", tz="UTC"), pa.timestamp("ms")):
        try:
            t = t.add_column(0, "ts", col.cast(tp))
            if "timestampUtc" in t.column_names:
                t = t.drop_columns(["timestampUtc"])
            return t
        except Exception:
            continue
    log("peringatan: gagal membuat kolom ts, timestampUtc dipertahankan")
    return t


def finalize(t: pa.Table) -> pa.Table:
    t = normalize(t)
    t = add_ts(t)
    if "type" in t.column_names:
        t = t.drop_columns(["type"])
    keep = [n for n in t.column_names if t.column(n).null_count < t.num_rows]
    return t.select(keep)


def flat_finalize(category: str, t: pa.Table) -> pa.Table:
    """Sejajarkan ke skema lama persis. Baris tidak pernah dibuang; kolom asing non-null dilaporkan."""
    schema = flat_schema(category)
    n = t.num_rows
    cols = []
    for field in schema:
        if pa.types.is_null(field.type) or field.name not in t.column_names:
            cols.append(pa.nulls(n, type=field.type))
            continue
        col = t.column(field.name)
        if col.type != field.type:
            col = col.cast(field.type)
        cols.append(col)
    for c in t.column_names:
        if c not in schema.names and c not in KNOWN_DROP and c not in _WARNED \
                and t.column(c).null_count < n:
            _WARNED.add(c)
            alert(f"kolom tidak dikenal dibuang pada layout flat: {c} ({category})")
    return pa.Table.from_arrays(cols, schema=schema)


def split_tables(category: str, t: pa.Table):
    if LAYOUT == "flat":
        return [(category, flat_finalize(category, t))]
    keys = kind_keys(category, t)
    out = []
    for key in pc.unique(keys).to_pylist():
        sub = t.filter(pc.equal(keys, key))
        out.append((f"{category}_{slug(key)}", finalize(sub)))
    return out


def write_part(path: Path, t: pa.Table) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    pq.write_table(t, str(tmp), compression="zstd", row_group_size=1_000_000)
    os.replace(tmp, path)


def align(t: pa.Table, schema: pa.Schema) -> pa.Table:
    cols = []
    for field in schema:
        if field.name in t.column_names:
            col = t.column(field.name)
            if col.type != field.type:
                col = col.cast(field.type)
        else:
            col = pa.nulls(t.num_rows, type=field.type)
        cols.append(col)
    return pa.Table.from_arrays(cols, schema=schema)


# ----------------------------------------------------------------------------- convert
def hour_files(ddir: Path) -> dict[int, Path]:
    files: dict[int, Path] = {}
    for f in ddir.iterdir():
        m = HOUR_RE.fullmatch(f.name)
        if not m:
            continue
        h = int(m.group(1))
        if h not in files or f.name.endswith(".jsonl"):
            files[h] = f
    return files


def eligible_raw(now: datetime):
    published = load_published()
    first = start_date()
    out = []
    for cat in CATEGORIES:
        root = DATA_DIR / cat
        if not root.is_dir():
            continue
        for ddir in sorted(root.iterdir()):
            if not (ddir.is_dir() and DATE_RE.fullmatch(ddir.name)):
                continue
            d = ddir.name
            if d in published or d < first:
                continue
            for h, f in sorted(hour_files(ddir).items()):
                end = datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(hours=h + 1)
                if now < end + timedelta(minutes=3):
                    continue
                if time.time() - f.stat().st_mtime < 180:
                    continue
                out.append((cat, d, h, f))
    return out


def convert_hour(cat: str, d: str, h: int, src: Path, delete_raw: bool) -> None:
    hdir = STAGING / d / "_hours"
    hdir.mkdir(parents=True, exist_ok=True)
    old_parts = (STAGING / d / cat).glob(f"{h:02d}_*.parquet") if LAYOUT == "flat" \
        else (STAGING / d).glob(f"{cat}_*/{h:02d}_*.parquet")
    for p in list(old_parts):
        p.unlink()
    opener = gzip.open if src.name.endswith(".gz") else open
    stats = {"category": cat, "date": d, "hour": h, "source_file": src.name,
             "lines": 0, "bad_lines": 0, "rows": {}}
    part = 0
    with opener(src, "rb") as fh:
        for raw in iter_chunks(fh):
            stats["lines"] += count_lines(raw)
            table, bad = parse_chunk(raw)
            stats["bad_lines"] += bad
            if table is None:
                continue
            for tname, sub in split_tables(cat, table):
                write_part(STAGING / d / tname / f"{h:02d}_{part:05d}.parquet", sub)
                stats["rows"][tname] = stats["rows"].get(tname, 0) + sub.num_rows
            part += 1
            del table
    expected = stats["lines"] - stats["bad_lines"]
    got = sum(stats["rows"].values())
    if expected != got:
        raise RuntimeError(f"jumlah baris tidak cocok {cat} {d} {h:02d}: sumber={expected} hasil={got}")
    (hdir / f"{cat}_{h:02d}.json").write_text(json.dumps(stats))
    log(f"convert OK {cat} {d} {h:02d}: {got:,} baris, {stats['bad_lines']} baris korup dilewati")
    if delete_raw:
        src.unlink()


def convert_pending(delete_raw: bool = False, only_date: str | None = None) -> None:
    if free_gb() < MIN_FREE_GB:
        alert(f"disk bebas {free_gb():.1f} GB < {MIN_FREE_GB} GB, convert dilewati")
        return
    for cat, d, h, f in eligible_raw(utcnow()):
        if only_date and d != only_date:
            continue
        done = STAGING / d / "_hours" / f"{cat}_{h:02d}.json"
        if done.exists():
            if delete_raw and f.exists():
                f.unlink()
            continue
        try:
            convert_hour(cat, d, h, f, delete_raw)
        except Exception as e:
            log(traceback.format_exc())
            alert(f"convert gagal {cat} {d} {h:02d}: {e}")


# ----------------------------------------------------------------------------- publish
def merge_table(d: str, tname: str):
    parts = sorted((STAGING / d / tname).glob("*.parquet"))
    out = STAGING / d / "_out" / tname / f"{d}.parquet"
    marker = out.with_suffix(".ok")
    if out.exists() and marker.exists():
        return out, pq.ParquetFile(out).metadata.num_rows
    schemas = [pq.read_schema(p) for p in parts]
    if LAYOUT == "flat":
        unified = flat_schema(tname)
    else:
        unified = pa.unify_schemas(schemas, promote_options="permissive")
        unified = pa.schema([f for f in unified if not pa.types.is_null(f.type)])
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    writer = pq.ParquetWriter(str(tmp), unified, compression="zstd")
    total = 0
    for p in parts:
        pf = pq.ParquetFile(p)
        for i in range(pf.num_row_groups):
            t = align(pf.read_row_group(i), unified)
            writer.write_table(t)
            total += t.num_rows
    writer.close()
    src_rows = sum(pq.ParquetFile(p).metadata.num_rows for p in parts)
    out_rows = pq.ParquetFile(tmp).metadata.num_rows
    if not (total == src_rows == out_rows):
        raise RuntimeError(f"merge {tname} {d}: parts={src_rows} ditulis={total} footer={out_rows}")
    os.replace(tmp, out)
    marker.write_text(str(out_rows))
    return out, out_rows


def category_info(d: str) -> dict:
    info = {}
    for cat in CATEGORIES:
        files = sorted((STAGING / d / "_hours").glob(f"{cat}_*.json"))
        recs = [json.loads(p.read_text()) for p in files]
        backfill = any(r.get("hour") is None for r in recs)
        present = sorted(r["hour"] for r in recs if r.get("hour") is not None)
        info[cat] = {
            "hours_present": present,
            "hours_missing": [] if backfill else [h for h in range(24) if h not in present],
            "from_backfill": backfill,
            "source_lines": sum(r.get("lines", 0) for r in recs),
            "bad_lines_skipped": sum(r.get("bad_lines", 0) for r in recs),
        }
    return info


def rpath(*parts: str) -> str:
    return "/".join(p for p in (REPO_PREFIX, *parts) if p)


def hf_commit(d: str, outs: dict, manifest_path: Path) -> None:
    from huggingface_hub import CommitOperationAdd, HfApi, create_repo

    token = read_token()
    api = HfApi(token=token)
    create_repo(REPO_ID, repo_type="dataset", private=False, exist_ok=True, token=token)
    ops = [CommitOperationAdd(path_in_repo=rpath(t, f"{d}.parquet"), path_or_fileobj=str(p))
           for t, p in outs.items()]
    if LAYOUT != "flat":  # layout flat: manifest hanya disimpan lokal supaya repo tetap bersih
        ops.append(CommitOperationAdd(path_in_repo=rpath("manifest", f"{d}.json"),
                                      path_or_fileobj=str(manifest_path)))
    paths = [o.path_in_repo for o in ops]
    sizes = {o.path_in_repo: os.path.getsize(o.path_or_fileobj) for o in ops}

    def remote_ok() -> bool:
        infos = api.get_paths_info(REPO_ID, paths, repo_type="dataset")
        got = {i.path: i.size for i in infos}
        return all(got.get(p) == sizes[p] for p in paths)

    try:
        if remote_ok():
            log(f"HF: {d} sudah lengkap di repo, upload dilewati")
            return
    except Exception:
        pass
    last = None
    for attempt in range(1, 5):
        try:
            api.create_commit(repo_id=REPO_ID, repo_type="dataset", operations=ops,
                              commit_message=(f"{d}: {len(outs)} file" if LAYOUT == "flat" else f"v2 {d}: {len(outs)} tabel"))
            last = None
            break
        except Exception as e:
            last = e
            log(f"HF commit gagal (percobaan {attempt}/4): {e}")
            time.sleep(60 * attempt)
    if last is not None:
        raise last
    if not remote_ok():
        raise RuntimeError(f"verifikasi ukuran file di HF gagal untuk {d}")
    log(f"HF: {d} terupload dan terverifikasi ({len(ops)} file)")


def drive_copy(d: str) -> None:
    src = STAGING / d / "_out"
    dst = f"{DRIVE_REMOTE}/{d}"
    ex = ["--exclude", "*.ok", "--exclude", "*.tmp"]
    subprocess.run(["rclone", "copy", str(src), dst, "--transfers", "4"] + ex, check=True)
    subprocess.run(["rclone", "check", str(src), dst, "--one-way"] + ex, check=True)
    log(f"Drive: salinan {d} terverifikasi")


def drive_prune() -> None:
    r = subprocess.run(["rclone", "lsf", DRIVE_REMOTE, "--dirs-only"], capture_output=True, text=True)
    if r.returncode != 0:
        return
    cutoff = (utcnow().date() - timedelta(days=DRIVE_KEEP_DAYS)).isoformat()
    for name in r.stdout.split():
        name = name.strip("/")
        if DATE_RE.fullmatch(name) and name < cutoff:
            subprocess.run(["rclone", "purge", f"{DRIVE_REMOTE}/{name}"], check=False)
            log(f"Drive: hapus salinan lama {name}")


def publish_date(d: str, dry_run: bool, no_drive: bool, allow_partial: bool) -> bool:
    ddir = STAGING / d
    tables = sorted(p.name for p in ddir.iterdir() if p.is_dir() and not p.name.startswith("_"))
    if not tables:
        log(f"{d}: tidak ada tabel staging, lewati")
        return False
    if LAYOUT == "flat" and any(t not in CATEGORIES for t in tables):
        stale = [t for t in tables if t not in CATEGORIES]
        alert(f"{d}: masih ada staging layout v2 {stale}. Jalankan: hf_v2.py migrate {d}")
        return False
    if LAYOUT == "flat":
        unfinished = [t for t in tables if not list((ddir / "_hours").glob(f"{t}_*.json"))]
        if unfinished:
            alert(f"{d}: {unfinished} punya part staging tapi tanpa penanda selesai "
                  f"(convert atau migrate belum tuntas). Tidak diterbitkan, ulangi prosesnya.")
            return False
    info = category_info(d)
    missing = {c: v["hours_missing"] for c, v in info.items() if v["hours_missing"]}
    if missing and not allow_partial:
        alert(f"{d}: jam hilang {missing}. Jika raw tidak bisa dipulihkan, jalankan "
              f"'publish --date {d} --allow-partial'")
        return False
    outs, rows = {}, {}
    for t in tables:
        outs[t], rows[t] = merge_table(d, t)
    manifest = {
        "schema_version": 2, "date": d, "created_utc": utcnow().isoformat(),
        "categories": info,
        "tables": {t: {"rows": rows[t], "bytes": outs[t].stat().st_size} for t in tables},
    }
    mpath = ddir / "_out" / "manifest.json"
    manifest["layout"] = LAYOUT
    mpath.write_text(json.dumps(manifest, indent=2))
    (STATE_DIR / "manifests").mkdir(parents=True, exist_ok=True)
    shutil.copy(mpath, STATE_DIR / "manifests" / f"{d}.json")
    total = sum(rows.values())
    log(f"{d}: {len(tables)} tabel, {total:,} baris, "
        f"{sum(o.stat().st_size for o in outs.values())/1e9:.2f} GB Parquet")
    if dry_run:
        log("dry-run: upload, salinan Drive, dan penandaan published dilewati")
        return True
    hf_commit(d, outs, mpath)
    if not no_drive:
        drive_copy(d)
    mark_published(d)
    shutil.rmtree(ddir, ignore_errors=True)
    return True


def publish_all(dry_run=False, only_date=None, no_drive=False, allow_partial=False,
                delete_raw=False) -> None:
    today = utcnow().date().isoformat()
    published = load_published()
    STAGING.mkdir(parents=True, exist_ok=True)
    dates = sorted(p.name for p in STAGING.iterdir() if p.is_dir() and DATE_RE.fullmatch(p.name))
    for d in dates:
        if d in published or d >= today or (only_date and d != only_date):
            continue
        convert_pending(delete_raw=delete_raw, only_date=d)
        try:
            publish_date(d, dry_run, no_drive, allow_partial)
        except Exception as e:
            log(traceback.format_exc())
            alert(f"publish gagal {d}: {e}")
    if not dry_run and not no_drive:
        drive_prune()


# ----------------------------------------------------------------------------- backfill
def backfill(dates: list[str]) -> None:
    if LAYOUT == "flat":
        print("backfill v1->v2 tidak berlaku pada layout flat.")
        return
    from huggingface_hub import hf_hub_download

    token = read_token()
    for d in dates:
        for cat in CATEGORIES:
            for p in (STAGING / d).glob(f"{cat}_*"):
                shutil.rmtree(p, ignore_errors=True)
            for p in (STAGING / d / "_hours").glob(f"{cat}_*.json"):
                p.unlink()
            log(f"backfill: unduh {cat}/{d}.parquet dari HF (layout v1)")
            local = hf_hub_download(REPO_ID, f"{cat}/{d}.parquet", repo_type="dataset",
                                    token=token, local_dir=str(STAGING / "_dl"))
            pf = pq.ParquetFile(local)
            expected = pf.metadata.num_rows
            rows, part = {}, 0
            for batch in pf.iter_batches(batch_size=500_000):
                t = pa.Table.from_batches([batch])
                for tname, sub in split_tables(cat, t):
                    write_part(STAGING / d / tname / f"bf_{part:05d}.parquet", sub)
                    rows[tname] = rows.get(tname, 0) + sub.num_rows
                part += 1
            got = sum(rows.values())
            if got != expected:
                raise RuntimeError(f"backfill {cat} {d}: v1={expected} v2={got}")
            hdir = STAGING / d / "_hours"
            hdir.mkdir(parents=True, exist_ok=True)
            (hdir / f"{cat}_backfill.json").write_text(json.dumps(
                {"category": cat, "date": d, "hour": None, "source_file": "v1_parquet",
                 "lines": expected, "bad_lines": 0, "rows": rows}))
            os.remove(local)
            log(f"backfill OK {cat} {d}: {got:,} baris")
    shutil.rmtree(STAGING / "_dl", ignore_errors=True)
    log("backfill selesai. Jalankan 'publish --date D --no-drive' untuk tiap tanggal "
        "(tanggal harus lebih lama dari hari ini).")


# ----------------------------------------------------------------------------- migrate (v2 -> flat)
POLY_TYPE = {"book": "book", "price_change": "book", "last_trade_price": "trade", "tick_size_change": "ticker"}


def iso_from_ms(col):
    """Sama dengan isoUtc() di collector: 2026-12-10T12:00:00.123Z"""
    ms = pc.cast(col, pa.int64())
    secs = pc.divide(ms, pa.scalar(1000, pa.int64()))
    rem = pc.subtract(ms, pc.multiply(secs, pa.scalar(1000, pa.int64())))
    base = pc.strftime(pc.cast(secs, pa.timestamp("s")), format="%Y-%m-%dT%H:%M:%S")
    frac = pc.utf8_lpad(pc.cast(rem, pa.string()), 3, "0")
    return pc.binary_join_element_wise(pc.binary_join_element_wise(base, frac, "."), "Z", "")


def v2_to_raw(cat: str, tname: str, t: pa.Table) -> pa.Table:
    """Kembalikan kolom yang dibuang tabel v2 (type, timestampUtc) agar bisa disusun ke skema lama."""
    suffix = tname[len(cat) + 1:]
    if cat == "polymarket":
        typ = POLY_TYPE.get(suffix)
    else:
        typ = suffix.split("_", 1)[1] if "_" in suffix else suffix
    if "ts" in t.column_names:
        t = t.drop_columns(["ts"])
    if "type" not in t.column_names:
        t = t.append_column("type", pa.array([typ] * t.num_rows, STR))
    if "timestampUtc" not in t.column_names and "timestampMs" in t.column_names:
        t = t.append_column("timestampUtc", iso_from_ms(t.column("timestampMs")))
    return t


def _v2_file_to_flat(cat: str, tname: str, pf: pq.ParquetFile, outdir: Path, prefix: str) -> int:
    rows, part = 0, 0
    for batch in pf.iter_batches(batch_size=100_000, use_threads=False):
        t = v2_to_raw(cat, tname, pa.Table.from_batches([batch]))
        flat = flat_finalize(cat, t)
        write_part(outdir / f"{prefix}_{tname}_{part:05d}.parquet", flat)
        rows += flat.num_rows
        part += 1
        del batch, t, flat
        pa.default_memory_pool().release_unused()
    return rows


def migrate_local(d: str) -> None:
    """Ubah part staging layout v2 (STAGING/d/<cat>_<jenis>/) jadi part flat (STAGING/d/<cat>/)."""
    ddir = STAGING / d
    for cat in CATEGORIES:
        for tdir in sorted(p for p in ddir.glob(f"{cat}_*") if p.is_dir()):
            tname = tdir.name
            total_src, total_out = 0, 0
            for part in sorted(tdir.glob("*.parquet")):
                pf = pq.ParquetFile(part)
                prefix = part.stem.split("_")[0]
                total_src += pf.metadata.num_rows
                total_out += _v2_file_to_flat(cat, tname, pf, ddir / cat, f"{prefix}_{part.stem}")
            if total_src != total_out:
                raise RuntimeError(f"migrate {d} {tname}: sumber={total_src} hasil={total_out}")
            shutil.rmtree(tdir)
            log(f"migrate OK {d} {tname}: {total_out:,} baris")
    shutil.rmtree(ddir / "_out", ignore_errors=True)


def _mig_table(d: str, cat: str, tname: str, revision: str) -> None:
    """Satu tabel v2 -> part flat. Dijalankan di proses terpisah supaya memori kembali bersih."""
    from huggingface_hub import hf_hub_download

    ddir = STAGING / d
    outdir = ddir / cat
    for old in outdir.glob(f"dl_{tname}_*.parquet"):
        old.unlink()
    log(f"migrate: unduh v2/{tname}/{d}.parquet" + (f" (revisi {revision[:7]})" if revision else ""))
    local = hf_hub_download(REPO_ID, f"v2/{tname}/{d}.parquet", repo_type="dataset",
                            token=read_token(), revision=revision or None,
                            local_dir=str(STAGING / "_dl"))
    pf = pq.ParquetFile(local)
    expected = pf.metadata.num_rows
    got = _v2_file_to_flat(cat, tname, pf, outdir, "dl")
    if got != expected:
        raise RuntimeError(f"migrate {cat} {tname} {d}: v2={expected} flat={got}")
    os.remove(local)
    (ddir / "_mig").mkdir(parents=True, exist_ok=True)
    (ddir / "_mig" / f"{tname}.rows").write_text(str(got))
    log(f"migrate OK {tname}: {got:,} baris")


def migrate_from_hf(d: str, revision: str = "") -> None:
    """Bangun staging flat tanggal D dari v2/<tabel>/D.parquet di HF (raw sudah tidak ada).
    revision: hash commit kalau folder v2 sudah dihapus dari branch main."""
    from huggingface_hub import HfApi

    files = HfApi(token=read_token()).list_repo_files(REPO_ID, repo_type="dataset",
                                                      revision=revision or None)
    ddir = STAGING / d
    shutil.rmtree(ddir / "_mig", ignore_errors=True)
    for cat in CATEGORIES:
        shutil.rmtree(ddir / cat, ignore_errors=True)
        for m in (ddir / "_hours").glob(f"{cat}_*.json"):
            m.unlink()
        tables = sorted(p.split("/")[1] for p in files
                        if p.startswith("v2/") and p.count("/") == 2 and p.endswith(f"/{d}.parquet")
                        and p.split("/")[1].startswith(cat + "_"))
        if not tables:
            raise RuntimeError(f"tidak ada tabel v2 {cat} untuk {d} di HF (revisi={revision or 'main'})")
        total = 0
        for tname in tables:
            r = subprocess.run([sys.executable, str(Path(__file__).resolve()), "_mig_table",
                                d, cat, tname, revision or "-"])
            if r.returncode != 0:
                raise RuntimeError(f"migrate {tname} gagal (kode {r.returncode}, mungkin kehabisan RAM). "
                                   f"Staging {cat} belum lengkap dan TIDAK akan diterbitkan.")
            total += int((ddir / "_mig" / f"{tname}.rows").read_text())
        hdir = ddir / "_hours"
        hdir.mkdir(parents=True, exist_ok=True)
        (hdir / f"{cat}_backfill.json").write_text(json.dumps(
            {"category": cat, "date": d, "hour": None, "source_file": "v2_parquet_hf",
             "lines": total, "bad_lines": 0, "rows": {cat: total}}))
        log(f"migrate {cat} {d}: {total:,} baris dari {len(tables)} tabel")
    shutil.rmtree(STAGING / "_dl", ignore_errors=True)
    shutil.rmtree(ddir / "_mig", ignore_errors=True)
    log(f"migrate selesai {d}. Hapus tanggal ini dari published.txt (kalau ada), lalu: "
        f"publish --date {d} --dry-run, cocokkan total baris, baru publish --date {d} --no-drive")


def migrate(dates: list, from_hf: bool, revision: str = "") -> None:
    for d in dates:
        if from_hf:
            migrate_from_hf(d, revision)
        else:
            migrate_local(d)


# ----------------------------------------------------------------------------- status / compare / card
def status() -> None:
    now = utcnow()
    print(f"waktu UTC       : {now:%Y-%m-%d %H:%M}")
    print(f"layout          : {LAYOUT}")
    print(f"disk bebas      : {free_gb():.1f} GB (minimum {MIN_FREE_GB} GB)")
    print(f"start_date      : {start_date()}")
    pub = sorted(load_published())
    print(f"published       : {len(pub)} hari, terakhir: {pub[-5:]}")
    print(f"raw menunggu    : {len(eligible_raw(now))} file jam-an")
    if STAGING.exists():
        for d in sorted(p.name for p in STAGING.iterdir() if p.is_dir() and DATE_RE.fullmatch(p.name)):
            size = sum(f.stat().st_size for f in (STAGING / d).rglob("*") if f.is_file())
            info = category_info(d)
            brief = {c: f"{len(v['hours_present'])} jam" + (" (backfill)" if v["from_backfill"] else "")
                     for c, v in info.items()}
            print(f"staging {d}  : {size/1e9:.2f} GB  {brief}")
    a = STATE_DIR / "ALERT.txt"
    if a.exists():
        print("ALERT terakhir  :")
        for line in a.read_text().splitlines()[-8:]:
            print("  " + line)
    else:
        print("ALERT           : tidak ada")


def compare(d: str) -> None:
    if LAYOUT == "flat":
        print("compare tidak berlaku pada layout flat (tidak ada v2 untuk dibandingkan).")
        return
    from huggingface_hub import HfApi, HfFileSystem

    token = read_token()
    api, fs = HfApi(token=token), HfFileSystem(token=token)
    files = api.list_repo_files(REPO_ID, repo_type="dataset")

    def rows_of(path: str) -> int:
        with fs.open(f"datasets/{REPO_ID}/{path}", "rb") as f:
            return pq.ParquetFile(f).metadata.num_rows

    for cat in CATEGORIES:
        v1p = f"{cat}/{d}.parquet"
        v1 = rows_of(v1p) if v1p in files else None
        v2_paths = [p for p in files if p.startswith(f"{REPO_PREFIX}/{cat}_") and p.endswith(f"/{d}.parquet")]
        v2 = sum(rows_of(p) for p in v2_paths) if v2_paths else None
        diff = None if v1 is None or v2 is None else v2 - v1
        print(f"{cat:11s} v1={v1}  v2={v2}  selisih={diff}  tabel_v2={len(v2_paths)}")


def cardsnippet() -> None:
    if LAYOUT == "flat":
        print("cardsnippet tidak perlu pada layout flat: config btc dan polymarket yang lama tetap dipakai.")
        return
    from huggingface_hub import HfApi

    files = HfApi(token=read_token()).list_repo_files(REPO_ID, repo_type="dataset")
    tables = sorted({p.split("/")[1] for p in files
                     if p.startswith(f"{REPO_PREFIX}/") and p.count("/") == 2 and p.endswith(".parquet")})
    print("# tempel di bagian 'configs:' pada YAML dataset card")
    for t in tables:
        print(f"- config_name: {t}\n  data_files: \"{REPO_PREFIX}/{t}/*.parquet\"")


# ----------------------------------------------------------------------------- selftest
def _selftest_env():
    import tempfile

    global DATA_DIR, STAGING, STATE_DIR
    base = Path(tempfile.mkdtemp(prefix="hfv2-selftest-"))
    DATA_DIR, STAGING, STATE_DIR = base / "data", base / "staging", base / "state"
    STATE_DIR.mkdir(parents=True)
    (STATE_DIR / "start_date.txt").write_text("2025-12-31")
    return base


def _selftest_write(d, cat, hour, lines, gz):
    p = DATA_DIR / cat / d / (f"{hour:02d}.jsonl" + (".gz" if gz else ""))
    p.parent.mkdir(parents=True, exist_ok=True)
    data = ("\n".join(lines) + "\n").encode()
    with (gzip.open(p, "wb") if gz else open(p, "wb")) as fh:
        fh.write(data)
    old = time.time() - 3600
    os.utime(p, (old, old))


def _selftest_lines(hour, t0):
    def j(**kw):
        return json.dumps(kw)

    def utc(ms):
        return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms % 1000:03d}Z"

    ts = t0 + hour * 3600000
    btc = [
        j(type="trade", timestampUtc=utc(ts), timestampMs=ts, symbol="BTCUSDT", price=83000.5,
          quantity=0.01, source="binance", exchangeTimestampMs=ts, receivedTimestampMs=ts + 5,
          tradeId=1, isBuyerMaker=True),
        j(type="book", timestampUtc=utc(ts + 1), timestampMs=ts + 1, symbol="BTCUSDT",
          bidPrice=83000.1, bidQuantity=1.5, askPrice=83000.2, askQuantity=2, updateId=7,
          source="binance", receivedTimestampMs=ts + 1),
        j(type="ticker", timestampUtc=utc(ts + 2), timestampMs=ts + 2, symbol="btc/usd", price=83001,
          source="chainlink", exchangeTimestampMs=ts + 2, receivedTimestampMs=ts + 3,
          serverTimestampMs=ts + 3, fullAccuracyValue="83001000000000000000000"),
        '{"type":"trade","price":',  # baris korup
    ]
    base = dict(marketId="m", conditionId="m", tokenId="1", outcome="UP", source="polymarket")
    pm = [
        j(type="book", timestampUtc=utc(ts), timestampMs=ts, bidPrice=0.4, bidSize=355, askPrice=0.41,
          askSize=184.99, eventType="book", hash="h", exchangeTimestampMs=ts, receivedTimestampMs=ts + 1,
          bids=[{"price": 0.39, "size": 10}], asks=[{"price": 0.41, "size": 5}], **base),
        j(type="book", timestampUtc=utc(ts + 1), timestampMs=ts + 1, bidPrice=1, bidSize=14,
          bestBid=0.999, bestAsk=1, eventType="price_change", receivedTimestampMs=ts + 2, **base),
        j(type="trade", timestampUtc=utc(ts + 2), timestampMs=ts + 2, tradePrice=0.5, tradeSize=10,
          tradeSide="BUY", transactionHash="0xabc", eventType="last_trade_price",
          receivedTimestampMs=ts + 3, **base),
        j(type="ticker", timestampUtc=utc(ts + 3), timestampMs=ts + 3, tickSize=0.01, minOrderSize=5,
          negRisk=False, eventType="tick_size_change", receivedTimestampMs=ts + 4, **base),
    ]
    return btc, pm, utc


def _selftest_case(layout: str) -> None:
    global LAYOUT, REPO_PREFIX
    LAYOUT, REPO_PREFIX = layout, ("" if layout == "flat" else "v2")
    base = _selftest_env()
    d, t0 = "2026-01-01", 1767225600000
    good = {"btc": 0, "polymarket": 0}
    for hour in (0, 1):
        btc, pm, _ = _selftest_lines(hour, t0)
        _selftest_write(d, "btc", hour, btc, gz=(hour == 0))
        _selftest_write(d, "polymarket", hour, pm, gz=False)
        good["btc"] += 3
        good["polymarket"] += 4
    convert_pending()
    info = category_info(d)
    for cat in CATEGORIES:
        assert info[cat]["hours_present"] == [0, 1], f"jam {cat}: {info[cat]['hours_present']}"
    assert info["btc"]["bad_lines_skipped"] == 2
    publish_all(dry_run=True, only_date=d, allow_partial=True)
    outs = sorted((STAGING / d / "_out").glob("*/*.parquet"))
    names = [p.parent.name for p in outs]
    total = {c: 0 for c in CATEGORIES}
    for p in outs:
        pf = pq.ParquetFile(p)
        cat = p.parent.name.split("_")[0]
        total[cat] += pf.metadata.num_rows
        cols = pf.schema_arrow.names
        if layout == "v2":
            assert "type" not in cols and "ts" in cols, f"kolom {p.parent.name}: {cols}"
        else:
            sch = flat_schema(cat)
            assert pf.schema_arrow.equals(sch), f"skema {cat} beda:\n{pf.schema_arrow}\nvs\n{sch}"
    assert total == good, f"baris {total} != {good}"
    if layout == "v2":
        assert "polymarket_price_change" in names and "polymarket_last_trade_price" in names, names
    else:
        assert names == ["btc", "polymarket"], names
        pm_t = pq.read_table(STAGING / d / "_out" / "polymarket" / f"{d}.parquet")
        assert set(pm_t.column("type").to_pylist()) == {"book", "trade", "ticker"}
        assert pm_t.column("timestampUtc").null_count == 0
        assert pa.types.is_null(pm_t.schema.field("tickSize").type)
    print(f"[{layout}] tabel/file: {names} | baris: {total}")
    shutil.rmtree(base, ignore_errors=True)


def _selftest_migrate() -> None:
    """Jam 0 dikonversi di layout v2, lalu migrate ke flat, jam 1 dikonversi flat: hasil harus utuh."""
    global LAYOUT, REPO_PREFIX
    base = _selftest_env()
    d, t0 = "2026-01-01", 1767225600000
    LAYOUT, REPO_PREFIX = "v2", "v2"
    for hour in (0, 1):
        btc, pm, utc = _selftest_lines(hour, t0)
        _selftest_write(d, "btc", hour, btc, gz=False)
        _selftest_write(d, "polymarket", hour, pm, gz=False)
    only_h0 = [f for f in eligible_raw(utcnow()) if f[2] == 0]
    for cat, dd, h, f in only_h0:
        convert_hour(cat, dd, h, f, delete_raw=True)
    LAYOUT, REPO_PREFIX = "flat", ""
    migrate_local(d)
    assert not list((STAGING / d).glob("btc_*")) and not list((STAGING / d).glob("polymarket_*"))
    convert_pending()
    publish_all(dry_run=True, only_date=d, allow_partial=True)
    for cat, n in (("btc", 6), ("polymarket", 8)):
        t = pq.read_table(STAGING / d / "_out" / cat / f"{d}.parquet")
        assert t.num_rows == n, f"{cat}: {t.num_rows} != {n}"
        assert t.schema.equals(flat_schema(cat)), f"skema {cat} setelah migrate beda"
        assert t.column("type").null_count == 0, f"type null pada {cat}"
        assert t.column("timestampUtc").null_count == 0
    # timestampUtc hasil rekonstruksi harus sama dengan isoUtc() collector
    _, _, utc = _selftest_lines(0, t0)
    t = pq.read_table(STAGING / d / "_out" / "btc" / f"{d}.parquet")
    expect = {utc(t0 + 1), utc(t0 + 2), utc(t0)}
    assert expect <= set(t.column("timestampUtc").to_pylist()), "timestampUtc rekonstruksi beda"
    print("[migrate] v2 -> flat: baris, skema, type, timestampUtc OK")
    shutil.rmtree(base, ignore_errors=True)


def selftest() -> None:
    _selftest_case("v2")
    _selftest_case("flat")
    _selftest_migrate()
    print("SELFTEST OK")


# ----------------------------------------------------------------------------- main
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("convert")
    c.add_argument("--delete-raw", action="store_true", help="hapus raw lokal setelah dikonversi (Tahap 2)")
    p = sub.add_parser("publish")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--date")
    p.add_argument("--no-drive", action="store_true")
    p.add_argument("--allow-partial", action="store_true")
    p.add_argument("--delete-raw", action="store_true")
    sub.add_parser("status")
    cm = sub.add_parser("compare")
    cm.add_argument("date")
    b = sub.add_parser("backfill")
    b.add_argument("dates", nargs="+")
    sub.add_parser("cardsnippet")
    mg = sub.add_parser("migrate")
    mg.add_argument("dates", nargs="+")
    mg.add_argument("--from-hf", action="store_true")
    mg.add_argument("--revision", default="", help="hash commit HF (kalau folder v2 sudah dihapus dari main)")
    mt = sub.add_parser("_mig_table")  # internal
    for arg in ("date", "cat", "tname", "revision"):
        mt.add_argument(arg)
    sub.add_parser("selftest")
    a = ap.parse_args()

    if a.cmd == "selftest":
        selftest()
    elif a.cmd == "status":
        status()
    elif a.cmd == "compare":
        compare(a.date)
    elif a.cmd == "cardsnippet":
        cardsnippet()
    elif a.cmd == "convert":
        with Lock(0):
            convert_pending(delete_raw=a.delete_raw)
    elif a.cmd == "publish":
        with Lock(1800):
            publish_all(a.dry_run, a.date, a.no_drive, a.allow_partial, a.delete_raw)
    elif a.cmd == "backfill":
        with Lock(1800):
            backfill(a.dates)
    elif a.cmd == "migrate":
        with Lock(1800):
            migrate(a.dates, a.from_hf, a.revision)
    elif a.cmd == "_mig_table":
        _mig_table(a.date, a.cat, a.tname, "" if a.revision == "-" else a.revision)


if __name__ == "__main__":
    main()
