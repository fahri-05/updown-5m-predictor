# ops: raw -> Parquet -> Hugging Face pipeline

Two scripts to archive the collector data to Hugging Face from a VPS.

## Prerequisites
- Python 3 with `pyarrow` and `huggingface_hub`
- HF write token at `~/.config/hf_token` (permissions `chmod 600`)
- To change the target repo: `export HFV2_REPO=username/dataset-name`

## hf_v2.py (raw btc/polymarket)
- `convert --delete-raw`: convert finished hourly JSONL into Parquet staging (cron hourly at :10)
- `publish --allow-partial --no-drive`: merge and upload as a single commit per day (daily cron at 09:30 UTC)
- `status`: condition summary and alerts
- The first date eligible for processing is stored in `~/hf-v2-state/start_date.txt`

## snapshots_hf.py (snapshots)
- Upload snapshot files older than 15 minutes to the private HF repo (cron hourly at :20)
- Optional env vars: `SNAP_REPO`, `SNAP_DIR`, `SNAP_TOKEN_FILE`, `SNAP_MIN_AGE_MIN`, `SNAP_BATCH`

## Example crontab
10 * * * * python3 ~/updown-5m-predictor/ops/hf_v2.py convert --delete-raw >> ~/hf-v2.log 2>&1
30 9 * * * python3 ~/updown-5m-predictor/ops/hf_v2.py publish --allow-partial --no-drive >> ~/hf-v2.log 2>&1
20 * * * * python3 ~/updown-5m-predictor/ops/snapshots_hf.py >> ~/snapshots-hf.log 2>&1
