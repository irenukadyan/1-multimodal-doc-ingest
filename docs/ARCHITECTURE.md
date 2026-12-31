# Architecture & Design Decisions

This document explains how `multimodal-doc-ingest` is structured, the ingestion strategies available in the ecosystem, what we adopted and why, and the tradeoffs/alternatives we explicitly rejected.

---

## 1. System Overview

```mermaid
flowchart TD
    S["SourceConnector (local path / file:// / registered S3, Blob, GCS, SFTP, EHR API)"]
    G["Stage 1: Size, Magic-Byte & Page-Cap Guardrails"]
    D["Stage 2: SHA-256 Content-Hash Dedup (SQLite WAL)"]
    L["Stage 3: MultiFormatLoader (PDF triage/crop/stitch, DOCX XML, Images, TXT/CSV/JSON/HTML)"]
    Q["Stage 4: Quality Gate (CRLF-safe), [UNCLEAR] Tagging & Injection Quarantine"]
    I["Stage 5: IdentityService (Deterministic Extractors -> Validation -> Strict-Scope Scoring)"]
    F["Optional Conditional BYOM LLM Fallback (gaps only; disagreement -> HITL)"]
    O["Outputs: Markdown + Visuals + Sidecar JSON v1.0 + catalog.db + identity.db"]

    S --> G --> D --> L --> Q --> I --> F --> O
```

## 1a. Step-by-Step End-to-End Workflows by Document Variation

Every document — regardless of format — passes through the same **common entry gates** and **common exit stages**. Only **Stage 3 (extraction)** branches by format and page quality.

### Common Entry (Stages 1–2)
1. **Trigger:** Caller passes a file/folder path, `file://` URI, registered custom URI (`s3://...`, `azblob://...`), or `POST /ingest/path`. `BatchIngestRunner` assigns one shared `run_id` (`run_<hex>`) for the whole batch and schedules bounded parallel micro-batches (`ThreadPoolExecutor`).
2. **Pre-read size guardrail:** Checks `SourceDocument.size_bytes <= max_file_size_mb` *before* calling `reader()`. Oversized files quarantine immediately (`GUARDRAIL_REJECTED`, `rag_eligible=false`).
3. **Read & post-read size re-check:** Reads bytes, re-verifies `len(data)` against `max_file_size_mb`, computes SHA-256 `file_hash`.
4. **Idempotency check:** Looks up `file_hash` in `catalog.db`. If already ingested, emits `document.duplicate` audit event and returns `route="CACHE_DEDUP"`, `duplicate=true` (zero OCR/LLM cost).
5. **Magic-byte check:** Validates binary header (`.pdf` → `%PDF-`, `.docx` → `PK..`, `.png`/`.jpg`/`.tif`/`.bmp`/`.webp`). Corrupt/spoofed files quarantine (`CORRUPT_HEADER`, `rag_eligible=false`).

### Stage 3 Variations (Format & Quality Routing)

