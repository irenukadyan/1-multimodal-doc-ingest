"""Safe demo script: ingests bundled sample PDFs without deleting previous output."""
from __future__ import annotations

import logging
from pathlib import Path

from src.batch_runner import BatchIngestRunner
from src.pipeline import MultimodalIngestPipeline

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def main() -> None:
    pipe = MultimodalIngestPipeline(
        config_dir="configs",
        output_dir="output/demo",
        validate_configs=True,
        auto_ocr_from_env=False,
    )
    runner = BatchIngestRunner(pipe)
    target = Path("samples")
    if not target.exists():
        raise SystemExit("samples/ folder not found. Pass a path via: python ingest_cli.py ingest <path>")

    results = runner.run_path(target)
    print("\n=== INGESTION RESULTS ===")
    for r in results:
        print(
            f"  {r['file']}: status={r['status']} route={r['route']} "
            f"master_id={r['master_id']} rag_eligible={r['rag_eligible']} dup={r['duplicate']}"
        )

    print("\n=== METRICS ===")
    print(pipe.metrics())


if __name__ == "__main__":
    main()
