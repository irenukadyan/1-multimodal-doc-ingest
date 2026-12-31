# Event & Route Schema

## Audit Events (`audit_events` SQLite table & `GET /audit`)
Fields: `event_type`, `doc_id`, `doc_type`, `route`, `master_id`, `status`, `rag_eligible`, `detail`, `created_at`.

Event types:
- `document.confirmed`: Document confirmed with a non-empty `master_id` and `rag_eligible=true`.
- `document.quarantined`: Document held as `PENDING_HITL` (`rag_eligible=false`).
- `document.duplicate`: Matching SHA-256 content hash already processed (skipped).
- `document.hitl_resolved`: Reviewer approved a pending document (`rag_eligible=true`).
- `document.rejected`: Reviewer rejected a pending document (`rag_eligible=false`).
- `drift.alert`: Field null-rate exceeded threshold after `min_samples`.

No raw PHI (patient names, DOBs, MRNs, document text) is written to audit events.

## Ingestion Routes
- `TEXT`, `TEXT_TABLE`, `TEXT_JSON`, `TEXT_HTML`
- `DOCX_XML`, `DOCX_XML+VLM_ANNOTATED_IMAGE`, `DOCX_XML+OCR_EMBEDDED_IMAGE`
- `DIGITAL_LAYOUT`, `DIGITAL_LAYOUT+VLM_ANNOTATED_VISUAL`, `DIGITAL_LAYOUT+OCR_CROPPED_VISUAL`, `OCR_SCANNED_PAGE`, `OCR_IMAGE`
- `CACHE_DEDUP`
- `OCR_UNAVAILABLE`, `OCR_ERROR`, `GUARDRAIL_REJECTED`, `CORRUPT_HEADER`, `CORRUPT_PDF_ERROR`, `CORRUPT_DOCX`, `CORRUPT_JSON`, `EMPTY_PDF`, `EXCEEDED_MAX_PAGES`, `UNSUPPORTED_FORMAT`, `DEPENDENCY_MISSING`