| Variation | Step-by-Step Path in `MultiFormatLoader` | Route Emitted | OCR Needed? |
|---|---|---|---|
| **A1. Digital PDF (text & tables only)** | 1. Open via `pdfplumber.open(BytesIO(data))`; verify `1 <= pages <= max_pages`.<br>2. For each page, extract layout-aware text (`extract_text(layout=True, x_tolerance=2)`).<br>3. `_is_readable_page_text()` passes (`>= 50` non-space chars, no `GARBLED_TEXT_LAYER`, `>= 60%` alphanumeric).<br>4. No images `>= visual_min_px` (100px) → keep native text verbatim.<br>5. Call `page.flush_cache()` to keep RAM flat.<br>6. Run `stitch_cross_page_tables()` to merge split tables and strip repeated headers. | `DIGITAL_LAYOUT` | **No** (fast, free, exact) |
| **A2. Digital PDF with embedded charts/diagrams** | 1–3. Same readable-page check as A1.<br>4. Sort visuals `>= 100×100px` top-to-bottom by `top` coordinate.<br>5. Slice text **above** each visual → crop visual at `_safe_dpi()` (capped 300 DPI / `max_render_pixels`) → save PNG to `output/visuals/` → send crop to dedicated **`annotation_provider`** (default: **Groq `qwen/qwen3.8-27b`** with chart/diagram prompt, falling back to `ocr_provider`) and splice inline as `<!-- VISUAL_ANNOTATION_START -->...<!-- VISUAL_ANNOTATION_END -->` (else `VISUAL_ASSET_SAVED` marker) → extract text **below** last visual.<br>6. Flush page cache & stitch cross-page tables. | `DIGITAL_LAYOUT+VLM_ANNOTATED_VISUAL` *(or `OCR_CROPPED_VISUAL` on fallback)* | **VLM for charts/diagrams** (fallback: OCR) |
| **B. Scanned / faxed / garbled PDF** | 1. `pdfplumber` returns empty, `< 50` chars, garbled (`\ufffd`/control chars), or `< 60%` alphanumeric text.<br>2. Compute `_safe_dpi()` capped by `max_render_pixels`.<br>3. Render full page to PNG bytes (optionally saved to `output/visuals/` unless `cleanup_scan_images: true`).<br>4. Send PNG to `OcrProvider.extract()` (`AzureReadProvider` primary for calibrated word confidence + bboxes; falls back to `ByomVlmProvider` on `OcrError`).<br>5. Tag OCR blocks with `page = p_idx`; if no OCR provider exists, emit `OCR_UNAVAILABLE` warning. | `OCR_SCANNED_PAGE` *(or `OCR_UNAVAILABLE` / `OCR_ERROR`)* | **Yes (per scanned page)** |
| **C. Standalone image (`.png`, `.jpg`, `.jpeg`, `.tif`, `.tiff`, `.bmp`, `.webp`)** | 1. Detect real MIME type from magic bytes.<br>2. Save copy to `output/visuals/`.<br>3. Call `OcrProvider.extract(data, mime)` directly (no PDF step).<br>4. Preserve returned `OcrBlock(text, confidence, bbox, page)` objects. | `OCR_IMAGE` *(or `OCR_UNAVAILABLE` / `OCR_ERROR`)* | **Yes** |
| **D. Word document (`.docx`)** | 1. Open ZIP in memory; validate `word/document.xml` exists.<br>2. Walk `<w:body>` in reading order: paragraphs & `HeadingN` → Markdown headings/text; `<w:tbl>` → Markdown pipe tables.<br>3. Scan `word/media/*` for embedded charts/diagrams/images → save to `output/visuals/` → send to **`annotation_provider`** (default: Groq `qwen/qwen3.8-27b`, fallback to `ocr_provider`) and append inline annotation (else record `DOCX_IMAGE_SKIPPED_NO_OCR` warning). | `DOCX_XML` *(or `DOCX_XML+VLM_ANNOTATED_IMAGE` / `OCR_EMBEDDED_IMAGE`)* | **VLM for embedded charts/diagrams** |
| **E. Text / structured files (`.txt`, `.md`, `.csv`, `.tsv`, `.json`, `.html`, `.htm`)** | 1. Decode with `utf-8-sig` → `utf-16` → `cp1252` fallback.<br>2. `.txt`/`.md` kept as-is; `.csv`/`.tsv` converted to Markdown pipe table; `.json` validated & pretty-printed in fenced block; `.html`/`.htm` strips `<script>/<style>` and extracts readable text. | `TEXT` / `TEXT_TABLE` / `TEXT_JSON` / `TEXT_HTML` | **No** |

*(Mixed PDFs combine routes per page automatically — e.g., page 1 digital + page 2 scanned emits `DIGITAL_LAYOUT+OCR_SCANNED_PAGE`.)*

