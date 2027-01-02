"""Concurrent bounded micro-batch ingestion runner with DLQ fault isolation."""
from __future__ import annotations

import json
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from src.connectors import SourceConnector, SourceDocument, resolve_connector
from src.pipeline import MultimodalIngestPipeline
from src.sidecar import update_sidecar_versioning


class BatchIngestRunner:
    """Runs any SourceConnector, path, or URI through parallel micro-batches with JSONL DLQ."""

    def __init__(
        self,
        pipeline: MultimodalIngestPipeline,
        max_workers: int | None = None,
        micro_batch_size: int | None = None,
    ):
        self.pipeline = pipeline
        b_cfg = pipeline.cfg.get("batch_processing", {})
        self.max_workers = int(max_workers if max_workers is not None else b_cfg.get("max_workers", 4))
        self.micro_batch_size = int(
            micro_batch_size if micro_batch_size is not None else b_cfg.get("micro_batch_size", 50)
        )
        if self.max_workers < 1:
            raise ValueError("max_workers must be >= 1")
        if self.micro_batch_size < 1:
            raise ValueError("micro_batch_size must be >= 1")
        self.dlq_path = pipeline.out_dir / b_cfg.get("dlq_filename", "dlq_errors.jsonl")

    def resolve_default_connector(self) -> SourceConnector:
        in_cfg = self.pipeline.cfg.get("input_source", {})
        custom = (in_cfg.get("source_dir") or "").strip()
        if custom:
            return resolve_connector(custom, self.pipeline.cfg)
        return resolve_connector(in_cfg.get("fallback_samples_dir", "samples"), self.pipeline.cfg)

    def run_path(self, path_or_uri: str | Path) -> list[dict]:
        return self.run_connector(resolve_connector(path_or_uri, self.pipeline.cfg))

    def run_from_config(self) -> list[dict]:
        return self.run_connector(self.resolve_default_connector())

    def run_connector(self, connector: SourceConnector) -> list[dict]:
        in_cfg = self.pipeline.cfg.get("input_source", {})
        exts = in_cfg.get("supported_extensions")
        recursive = bool(in_cfg.get("recursive_scan", True))
        docs = connector.list_documents(extensions=exts, recursive=recursive)
        results = self.run_documents(docs)

        v_cfg = self.pipeline.cfg.get("versioning", {})
        root_dir = getattr(connector, "root", None)
        if (
            v_cfg.get("enabled", True)
            and v_cfg.get("archive_missing_on_batch", True)
            and root_dir is not None
            and Path(root_dir).is_dir()
        ):
            archived = self.pipeline.catalog.archive_missing_sources(
                {d.uri for d in docs},
                root_prefix=str(Path(root_dir).resolve()),
            )
            for item in archived:
                if item.get("sidecar_path"):
                    update_sidecar_versioning(
                        item["sidecar_path"],
                        lifecycle_status="ARCHIVED",
                        is_latest=False,
                        rag_eligible=False,
                    )
        return results

    def run_documents(self, docs: list[SourceDocument], run_id: str | None = None) -> list[dict]:
        batch_run_id = run_id or f"run_{uuid.uuid4().hex[:12]}"
        results: list[dict] = []
        for i in range(0, len(docs), self.micro_batch_size):
            batch = docs[i : i + self.micro_batch_size]
            with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                future_map = {
                    pool.submit(self.pipeline.ingest_source, doc, None, batch_run_id): doc
                    for doc in batch
                }
                for fut in as_completed(future_map):
                    doc = future_map[fut]
                    try:
                        results.append(fut.result())
                    except Exception as exc:
                        self._write_dlq(doc, exc, run_id=batch_run_id)
        return results

    def _write_dlq(self, doc: SourceDocument, exc: Exception, run_id: str | None = None) -> None:
        self.dlq_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "run_id": run_id,
            "uri": doc.uri,
            "file": doc.filename,
            "error": str(exc),
            "trace": traceback.format_exc(),
        }
        with open(self.dlq_path, "a", encoding="utf-8") as dlq:
            dlq.write(json.dumps(entry) + "\n")
