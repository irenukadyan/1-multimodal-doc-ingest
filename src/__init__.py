"""Public package exports for multimodal-doc-ingest."""

from src.batch_runner import BatchIngestRunner
from src.catalog import Catalog
from src.connectors import LocalPathConnector, SourceConnector, SourceDocument, register_connector, resolve_connector
from src.identity_service import IdentityService
from src.identity_store import IdentityStore
from src.pipeline import MultimodalIngestPipeline

__all__ = [
    "BatchIngestRunner",
    "Catalog",
    "IdentityService",
    "IdentityStore",
    "LocalPathConnector",
    "MultimodalIngestPipeline",
    "SourceConnector",
    "SourceDocument",
    "register_connector",
    "resolve_connector",
]