### Common Exit (Stages 4–6)
1. **Uncertainty & safety tagging:** Low-confidence OCR tokens (`confidence < 0.60`) are replaced at word boundaries with `[UNCLEAR]`. Canonical Markdown is written to `output/markdown/<doc_id>_<stem>.md`.
2. **Prompt-injection scan:** NFKC-normalized, zero-width-stripped regex scan. If hit → skips LLM & identity linking, forces `status="PENDING_HITL"`, `master_id=None`, `rag_eligible=false`.
3. **OCR field-level evidence linking:** When OCR blocks exist, `match_field_evidence()` maps extracted fields (`patient_name`, `dob` incl. raw format, `mrn`, `facility`, typed IDs) to `{value, confidence, bbox, page, matched_text}` and passes numeric confidences into `IdentityService`.
4. **Deterministic identity resolution:** `extract_parties()` (columnar + stacked layouts; `patient` vs `guarantor` vs `insured`) → `normalize_dob()` / `parse_name()` → `validate_identity()` + `confidence_cap()` (`<0.75` UNUSABLE, `<0.90` REVIEW) → strict-scope blocking (`identity.db` WAL) → Option C multi-field scoring with conflict blocking and safety floors:
   - `AUTO_LINK` → attaches IDs to crosswalk, `status="CONFIRMED"`, `master_id` set
   - `NEW_ENTITY` → creates 64-bit `ME-<hex>` (or quarantines if `quarantine_new_entity_without_strong_evidence: true` and no DOB/strong ID)
   - `REVIEW` / missing identity / format or OCR cap → `status="PENDING_HITL"`, `master_id=None`
5. **Conditional small-LLM fallback (optional, off by default):** Only runs if `enable_llm_metadata_fallback: true` AND (`doc_type == "general_document"`, identity is missing, or `facility`/`patient_name` is blank). Uses PII-masked head+tail excerpt; never overwrites deterministic MRN/DOB; disagreement sets `LLM_IDENTITY_DISAGREEMENT:*` and forces `PENDING_HITL`.
6. **Fail-closed `access_labels`:** Connector metadata → `configs/ingest.json` `sensitivity_by_doc_type` (unknown → `"restricted"`) → explicit header extraction (`Service:`/`Department:`, `Author:`/`Attending:`/`Ordering Provider`). LLM-guessed `doc_type` never downgrades `sensitivity`.
7. **Atomic sidecar, HITL sink & catalog commit:**
   - Writes `output/sidecars/<doc_id>.json` atomically (`schema_version: "1.0"`, `run_id`, `rag_eligible`, `field_evidence`, `access_labels`, `identity_evidence`).
   - If `status == "PENDING_HITL"`, dispatches via `hitl_output.mode` (`catalog_only` | `folder` | `webhook`).
   - Atomically inserts into `catalog.db` (`UNIQUE(file_sha256)`) and appends a non-PHI `audit_events` row (`document.confirmed` or `document.quarantined`). On concurrent duplicate race, orphan Markdown/sidecar files are cleaned up.

### Implementation Nuances (Current Behavior)
- **Inline visual placement:** In **PDFs**, chart/diagram VLM annotations are spliced inline at their exact Y-coordinate. In **DOCX**, embedded images from `word/media/` are currently appended after body text/tables rather than at the exact `<w:drawing>` paragraph position.
- **OCR → VLM fallback trigger:** For scanned PDFs and standalone images, `FallbackOcrProvider` falls back from Azure OCR to VLM on **errors/timeouts** (`OcrError`). If Azure succeeds with very low confidence (`< 0.75`), the pipeline **quarantines to `PENDING_HITL`** instead of silently letting a VLM overwrite low-confidence identity fields.

