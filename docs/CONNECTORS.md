# Pluggable Source Connectors

By default, any local file path, directory path, or `file://` URI uses `LocalPathConnector`.
To integrate an external system (S3, Azure Blob, GCS, SharePoint, SFTP, EHR API, etc.),
implement `SourceConnector` and register its URI scheme—no pipeline edits required.

```python
from src.connectors import SourceDocument, register_connector, resolve_connector
from src.batch_runner import BatchIngestRunner
from src.pipeline import MultimodalIngestPipeline


class S3Connector:
    name = "s3"

    def __init__(self, uri: str, config: dict):
        self.uri = uri
        self.config = config

    def list_documents(self, extensions=None, recursive=True) -> list[SourceDocument]:
        # List objects from your bucket and return lazy SourceDocument readers.
        return [
            SourceDocument(
                uri="s3://my-bucket/inbox/P001_LAB.pdf",
                filename="P001_LAB.pdf",
                extension=".pdf",
                size_bytes=38277,
                reader=lambda: fetch_bytes_from_s3(...),
                metadata={"connector": "s3"},
            )
        ]


register_connector("s3", S3Connector)

pipe = MultimodalIngestPipeline(config_dir="configs")
runner = BatchIngestRunner(pipe)
results = runner.run_path("s3://my-bucket/inbox/")
```

## Contract
- `reader` must be a zero-arg callable returning `bytes` (called only **after** `size_bytes` passes the guardrail limit).
- If the external system does not know `size_bytes` ahead of time, pass `0`; the pipeline re-checks `len(data)` right after reading.
- Any exception raised while reading or processing a single document is isolated to `output/dlq_errors.jsonl` so the rest of the batch completes.
