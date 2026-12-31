# Deployment Guide

## 1. Local Setup (Windows PowerShell)
```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
Copy-Item .env.example .env  # optional; tests/demo run with no keys
python ingest_cli.py validate-config
python quickstart.py
python ingest_cli.py ingest .\samples
```

## 2. Running the HTTP API
```powershell
python server.py
# Probe:
curl http://127.0.0.1:8080/health
curl http://127.0.0.1:8080/ready
```
Set `INGEST_API_KEY` in `.env` and `"require_auth": true` in `configs/ingest.json` before exposing beyond localhost.

## 3. Docker
```bash
docker build -t multimodal-doc-ingest .
docker run -p 8080:8080 -e INGEST_API_KEY=change-me -v "$(pwd)/output:/app/output" multimodal-doc-ingest
```

## 4. Production Notes (Before Live PHI)
- Place behind TLS + your edge auth/RBAC gateway (`llm-guardrail-gateway`).
- Use BAA-covered OCR/LLM endpoints (Azure Document Intelligence private endpoint / on-prem vLLM or Ollama) and pair regex masking with NER DLP (e.g. Microsoft Presidio).
- Swap SQLite (`catalog.db` / `identity.db`) for PostgreSQL and front `BatchIngestRunner` with SQS/Kafka workers for multi-node horizontal scale.
- Wire `PENDING_HITL` rows into a reviewer UI; calibrate identity thresholds on a labeled corpus using `src/eval_harness.py`.