### Step-by-Step Data Workflow (Concrete Trace)
1. **Input:** `SourceDocument(uri, filename, extension, size_bytes, reader, metadata)` arrives from `LocalPathConnector` or a registered custom connector (`s3://`, `azblob://`, etc.).
2. **Gate:** `IngestionGuardrails.check_size_bytes()` checks pre-read size → `reader()` fetches raw bytes → re-checks `len(data)` → computes `file_sha256`.
3. **Dedup:** `Catalog.find_by_hash(file_sha256)` → if found, records `document.duplicate` and exits early (`CACHE_DEDUP`).
4. **Integrity:** `IngestionGuardrails.check_magic_bytes()` validates binary header; invalid files exit via `_quarantine_early()`.
5. **Extract:** `MultiFormatLoader.load()` produces `LoadedDocument(markdown, route, pages, ocr_blocks, ocr_engine, ocr_mean_confidence, quality, assets, page_map, warnings)`:
   - *Digital PDF:* `pdfplumber` text → `stitch_cross_page_tables()`
   - *PDF chart/diagram:* 300-DPI capped crop → `output/visuals/*.png` → `annotation_provider` VLM (fallback: `ocr_provider`) → inline `VISUAL_ANNOTATION_START/END`
   - *Scanned PDF / image:* `ocr_provider` (Azure primary → VLM fallback on `OcrError`) → `OcrBlock(text, confidence, bbox, page)`
   - *DOCX / text:* stdlib XML / CSV / JSON / HTML → Markdown (+ `annotation_provider` for DOCX media)
6. **Sanitize & save Markdown:** `tag_uncertainty()` replaces OCR tokens `< 0.60` with `[UNCLEAR]` → writes `output/markdown/<doc_id>_<stem>.md` → `scan_indirect_injection()` flags adversarial text.
7. **Evidence & identity:** `match_field_evidence()` links extracted fields to OCR bboxes/confidences → `IdentityService.resolve_document()` runs deterministic extraction, format/OCR caps, `identity.db` strict-scope blocking, and Option C scoring → updates `master_identity` / `master_identifiers` / `identity_conflicts`.
8. **Optional enrichment & labels:** Conditional small BYOM LLM fallback (if enabled and gaps remain; disagreement forces `PENDING_HITL`) → `_build_access_labels()` stamps fail-closed `tenant_id`, `facility`, `department`, `sensitivity`, `care_team`.
9. **Persist & emit:** Writes `output/sidecars/<doc_id>.json` atomically (`run_id`, `rag_eligible`, `field_evidence`, `access_labels`) → if `PENDING_HITL`, dispatches via `emit_hitl_payload()` (`catalog_only` | `folder` | `webhook`) → inserts row into `catalog.db` + appends non-PHI `audit_events` row.
10. **Downstream handoff:**
    - `adaptive-hybrid-rag` reads `sidecars/*.json` + `markdown/*.md` where `schema_version` major is `1` and `rag_eligible == true`, copying `access_labels` onto chunks/vectors.
    - External HITL tools pull `GET /hitl/{doc_id}` (or consume `hitl_queue/*.json` / webhook) and post decisions to `POST /hitl/{doc_id}` using `HITL_API_KEY`.

### Multi-Repo Separation of Concerns

| Repo | Owns | Explicitly Does NOT Own |
|---|---|---|
| **`multimodal-doc-ingest` (this repo)** | Source connectors, multi-format parsing, OCR/visual extraction, deterministic identity resolution, `PENDING_HITL` quarantine, `access_labels` data emission, SHA-256 dedup, catalog/sidecars, null-rate drift, two-scope service auth (`INGEST_API_KEY` / `HITL_API_KEY`). | End-user RBAC/ABAC policy engine (doctor vs receptionist), break-the-glass emergency access, vector embeddings/chunking, agent memory, user-scoped caches. |
| **`adaptive-hybrid-rag`** | Consumes `sidecars/*.json` + Markdown (`schema_version` major `1` and `rag_eligible == true`), copies `access_labels` onto chunks/vectors, applies hard pre-retrieval metadata filters. | Parsing raw PDFs or resolving patient identity. |
| **`llm-guardrail-gateway`** | End-user auth/RBAC, break-the-glass override + audit, TLS termination, enterprise DLP (e.g., Presidio NER), XML untrusted-data sandboxing, role-scoped caching. | Document extraction or master entity crosswalk writes. |
| **`mcp-domain-agents`** | Tool-level permissions, user/role-scoped memory, Supervisor orchestration forwarding verified user context. | Bypassing RAG filters or touching raw catalog tables directly. |

---

## 2. Ingestion Approaches Considered & What We Adopted

