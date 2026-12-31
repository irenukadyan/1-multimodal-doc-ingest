"""CLI entrypoint for ingesting files/folders/URIs and inspecting catalog state."""
from __future__ import annotations

import argparse
import json
import logging

from src.batch_runner import BatchIngestRunner
from src.config_schema import validate_all
from src.env_config import load_dotenv_file
from src.pipeline import MultimodalIngestPipeline


def main() -> None:
    parser = argparse.ArgumentParser(description="multimodal-doc-ingest CLI")
    parser.add_argument("--config-dir", default="configs", help="Directory containing JSON configs and schemas/")
    parser.add_argument("--output-dir", default=None, help="Override output directory")
    parser.add_argument("--no-ocr", action="store_true", help="Disable live OCR providers even if env keys exist")
    parser.add_argument("--verbose", action="store_true", help="Enable INFO logging")

    sub = parser.add_subparsers(dest="command", required=True)

    p_ing = sub.add_parser("ingest", help="Ingest a file, directory, or registered connector URI")
    p_ing.add_argument("path", help="Path or URI (e.g., ./samples, C:\\docs, file:///..., or custom scheme)")
    p_ing.add_argument("--workers", type=int, default=None, help="Override batch worker count")

    sub.add_parser("validate-config", help="Validate all configs against JSON schemas")
    sub.add_parser("metrics", help="Print catalog metrics and drift summary")
    sub.add_parser("drift", help="Print null-rate drift report")
    sub.add_parser("hitl", help="List pending HITL documents")

    p_res = sub.add_parser("resolve-hitl", help="Approve or reject a PENDING_HITL document")
    p_res.add_argument("doc_id", help="Document ID")
    p_res.add_argument("--master-id", default=None, help="Confirmed master_id (required for approve)")
    p_res.add_argument("--reject", action="store_true", help="Reject document instead of approving")
    p_res.add_argument("--reviewer", default="cli", help="Reviewer identifier for audit trail")

    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    load_dotenv_file()

    if args.command == "validate-config":
        checked = validate_all(args.config_dir)
        print(json.dumps({"validated": checked}, indent=2))
        return

    pipe = MultimodalIngestPipeline(
        config_dir=args.config_dir,
        output_dir=args.output_dir,
        validate_configs=True,
        auto_ocr_from_env=not args.no_ocr,
    )

    if args.command == "ingest":
        runner = BatchIngestRunner(pipe, max_workers=args.workers)
        results = runner.run_path(args.path)
        print(json.dumps({"count": len(results), "results": results}, indent=2))
    elif args.command == "metrics":
        print(json.dumps(pipe.metrics(), indent=2))
    elif args.command == "drift":
        print(json.dumps(pipe.drift(), indent=2))
    elif args.command == "hitl":
        print(json.dumps({"pending": pipe.catalog.hitl_queue()}, indent=2))
    elif args.command == "resolve-hitl":
        res = pipe.catalog.resolve_hitl(
            args.doc_id,
            args.master_id,
            approve=not args.reject,
            reviewer=args.reviewer,
        )
        print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
