# Alcovia Assistant Tool Service

FastAPI HTTP service exposing the 8 assistant tools behind strict authorization, data-cleaning, and policy enforcement, backed by read-only `data/` JSON files and an in-memory store with `actions_log.jsonl`.

## Run & Test

```bash
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