| Approach | Strengths | Weaknesses | Verdict |
|---|---|---|---|
| **A. Naive digital text extraction only** (`pypdf` / `extract_text()`) | Fast, free, zero dependencies. | Silently returns empty/garbled text on scans, flattens tables, loses charts/trend images, breaks reading order on multi-column forms. | **Rejected** as sole strategy. |
| **B. OCR-everything** (render every PDF page and send to Azure/Textract/Google) | Uniform pipeline; handles scans and digital pages alike. | Expensive and slow on clean digital PDFs; introduces OCR digit typos (e.g., `0`/`O`, `8.3` vs `9.3`) into exact digital numbers. | **Rejected** as blanket default. |
| **C. VLM-everything** (send every page image to a Vision LLM) | Great semantic understanding of complex layouts and charts. | Highest cost/latency; non-deterministic; **no calibrated word-level confidence or bounding boxes**; risk of hallucinating digits in MRN/DOB/lab values. | **Rejected** as primary OCR; kept as fallback/chart transcription. |
| **D. Adaptive page-level triage + inline visual splicing + table stitching** | Clean digital pages stay exact/fast/free; only embedded visuals (`>= 100px`) and scanned/garbled pages go to OCR/VLM at capped 300 DPI; preserves reading order and multi-page tables. | Slightly more orchestration code (`MultiFormatLoader`). | **Adopted.** |

---

## 3. Detailed Design Decisions & Alternatives

### Decision 1: Pluggable `SourceConnector` Registry (vs. Hardcoded Local Paths / Cloud SDKs)
- **Adopted:** Minimal `SourceConnector` protocol + `SourceDocument` lazy byte reader + `register_connector(scheme, factory)` registry (`src/connectors.py`). Built-in `LocalPathConnector` handles files, recursive folders, and `file://` URIs.
- **Why:** Users can integrate S3, Azure Blob, GCS, SharePoint, SFTP, or EHR APIs by implementing one tiny adapter—with zero core pipeline changes and zero bloated vendor SDKs forced on offline users. Lazy `reader()` ensures oversized files are rejected *before* downloading bytes into memory.
- **Alternatives rejected:**
  - *Hardcoded `Path` everywhere:* Cannot integrate remote/enterprise repositories cleanly.
  - *Bundling boto3/azure-storage/google-cloud-storage:* Heavy dependencies, version conflicts, and unnecessary attack surface for users who don't use those clouds.

### Decision 2: Zero-Extra-Dependency Multi-Format Loading (`src/document_loaders.py`)
- **Adopted:** `pdfplumber` for PDFs (with pixel-cap `_safe_dpi()` and `page.flush_cache()`), stdlib `zipfile` + `xml.etree.ElementTree` for DOCX (headings, paragraphs, tables, and embedded images sent to OCR), direct OCR routing for images (`.png`, `.jpg`, `.jpeg`, `.tif`, `.tiff`, `.bmp`, `.webp`), and stdlib loaders for TXT/MD/CSV/TSV/JSON/HTML.
- **Why:** Covers real enterprise document mixes with only 3 pip packages (`pdfplumber`, `requests`, `python-dotenv`). Pixel-capping prevents OOM crashes on huge poster/blueprint pages. Table stitching checks table kind (`|` pipe vs whitespace-aligned layout) so unrelated blocks never fuse.
- **Alternatives rejected:**
  - *Heavy C++/binary stacks (Unstructured, LibreOffice, Poppler, Detectron2):* Fragile Docker builds and painful Windows setup.
  - *Splitting multi-page tables with `---` dividers:* Breaks row/header association for downstream RAG chunkers.

### Decision 3: OCR Provider Abstraction (REST, No Vendor SDKs)
- **Adopted:** Unified `OcrProvider.extract(data, content_type) -> OcrResult` contract (`src/ocr_providers.py`) with:
  1. `AzureReadProvider` (default primary) over plain REST — supports sync HTTP `200` and async `202`, exact span-based word confidence, bounding boxes, and strict `operation-location` host/scheme validation (prevents leaking the API key or HTTP downgrade).
  2. `ByomVlmProvider` (fallback / chart transcription) — OpenAI-compatible Vision LLM with thread-local `requests.Session`, MIME auto-detection, and jittered exponential backoff.
  3. `FallbackOcrProvider` — automatic fallback on `OcrError`, driven by `configs/ocr.json`.
