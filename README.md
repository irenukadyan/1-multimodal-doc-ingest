# multimodal-doc-ingest

A **headless, configuration-driven, multi-format document ingestion engine** with safe deterministic identity resolution, bounding-box/confidence provenance, and a clean versioned handoff contract for downstream RAG systems.

- **License:** [MIT](LICENSE)
- **Python:** `>=3.10` (3 core dependencies: `pdfplumber`, `requests`, `python-dotenv`)
- **Offline-capable:** Tests, config validation, digital PDF/DOCX/text parsing, and deterministic identity resolution run with **zero API keys**
- **No UI lock-in:** Headless API + CLI + JSON sidecars + optional folder/webhook HITL sinks

## Table of Contents
- [Why This Repo Exists](#why-this-repo-exists)
- [Prerequisites](#prerequisites)
- [Quickstart](#quickstart)
- [End-to-End Workflow (All Document Variations)](#end-to-end-workflow-all-document-variations)
- [What You Can Customize](#what-you-can-customize)
- [CLI Commands](#cli-commands)
- [HTTP API & Authentication](#http-api--authentication)
- [Headless HITL Design & Output Contract](#headless-hitl-design--output-contract)
- [Tests](#tests)
- [Production Readiness & Security Checklist](#production-readiness--security-checklist)
- [Contributing & Documentation](#contributing--documentation)
- [License](#license)

---

## Why This Repo Exists

Enterprise RAG fails most often at ingestion: mixed digital/scanned PDFs, embedded charts, split multi-page tables, prompt injections, duplicate files, and unsafe patient/entity merges. This repo solves **ingestion and identity resolution cleanly as one standalone backend service** so downstream repos stay decoupled:

| Repo | Responsibility |
|---|---|
| **`multimodal-doc-ingest` (this repo)** | Source connectors, multi-format extraction, OCR/VLM fallback, deterministic identity resolution, `PENDING_HITL` quarantine, `access_labels` emission, sidecar/catalog output. |
| **`adaptive-hybrid-rag`** *(downstream)* | Indexes **only** `rag_eligible: true` documents (`schema_version` major `1`) and applies ABAC metadata filters at retrieval time. |
| **`llm-guardrail-gateway`** *(edge)* | End-user auth/RBAC, break-the-glass emergency access, TLS, enterprise DLP (Presidio NER), XML sandboxing. |
| **`mcp-domain-agents`** *(orchestration)* | Tool permissions, role-scoped memory, Supervisor agents. |

---

## Prerequisites

### Required (local / offline mode)
- **Python 3.10+** (verified on Python 3.14 Windows; Dockerfile uses Python 3.12-slim)
- **Packages** in `requirements.txt`: `pdfplumber>=0.11.0`, `requests>=2.31.0`, `python-dotenv>=1.0.0`
- **No API keys or cloud services required** for offline testing, digital PDFs, DOCX, structured text, or identity resolution.

### Optional (for live OCR, LLM fallback, or containers)
- **Azure Document Intelligence** (`AZURE_DOC_INTEL_ENDPOINT`, `AZURE_DOC_INTEL_KEY`) — recommended primary OCR for **scanned PDFs and standalone images** (`model_id: "prebuilt-layout"`, `output_format: "markdown"` by default for structured tables + headings + word-level confidence/bboxes; switchable to `"prebuilt-read"` in `configs/ocr.json`). *(Free F0 tier: first 2 pages per request, 4 MB limit; use `--workers 2` to avoid throttling.)*
- **BYOM OpenAI-compatible VLM (default: Groq `qwen/qwen3.8-27b`)** — dedicated **annotation provider for embedded charts, diagrams, and visuals** in PDFs and DOCX (plus optional OCR fallback `byom_vlm`). Swap to any OpenAI-compatible endpoint (Groq, OpenAI, Azure OpenAI, vLLM, or Ollama) via `configs/ocr.json` or `.env`.
- **BYOM OpenAI-compatible text LLM** — optional conditional metadata fallback when deterministic extraction leaves gaps.
- **Docker** — optional, for containerized deployment.

---

## Quickstart

### Windows (PowerShell)
```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
Copy-Item .env.example .env   # optional; leave blank for offline mode

.\.venv\Scripts\python.exe ingest_cli.py validate-config
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe quickstart.py
```

### Linux / macOS
```bash
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
cp .env.example .env          # optional; leave blank for offline mode

./.venv/bin/python ingest_cli.py validate-config
./.venv/bin/python -m unittest discover -s tests -v
./.venv/bin/python quickstart.py
```

### Ingest Your Own Folder or File
```powershell
.\.venv\Scripts\python.exe ingest_cli.py ingest "C:\path\to\documents" --workers 4
```

---

## End-to-End Workflow (All Document Variations)

Full rationale and design tradeoffs live in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Below is the exact step-by-step data flow.

```text
SourceConnector (local path / file:// / registered S3, Blob, GCS, SFTP, EHR API)
  -> [1] Size limit (pre-read + post-read) & magic-byte header validation
  -> [2] SHA-256 deduplication against catalog.db (unique index; skips dupes at $0 cost)
  -> [3] Format & quality routing (MultiFormatLoader):
         - Digital PDF          -> pdfplumber layout text + table stitching (no OCR)
         - Digital PDF + Chart/Diagram -> text + 300-DPI cropped PNGs spliced inline -> Groq Qwen VLM annotation (fallback: OCR)
         - Scanned/Garbled PDF         -> 300-DPI capped render -> Azure OCR (fallback: BYOM VLM)
         - Standalone Image            -> MIME detect -> save asset -> Azure OCR with bbox/confidence
         - DOCX                        -> XML headings/paragraphs/tables + embedded charts/diagrams -> VLM annotation (fallback: OCR)
         - TXT/MD/CSV/JSON/HTML -> BOM-safe decode -> Markdown normalization
  -> [4] [UNCLEAR] low-conf tagging -> prompt-injection scan (quarantines if hit)
  -> [5] OCR field_evidence (bbox + confidence) -> deterministic IdentityService
         (role-labelled extraction -> format/OCR caps -> strict-scope scoring)
  -> [6] Optional conditional small BYOM LLM fallback (gaps only; disagreement -> HITL)
  -> [7] Fail-closed access_labels -> atomic sidecar JSON v1.0 + HITL sink + catalog.db
```

### Step-by-Step by Variation

1. **Deterministic digital PDF (no charts)** — `route: DIGITAL_LAYOUT`
   - `pdfplumber` checks page count (`<= max_pages`) and readable text density (`>= 50` non-space chars, no garbled encoding, `>= 60%` alphanumeric).
   - Extracts layout-preserving text (`x_tolerance=2`), flushes page cache for flat RAM, and stitches tables split across pages (stripping repeated headers).
   - **No OCR or LLM called.** Identity is parsed deterministically from columnar or stacked blocks (`PATIENT/DOB/MRN/LAB PATIENT ID/ACCOUNT #`), normalized, and scored against `identity.db`.

2. **Digital PDF with embedded charts / diagrams / visuals** — `route: DIGITAL_LAYOUT+VLM_ANNOTATED_VISUAL` *(or `OCR_CROPPED_VISUAL` on fallback)*
   - Keeps native text exact for text regions.
   - Finds embedded visuals `>= 100×100px`, sorts top-to-bottom, crops each at capped 300 DPI (`max_render_pixels` prevents OOM), saves PNG to `output/visuals/`.
   - Sends each crop to the dedicated **`annotation`** VLM (default: **Groq `qwen/qwen3.8-27b`** in `configs/ocr.json`) with a chart/diagram prompt converting charts to Markdown tables and diagrams to structured node/relationship descriptions (falling back to `ocr_provider` if unavailable).
   - Splices the result **inline** at its exact Y-coordinate (`<!-- VISUAL_ANNOTATION_START --> ... <!-- VISUAL_ANNOTATION_END -->`); if neither provider is configured, inserts a `VISUAL_ASSET_SAVED` marker.

3. **Scanned / faxed / garbled PDF** — `route: OCR_SCANNED_PAGE`
   - Triggered per page when native text is missing, too sparse, or garbled.
   - Renders the page at capped DPI and sends it to `AzureReadProvider` (default primary, returning word-level confidence + bounding boxes via spans). On `OcrError`, falls back to `ByomVlmProvider`.
   - If no OCR provider is configured, marks `OCR_UNAVAILABLE` and skips guessing.
   - Tokens with confidence `< 0.60` become `[UNCLEAR]`. Extracted fields match back to OCR blocks (`field_evidence`) so low confidence (`< 0.75` UNUSABLE, `< 0.90` REVIEW) automatically forces `PENDING_HITL`.

4. **Standalone image (`.png`, `.jpg`, `.jpeg`, `.tif`, `.tiff`, `.bmp`, `.webp`)** — `route: OCR_IMAGE`
   - Validates magic bytes, detects true MIME type, saves asset to `output/visuals/`, calls `OcrProvider.extract()` directly, and follows the exact same `[UNCLEAR]` → `field_evidence` → identity → sidecar flow as scanned PDFs.

5. **Word document (`.docx`)** — `route: DOCX_XML` *(or `DOCX_XML+VLM_ANNOTATED_IMAGE` / `OCR_EMBEDDED_IMAGE`)*
   - Opens ZIP in memory (no LibreOffice needed), converts headings/paragraphs and `<w:tbl>` tables to Markdown in document order.
   - Extracts `word/media/*` images (charts, diagrams, screenshots) to `output/visuals/` and sends them to the **`annotation`** VLM (default: **Groq `qwen/qwen3.8-27b`**, fallback to `ocr_provider`), appending inline annotations (or logging `DOCX_IMAGE_SKIPPED_NO_OCR` if neither is configured).

6. **Text & structured files (`.txt`, `.md`, `.csv`, `.tsv`, `.json`, `.html`, `.htm`)** — `route: TEXT*`
   - Decodes with `utf-8-sig` → `utf-16` → `cp1252` fallback.
   - Converts CSV/TSV to Markdown pipe tables, pretty-prints validated JSON, strips `<script>/<style>` from HTML, and runs the same safety, identity, and sidecar stages.

7. **Outcome routing (every variation)**
   - **Confirmed (`CONFIRMED`, `master_id` set, `rag_eligible: true`):** Ready for downstream RAG indexing.
   - **Quarantined (`PENDING_HITL`, `master_id: null`, `rag_eligible: false`):** Triggered by missing identity, DOB/ID conflict, gray-zone score, suspect ID format, low/medium OCR confidence, LLM disagreement, prompt injection, or corrupt/oversized input. Dispatched to configured `hitl_output` sink (`catalog_only` | `folder` | `webhook`).
   - **Duplicate (`CACHE_DEDUP`, `duplicate: true`):** Matching SHA-256 hash already exists in `catalog.db`; skipped immediately.

### Step-by-Step Data Workflow (Input → Output)
1. **Receive:** `SourceDocument` (path, `file://`, registered custom connector URI, or `POST /ingest/path`) enters `BatchIngestRunner` under a shared `run_id`.
2. **Guard & Dedup:** Size cap (pre-read + post-read) → SHA-256 lookup in `catalog.db` (`CACHE_DEDUP` if seen) → magic-byte header check.
3. **Extract & Structure:** `MultiFormatLoader` runs `pdfplumber` layout parsing + table stitching for digital PDFs, crops embedded charts/diagrams for the `annotation` VLM (spliced inline in PDFs; appended after body blocks in DOCX), routes scanned PDF pages/standalone images to Azure OCR (falling back to BYOM VLM on `OcrError`), and converts TXT/CSV/JSON/HTML to Markdown.
4. **Tag & Scan:** Replaces OCR tokens `< 0.60` with `[UNCLEAR]`, writes `output/markdown/<doc_id>_<stem>.md`, and runs prompt-injection detection (quarantines hits immediately).
5. **Link Evidence & Resolve Identity:** `match_field_evidence()` attaches OCR bounding boxes and per-field confidence scores → `IdentityService` performs deterministic extraction, format/OCR confidence capping (`< 0.75` low-confidence OCR quarantines to `PENDING_HITL` instead of silently calling a VLM), strict-scope blocking (`identity.db`), and multi-field scoring.
6. **Enrich & Label:** Optional conditional small BYOM LLM fallback runs *only* on gaps (disagreement forces `PENDING_HITL`); `_build_access_labels()` stamps fail-closed `tenant_id`, `facility`, `department`, `sensitivity`, and `care_team`.
7. **Emit & Commit:** Atomically writes `output/sidecars/<doc_id>.json` (`schema_version: "1.0"`) → dispatches `PENDING_HITL` docs to the configured HITL sink (`catalog_only` | `folder` | `webhook`) → commits to `catalog.db` + appends non-PHI `audit_events`.
8. **Handoff:** Downstream RAG reads **only** `rag_eligible: true` sidecars + Markdown; external review tools fetch `GET /hitl/{doc_id}` (or consume `hitl_queue/` / webhook) and submit decisions to `POST /hitl/{doc_id}`.

---

## What You Can Customize

Every JSON file in `configs/` is **validated against its matching schema** in `configs/schemas/` at startup and via `python ingest_cli.py validate-config`. Invalid configs, duplicate keys, `NaN`, or safety-floor violations fail loudly.

### 1. Configuration Files (`configs/`)

| File | What to customize | Key options & safety notes |
|---|---|---|
| `configs/ingest.json` | Source connector, extensions, batching, extraction, guardrails, drift, access labels, headless HITL sink, API | `input_source` (`connector`, `source_dir`, `recursive_scan`, `supported_extensions`), `batch_processing` (`max_workers`, `micro_batch_size`, `dlq_filename`), `extraction` (`vlm_dpi`, `visual_min_px`, `max_render_pixels`, `cleanup_scan_images`, `extract_pdf_visuals`), `guardrails` (`max_file_size_mb`, `max_pages`, `mask_pii_before_llm`, `quarantine_prompt_injection`), `drift` (`null_rate_threshold`, `min_samples`), `identity` (`active_profile`, `enable_llm_metadata_fallback`, `quarantine_new_entity_without_strong_evidence`), `access_labels` (`default_tenant_id`, `default_sensitivity`, `sensitivity_by_doc_type`), `hitl_output` (`mode`: `catalog_only` \| `folder` \| `webhook`, `queue_dir`, `confidence_threshold`, webhook retries/timeouts), `api` (`host`, `port`, `max_body_bytes`, `require_auth`). |
| `configs/facilities.json` | Facility names used to scope MRNs & billing accounts | Exact printed names. Same MRN at two facilities = **two distinct IDs**. |
| `configs/identity_profiles.json` | Matching weights & thresholds per profile (`provider-clinical`, `provider-revenue-cycle`, `payer-claims`, or custom) | Code enforces safety floors: `auto_link_threshold >= 0.85`, `review_threshold <= auto_link_threshold`, `minimum_agreeing_fields >= 2` (int), `runner_up_margin >= 0.03`, finite weights summing to `[0.5, 1.0]`. |
| `configs/ocr.json` | Scanned-page OCR provider, **chart/diagram annotation VLM**, fallback, HITL mode | `ocr` (default `azure`, fallback `byom_vlm` for scans/images); `annotation` (default `byom_vlm` on Groq `qwen/qwen3.8-27b` with chart/diagram prompt, fallback `ocr`); `hitl.mode`: `enabled`, `disabled_quarantine`, or `disabled_auto` (requires `allow_unsafe_auto_link: true`). |
| `configs/llm.json` | Optional BYOM text LLM policy for conditional metadata fallback | Model, temperature, retries, timeout, and env var references (`base_url_env`, `api_key_env`). Endpoint URLs stay in `.env` (`OPENAI_COMPAT_BASE_URL` or `LLM_BASE_URL`). |

### 2. Environment Variables (`.env`)

Copy `.env.example` to `.env` (UTF-8 with or without BOM is supported). Never commit `.env`.

| Variable | Purpose | Required? |
|---|---|---|
| `INGEST_API_KEY` | Service key for `/metrics`, `/drift`, `/catalog/{master_id}`, `/platform`, `POST /ingest`, `POST /ingest/path` | When `api.require_auth: true` |
| `HITL_API_KEY` | Separate key for `GET /hitl`, `GET /hitl/{doc_id}`, `POST /hitl/{doc_id}`, `GET /audit` | When `api.require_auth: true` |
| `HITL_WEBHOOK_URL` / `HITL_WEBHOOK_TOKEN` | Webhook URL & optional Bearer token for headless HITL | When `hitl_output.mode: "webhook"` |
| `INGEST_HOST` / `INGEST_PORT` | Override API bind host/port | Optional |
| `OCR_PROVIDER` | Override OCR provider (`azure` \| `byom_vlm` \| `groq_vision` \| `none`) | Optional |
| `AZURE_DOC_INTEL_ENDPOINT` / `AZURE_DOC_INTEL_KEY` | Azure Document Intelligence endpoint & key | Only for `azure` OCR |
| `OPENAI_COMPAT_BASE_URL` | **Single shared URL** for OpenAI-compatible text LLM, VLM OCR fallback, and chart/diagram annotation (e.g. Groq or Ollama/vLLM) | Only for cloud/custom endpoints |
| `GROQ_API_KEY` / `LLM_API_KEY` | API key for cloud OpenAI-compatible LLM/VLM (not needed for `localhost`/`127.0.0.1`) | Only for cloud LLM/VLM |
| `LLM_BASE_URL` / `LLM_MODEL` | Optional per-service override for text LLM endpoint/model | Optional |
| `OCR_VLM_BASE_URL` / `OCR_VLM_MODEL` | Optional per-service override for VLM OCR fallback endpoint/model | Optional |
| `ANNOTATION_VLM_BASE_URL` / `ANNOTATION_VLM_MODEL` | Optional per-service override for chart/diagram annotation VLM (default `qwen/qwen3.8-27b`) | Optional |

### 3. Code Extension Points
- **Custom storage/system connectors** (`src/connectors.py`): Implement `SourceConnector` and call `register_connector("s3", S3Connector)`. See [docs/CONNECTORS.md](docs/CONNECTORS.md).
- **New document formats** (`src/document_loaders.py`): Add a branch in `MultiFormatLoader.load()` and add the extension to `configs/ingest.json`.
- **New identity document templates** (`src/identity_extractors.py`): Add a role-labelled parser returning `PartyIdentity` (`patient` / `guarantor` / `insured`).
- **New OCR providers** (`src/ocr_providers.py`): Implement `OcrProvider.extract(data, content_type) -> OcrResult` and register in `_build_single()`.

---

## CLI Commands
```powershell
python ingest_cli.py validate-config
python ingest_cli.py ingest <file-or-folder-or-uri> [--workers 4]
python ingest_cli.py metrics
python ingest_cli.py drift
python ingest_cli.py hitl
python ingest_cli.py resolve-hitl <doc_id> --master-id <ME-...>
python ingest_cli.py resolve-hitl <doc_id> --reject
```

## HTTP API & Authentication
```powershell
python server.py
```
- **Open probes:** `GET /health`, `GET /ready`
- **Ingest scope (`INGEST_API_KEY`):** `GET /metrics`, `GET /drift`, `GET /catalog/{master_id}`, `GET /platform`, `POST /ingest`, `POST /ingest/path`
- **HITL scope (`HITL_API_KEY`):** `GET /hitl`, `GET /hitl/{doc_id}`, `POST /hitl/{doc_id}`, `GET /audit`

Splitting `INGEST_API_KEY` and `HITL_API_KEY` enforces separation of duties: automated ingestion jobs cannot approve their own HITL matches.

---

## Headless HITL Design & Output Contract

This repository provides a **headless, configuration-driven extraction engine** with no built-in GUI. For HITL workflows, it outputs structured JSON — including `run_id`, `doc_id`, `master_id`/`candidate_master_id`, per-field confidence scores, OCR bounding boxes (`field_evidence`), and source image/asset references (`source_uri`, `assets`) — via `GET /hitl/{doc_id}`, atomic file drops (`hitl_output.mode: "folder"`), or webhooks (`hitl_output.mode: "webhook"`). Organizations can plug this directly into existing internal tools (Label Studio, Retool, EHR portals) without UI lock-in or browser session/cookie overhead.

### Example Sidecar JSON (`output/sidecars/<doc_id>.json`)
```json
{
  "schema_version": "1.0",
  "run_id": "run_9a1b2c3d4e5f",
  "doc_id": "doc_85aeb8243185",
  "doc_type": "clinical_note",
  "route": "OCR_SCANNED_PAGE",
  "master_id": null,
  "candidate_master_id": "ME-43EDC8C3C5504782",
  "resolution_status": "PENDING_HITL",
  "resolution_reason": "OCR_LOW_CONFIDENCE:0.62",
  "rag_eligible": false,
  "source_uri": "/data/scans/P001_NOTE.pdf",
  "md_path": "output/markdown/doc_85aeb8243185_P001_NOTE.md",
  "assets": ["output/visuals/P001_NOTE_p1_scan.png"],
  "fields": { "patient_name": "Miranda, Madeline J", "dob": "1956-03-19", "mrn": "RB5981233", "facility": "Riverbend Regional Medical Center" },
  "field_evidence": {
    "mrn": { "value": "RB5981233", "confidence": 0.62, "bbox": [10, 60, 160, 75], "page": 1, "matched_text": "MRN: RB5981233" }
  },
  "access_labels": { "tenant_id": "default", "facility": "Riverbend Regional Medical Center", "department": "Hospital Medicine", "sensitivity": "clinical", "care_team": ["Kevin Calhoun, MD"] },
  "metadata_source": "deterministic",
  "flags": []
}
```

### Output Layout
```text
output/
├── markdown/<doc_id>_<stem>.md   # Canonical reading-order Markdown
├── visuals/<assets>.png          # Cropped PDF charts, DOCX images, optional scan renders
├── sidecars/<doc_id>.json        # Versioned v1.0 RAG handoff contract
├── hitl_queue/<doc_id>.json      # Optional file-drop HITL queue (hitl_output.mode="folder")
├── catalog.db                    # SQLite WAL: documents + persistent audit_events
├── identity.db                   # SQLite WAL: master_identity + master_identifiers + identity_conflicts
└── dlq_errors.jsonl              # Isolated batch failures (created only on error)
```

---

## Tests
```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```
All **33 unit & integration tests** run offline with zero API keys and isolated temporary directories.

---

## Production Readiness & Security Checklist

Ready today for local testing, connector integration, Docker deployment, and RAG handoff on **synthetic/non-PHI data**. Before processing **live regulated PHI**, pair it with:
1. Edge TLS + auth/RBAC gateway (`llm-guardrail-gateway`) and BAA-covered or on-prem OCR/LLM endpoints.
2. PostgreSQL + distributed queue workers (SQS/Kafka) instead of single-node SQLite/`ThreadPoolExecutor`.
3. NER-based DLP (e.g., Microsoft Presidio) if outbound cloud LLMs are enabled.
4. Downstream HITL review tool connected via `GET /hitl/{doc_id}` / `folder` / `webhook`, merge/unmerge lifecycle handling, and threshold calibration on a labeled corpus (`src/eval_harness.py`).

*(Enable `"quarantine_new_entity_without_strong_evidence": true` in `configs/ingest.json` if you want sparse bills without DOB/MRN to wait in HITL instead of creating a new master entity before a clinical/claim doc arrives.)*

---

## Contributing & Documentation
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — Step-by-step workflows, ingestion approaches compared, 10 design decisions & rejected alternatives.
- [docs/CONNECTORS.md](docs/CONNECTORS.md) — Building and registering custom source connectors.
- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) — Local, API, Docker, and production deployment steps.
- [docs/EVENT_SCHEMA.md](docs/EVENT_SCHEMA.md) — Audit events and ingestion route codes.
- [docs/adr/002-healthcare-identity-profiles.md](docs/adr/002-healthcare-identity-profiles.md) — Identity resolution safety invariants.

Issues and pull requests are welcome. Please run `ingest_cli.py validate-config` and `python -m unittest discover -s tests -v` before opening a PR, and never commit real PHI or `.env` files.

## License
Distributed under the [MIT License](LICENSE).
