"""Pluggable source connector interface for integrating any document repository.

Users can pass a local file/directory path out of the box (`LocalPathConnector`),
or register custom connectors (S3, Azure Blob, GCS, SharePoint, SFTP, EHR API, etc.)
via `register_connector(scheme, factory)` without modifying the ingestion pipeline.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Protocol

DEFAULT_EXTENSIONS = (
    ".pdf",
    ".docx",
    ".png",
    ".jpg",
    ".jpeg",
    ".tif",
    ".tiff",
    ".bmp",
    ".webp",
    ".txt",
    ".md",
    ".csv",
    ".tsv",
    ".json",
    ".html",
    ".htm",
)


@dataclass
class SourceDocument:
    """System-agnostic handle for an incoming document."""

    uri: str
    filename: str
    extension: str
    size_bytes: int
    reader: Callable[[], bytes]
    metadata: dict = field(default_factory=dict)

    def read_bytes(self) -> bytes:
        return self.reader()


class SourceConnector(Protocol):
    """Contract every external storage / system connector must implement."""

    name: str

    def list_documents(
        self,
        extensions: Iterable[str] | None = None,
        recursive: bool = True,
    ) -> list[SourceDocument]:
        ...


class LocalPathConnector:
    """Reads a single file or scans a local/network directory recursively."""

    name = "local"

    def __init__(self, path: str | Path):
        self.root = Path(path)

    def list_documents(
        self,
        extensions: Iterable[str] | None = None,
        recursive: bool = True,
    ) -> list[SourceDocument]:
        if not self.root.exists():
            raise FileNotFoundError(f"Input path does not exist: {self.root}")

        allowed = {
            e.lower() if e.startswith(".") else f".{e.lower()}"
            for e in (extensions or DEFAULT_EXTENSIONS)
        }

        if self.root.is_file():
            files = [self.root]
        else:
            iterator = self.root.rglob("*") if recursive else self.root.glob("*")
            files = sorted(
                p for p in iterator if p.is_file() and p.suffix.lower() in allowed
            )

        docs: list[SourceDocument] = []
        root_resolved = self.root.resolve()
        for f in files:
            stat = f.stat()
            f_resolved = f.resolve()
            rel_path = f.name if self.root.is_file() else f_resolved.relative_to(root_resolved).as_posix()
            docs.append(
                SourceDocument(
                    uri=str(f_resolved),
                    filename=f.name,
                    extension=f.suffix.lower(),
                    size_bytes=stat.st_size,
                    reader=f.read_bytes,
                    metadata={
                        "connector": self.name,
                        "parent": str(f.parent),
                        "root_dir": str(root_resolved if self.root.is_dir() else self.root.parent.resolve()),
                        "relative_path": rel_path,
                        "source_mtime": stat.st_mtime,
                    },
                )
            )
        return docs


ConnectorFactory = Callable[[str, dict], SourceConnector]
_REGISTRY: dict[str, ConnectorFactory] = {}


def register_connector(scheme: str, factory: ConnectorFactory) -> None:
    """Register a custom URI scheme connector (e.g., 's3', 'azblob', 'gs', 'sftp')."""
    clean = scheme.lower().rstrip(":/")
    if not clean:
        raise ValueError("connector scheme must be non-empty")
    _REGISTRY[clean] = factory


def list_registered_connectors() -> list[str]:
    return sorted(["local", *_REGISTRY.keys()])


def resolve_connector(path_or_uri: str | Path, config: dict | None = None) -> SourceConnector:
    """Resolve a path or URI into a SourceConnector instance."""
    raw = str(path_or_uri).strip()
    if "://" in raw:
        scheme = raw.split("://", 1)[0].lower()
        if scheme == "file":
            from urllib.parse import unquote, urlparse

            parsed = urlparse(raw)
            local_path = unquote(parsed.path)
            # Handle Windows file:///C:/path URIs
            if len(local_path) >= 3 and local_path[0] == "/" and local_path[2] == ":":
                local_path = local_path[1:]
            return LocalPathConnector(local_path)
        factory = _REGISTRY.get(scheme)
        if factory is None:
            raise NotImplementedError(
                f"No connector registered for URI scheme {scheme!r}. "
                f"Registered: {list_registered_connectors()}. "
                f"Call register_connector({scheme!r}, factory) to integrate this system."
            )
        return factory(raw, config or {})
    return LocalPathConnector(raw)