- **Why:** Swapping OCR vendors or pointing to on-prem vLLM/Ollama is a config change, not a rewrite. Primary Azure OCR provides calibrated per-word confidence needed for identity safety capping.
- **Alternatives rejected:**
  - *Azure/AWS vendor SDKs:* Coupling and upgrade churn.
  - *VLM-only OCR:* Lacks calibrated confidence scores needed for automated vs. review gating.
  - *Tesseract-only:* Struggles with messy fax scans, rotated tables, and handwritten/chart annotations without significant tuning.

### Decision 4: Deterministic-First Metadata + Conditional Small BYOM LLM Fallback
- **Adopted:** Extract `doc_type`, `patient_name`, `dob`, `mrn`/`lab_patient_id`/`account_number`/`member_id`, `facility`, `department`, and `care_team` **deterministically first**. Call the optional small BYOM LLM (`src/llm_client.py`, `temperature=0`, JSON mode, PII-masked head+tail excerpt) **only** when `enable_llm_metadata_fallback: true` AND (`doc_type == "general_document"`, deterministic identity is missing, or `facility`/`patient_name` is blank).
- **Safety rules:**
  - The LLM **never overwrites** a deterministically extracted MRN or DOB.
  - If the LLM disagrees with deterministic `mrn` or `dob`, the document is flagged `LLM_IDENTITY_DISAGREEMENT:*` and quarantined as `PENDING_HITL` (`rag_eligible=false`).
  - The LLM **never downgrades** `access_labels.sensitivity` away from the fail-closed default `"restricted"`.
  - Records `metadata_source: "deterministic" | "llm_fallback"` in the sidecar for auditability.
- **Why:** Zero cost, zero latency, zero hallucination, and zero outbound PHI on known structured templates; still handles messy/unknown vendor forms using a small fast model (e.g., Groq or on-prem Ollama/vLLM).
- **Alternatives rejected:**
  - *LLM on every document:* Expensive, slower, sends unnecessary PHI externally, risks digit transposition in identifiers.
  - *Regex-only forever:* Unrecognized clinic/vendor layouts leave gaps with no recovery path.
  - *Head-truncation (`text[:2500]`) only:* Misses footer identity blocks on multi-section documents.

### Decision 5: Healthcare Multi-Field Identity Resolution (ADR-002 Option C)
Because false merges (wrong patient) are far more dangerous than delayed merges (human review), we evaluated 5 strategies:

| Strategy | Why adopted / rejected |
|---|---|
| Exact-key required only | **Rejected** — queues every itemized bill (no DOB/MRN) and format variant forever, causing rubber-stamping fatigue. |
| Name-only fuzzy threshold (`>= 85%`) | **Rejected** — silently merges twins, Jr/Sr family members, and guarantors/insured parties. |
| Deterministic rules cascade (`if/elif`) | **Rejected** — rule order hides policy; partial evidence cannot combine; brittle as doc types grow. |
| Probabilistic / ML / embedding matching | **Deferred** — lacks labeled match/non-match training pairs today and is harder to audit per decision. (HITL decisions from our engine generate the labeled data needed later.) |
| **Multi-field scoring + fixed safety floors (Option C)** | **Adopted** — weighted scoring (`name`, `dob`, `facility`, `postal_code`) plus strict namespace+scope strong IDs (`provider.mrn`, `lab.patient`, `provider.billing_account`, `payer.member`), role-labelled parties (`patient` vs `guarantor` vs `insured`), explicit `ValueError` safety floors (no `assert`), conflict blocking (`dob`, same-scope strong IDs), identifier format validation, and per-field OCR confidence caps. |

Every decision records profile name, version, SHA-256 hash, field scores, conflicts, agreeing fields, evidence coverage, and runner-up margin.

