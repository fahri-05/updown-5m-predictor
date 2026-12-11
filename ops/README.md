# ops: pipeline raw -> Parquet -> Hugging Face

Dua script untuk mengarsipkan data collector ke Hugging Face dari VPS.

## Persiapan
- Python 3 dengan `pyarrow` dan `huggingface_hub`
- Token HF (write) di `~/.config/hf_token` (izin `chmod 600`)
- Ganti repo tujuan: `export HFV2_REPO=username/nama-dataset`

## hf_v2.py (raw btc/polymarket)
- `convert --delete-raw`: ubah JSONL jam-an jadi Parquet staging (cron tiap jam :10)
- `publish --allow-partial --no-drive`: gabung dan upload 1 commit per hari (cron harian 09:30 UTC)
- `status`: ringkasan kondisi dan alert
- Tanggal pertama yang diproses ada di `~/hf-v2-state/start_date.txt`

## snapshots_hf.py (snapshots)
- Upload file snapshots yang berumur > 15 menit ke repo HF privat (cron tiap jam :20)
- Variabel opsional: `SNAP_REPO`, `SNAP_DIR`, `SNAP_TOKEN_FILE`, `SNAP_MIN_AGE_MIN`, `SNAP_BATCH`

## Contoh crontab
10 * * * * python3 ~/updown-5m-predictor/ops/hf_v2.py convert --delete-raw >> ~/hf-v2.log 2>&1
30 9 * * * python3 ~/updown-5m-predictor/ops/hf_v2.py publish --allow-partial --no-drive >> ~/hf-v2.log 2>&1
20 * * * * python3 ~/updown-5m-predictor/ops/snapshots_hf.py >> ~/snapshots-hf.log 2>&1
