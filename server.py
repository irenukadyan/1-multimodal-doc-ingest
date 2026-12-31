"""Run the HTTP ingestion API server with startup config validation."""
from __future__ import annotations

import logging
import os

from src.api_server import serve
from src.config_schema import validate_all
from src.env_config import load_dotenv_file
from src.pipeline import MultimodalIngestPipeline

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def main() -> None:
    load_dotenv_file()
    checked = validate_all("configs")
    logging.info("Validated configs: %s", checked)

    pipeline = MultimodalIngestPipeline(
        config_dir="configs",
        validate_configs=False,  # already validated above
        auto_ocr_from_env=True,
    )
    host = os.getenv("INGEST_HOST") or None
    port_env = os.getenv("INGEST_PORT")
    port = int(port_env) if port_env else None
    serve(pipeline, host=host, port=port)


if __name__ == "__main__":
    main()