### Decision 6: Headless HITL, Quarantine & Versioned Sidecar Contract (`PENDING_HITL` + `rag_eligible`)
- **Adopted:** This repository provides a **headless, configuration-driven extraction engine** (no built-in GUI). Uncertain, conflicting, low-OCR-confidence, corrupt, or injection-flagged documents are stored with `status="PENDING_HITL"`, `master_id=None`, and `rag_eligible=false`. Sidecars (`schema_version: "1.0"`, atomic temp-file + `os.replace()`) preserve `run_id`, `doc_id`, `source_hash`, `source_uri`, `assets`, `master_id`, `candidate_master_id`, and **`field_evidence`** (`value`, `confidence`, `bbox`, `page`). Pending review payloads are exposed via `GET /hitl/{doc_id}` and optional config-driven sinks (`hitl_output.mode`: `catalog_only`, `folder`, or `webhook`).
- **Why:** Zero UI lock-in (organizations plug payloads straight into Label Studio, Retool, or internal EHR portals), smaller security surface area (no browser sessions, cookies, or frontend RBAC in this container), fail-safe RAG gating, and exact bounding-box coordinates for reviewer highlighting.
- **Alternatives rejected:**
  - *Built-in HITL GUI inside this repo:* Deployment friction, duplicate auth/session code, and tight coupling to one org's workflow.
  - *Single-field MRN fallback (`"ME-" + mrn`):* Unsafe across facilities and fails open if `identity_fn` is misconfigured.
  - *Returning `candidate_master_id` inside `master_id` on review:* Downstream consumers accidentally treat unverified guesses as confirmed joins.
  - *Passing raw Markdown without a sidecar or OCR coordinates:* Loses provenance, identity evidence, bounding boxes, and eligibility status.

### Decision 7: Fail-Closed `access_labels` + Two-Scope Service Auth (Not End-User RBAC)
- **Adopted:** Emit `access_labels` (`tenant_id`, `facility`, `department`, `sensitivity`, `care_team`) as **data** in sidecars and mirror `tenant_id`/`facility`/`sensitivity` in `catalog.db`. Unknown doc types default to `"restricted"`. Split HTTP API auth into two service keys:
  - `INGEST_API_KEY` → ingestion, metrics, drift, catalog, platform
  - `HITL_API_KEY` → `/hitl`, `POST /hitl/{doc_id}`, `/audit`
- **Why:** Keeps doctor/receptionist/break-the-glass RBAC out of ingestion (it belongs in Gateway/RAG/Agents), while still giving downstream layers every label they need on day one and enforcing separation of duties (an ingest caller cannot self-approve its own patient merges).
- **Alternatives rejected:**
  - *Full end-user RBAC inside ingest:* Duplicates policy across repos and violates clean service boundaries.
  - *No access labels at all:* Forces re-parsing every PDF when adding ABAC to RAG later.
  - *Single shared API key:* Lets automated ingestion jobs approve HITL merges.

### Decision 8: Idempotency, Concurrency & Fault Isolation
- **Adopted:** SHA-256 content-hash deduplication backed by a SQLite `UNIQUE` index (with orphan cleanup on race), WAL mode + `RLock` on both `catalog.db` and `identity.db`, bounded `ThreadPoolExecutor` micro-batches, thread-local `requests.Session`, jittered exponential backoff on HTTP `429`/`5xx`, and per-document JSONL Dead-Letter Queue (`dlq_errors.jsonl`).
- **Why:** Zero-dependency local/single-node durability and safe concurrent batching right out of the box; one bad file never kills a 500-file batch.
- **Alternatives rejected:**
  - *Requiring PostgreSQL + Kafka just to run locally:* Slows onboarding and testing.
  - *In-memory `events` list for metrics/audit:* Lost on restart and diverges from SQLite state.
  - *Shared `requests.Session` across threads:* Not thread-safe.

### Decision 9: Strict Schema Validation Without External Dependencies
- **Adopted:** Custom JSON Schema subset validator (`src/config_schema.py`) rejecting duplicate JSON keys, `NaN`/`Inf`, type mismatches (`bool` as `int`, `[1, "1"]` false dupes), UTF-8 BOM issues (`utf-8-sig`), and cross-field safety violations (`review_threshold > auto_link_threshold`, `active_profile` missing, `disabled_auto` without `allow_unsafe_auto_link: true`).
- **Why:** Fails fast at startup on dangerous config edits and lets Studio UIs render forms directly from `configs/schemas/*.schema.json`.
- **Alternatives rejected:**
  - *`assert` statements for safety floors:* Silently stripped under `python -O`.
  - *Silently falling back to defaults on invalid config:* Masks misconfigurations in production.

### Decision 10: Lightweight Ingestion-Boundary Guardrails
- **Adopted:** File-size caps (checked before and after reading bytes), magic-byte validation, page-count caps, zero-width-character-safe heuristic indirect prompt-injection scanning (quarantines doc before LLM/identity/RAG), and basic regex PII masking (SSN/phone/email) before outbound LLM calls.
- **Why:** Cheap defense-in-depth at ingestion stops DoS payloads and poisoned PDFs *before* they enter storage or vector indices, while leaving enterprise DLP/Presidio NER and edge RBAC to `llm-guardrail-gateway`.
- **Alternatives rejected:**
  - *Ignoring prompt injection until query time:* Allows poisoned instructions to persist inside the vector database and affect every future retrieval.

### Decision 11: Endpoints & Secrets in `.env`; Policy & Models in JSON (`base_url_env` / `api_key_env`)
- **Adopted:** All secrets and environment-specific URLs live in `.env` (`AZURE_DOC_INTEL_ENDPOINT`, `AZURE_DOC_INTEL_KEY`, `OPENAI_COMPAT_BASE_URL`, `GROQ_API_KEY`, `HITL_WEBHOOK_URL`, `HITL_WEBHOOK_TOKEN`, plus optional per-service overrides). Tracked `configs/*.json` files hold only policy, models, prompts, retries, and env var **names** (`endpoint_env`, `base_url_env`, `api_key_env`).
- **Why:** Eliminates duplicating the same URL across `llm.json` and `ocr.json`, prevents committing private VPC endpoints to git, and lets adopters switch Groq → Azure OpenAI → local Ollama/vLLM in one `.env` line without dirtying tracked config files.
- **Alternatives rejected:**
  - *Hardcoding URLs in each JSON file:* Duplicate edits and risk of leaking internal endpoints.
  - *Putting all policy/thresholds/prompts in `.env`:* Loses JSON Schema validation, nesting, and PR review clarity.

---

## 4. Known Limitations & Production Upgrade Path

| Area | Current Implementation | Upgrade for Large-Scale / Live PHI Production |
|---|---|---|
| Storage | Single-node SQLite (WAL mode) | PostgreSQL (`documents`, `master_identity`, `master_identifiers`, `audit_events`) with migrations. |
| Scaling & Batching | Local `ThreadPoolExecutor` micro-batches | Durable queue + stateless workers (SQS / Kafka / Celery) with idempotency keys. |
| Auth & Transport | Two-scope Bearer/`X-API-Key` over HTTP | TLS + mTLS / OIDC behind `llm-guardrail-gateway`. |
| Outbound PHI Redaction | Regex masking (SSN, phone, email) | BAA-covered / on-prem OCR & LLM endpoints, plus NER DLP (e.g., Microsoft Presidio). |
| HITL & Lifecycle | REST `/hitl` + CLI `resolve-hitl` + `possible_duplicates()` | Reviewer UI with side-by-side field evidence, merge/unmerge/split workflow with downstream RAG citation invalidation. |
| Threshold Calibration | Static profile defaults + `src/eval_harness.py` | Periodic calibration from HITL approve/reject labels; change thresholds via ADR. |
| Ordering on Sparse Bills | Concurrent batches can let an orphan bill (no DOB/MRN) seed a separate `NEW_ENTITY` if processed before a clinical/claim doc | Enable `quarantine_new_entity_without_strong_evidence: true` in `configs/ingest.json` (or process clinical/claim docs before bills) so orphan bills wait in HITL until a strong ID/DOB seeds the crosswalk. |
