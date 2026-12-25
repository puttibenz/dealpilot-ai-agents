"""
Artifact Store Abstraction — Local Atomic HTML Storage & Google Cloud Storage Backend.
Enforces strict path containment and `.html` suffix validation.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from config import PROJECT_ROOT, Settings, get_settings
from security.paths import safe_resolve_path


@runtime_checkable
class ArtifactStore(Protocol):
    """Storage abstraction for generated HTML Daily Briefing artifacts."""

    def save_html(self, artifact_name: str, html_content: str) -> str: ...

    def read_html(self, uri: str) -> str: ...

    def exists(self, uri: str) -> bool: ...


class LocalArtifactStore:
    """Local filesystem artifact store with strict directory containment and atomic writes."""

    def __init__(self, base_dir: Path | str) -> None:
        self.base_dir = Path(base_dir).resolve(strict=False)

    def _resolve_target(self, raw_path: str | Path) -> Path:
        candidate = str(raw_path)
        if candidate.startswith("file://"):
            candidate = candidate[len("file://") :]
        return safe_resolve_path(candidate, self.base_dir, allowed_suffixes=(".html",))

    def save_html(self, artifact_name: str, html_content: str) -> str:
        target = self._resolve_target(artifact_name)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(target.parent), prefix=f".{target.name}_", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(html_content)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return str(target)

    def read_html(self, uri: str) -> str:
        target = self._resolve_target(uri)
        if not target.is_file():
            raise FileNotFoundError(f"HTML artifact not found: '{target}'.")
        return target.read_text(encoding="utf-8")

    def exists(self, uri: str) -> bool:
        try:
            target = self._resolve_target(uri)
        except ValueError:
            return False
        return target.is_file()


class GCSArtifactStore:
    """Google Cloud Storage artifact store using lazy `google.cloud.storage` imports."""

    def __init__(
        self,
        bucket_name: str,
        *,
        prefix: str = "briefings",
        client: Any | None = None,
    ) -> None:
        cleaned_bucket = (bucket_name or "").strip()
        if not cleaned_bucket:
            raise ValueError("GCS bucket_name must not be empty.")
        self.bucket_name = cleaned_bucket
        self.prefix = prefix.strip("/")
        self._client = client

    def _get_client(self) -> Any:
        if self._client is None:
            from google.cloud import storage

            self._client = storage.Client()
        return self._client

    @staticmethod
    def _validate_blob_name(name: str) -> str:
        cleaned = str(name or "").strip().replace("\\", "/").lstrip("/")
        if not cleaned or "\x00" in cleaned:
            raise ValueError("Artifact name must not be empty or contain null bytes.")
        parts = [p for p in cleaned.split("/") if p]
        if any(p in {".", ".."} for p in parts):
            raise ValueError(f"Unsafe GCS artifact path: '{name}'.")
        if not cleaned.lower().endswith(".html"):
            raise ValueError(f"Disallowed artifact suffix for '{name}'; only '.html' is permitted.")
        return "/".join(parts)

    def _parse_gs_uri(self, uri: str) -> tuple[str, str]:
        raw = str(uri or "").strip()
        if not raw.startswith("gs://"):
            raise ValueError(f"Invalid GCS URI '{uri}'; expected 'gs://<bucket>/<blob>'.")
        remainder = raw[len("gs://") :]
        if "/" not in remainder:
            raise ValueError(f"Invalid GCS URI '{uri}'; missing object path.")
        bucket, blob_path = remainder.split("/", 1)
        if bucket != self.bucket_name:
            raise ValueError(
                f"GCS URI bucket '{bucket}' does not match configured bucket '{self.bucket_name}'."
            )
        return bucket, self._validate_blob_name(blob_path)

    def save_html(self, artifact_name: str, html_content: str) -> str:
        clean_name = self._validate_blob_name(artifact_name)
        blob_name = f"{self.prefix}/{clean_name}" if self.prefix else clean_name
        bucket = self._get_client().bucket(self.bucket_name)
        blob = bucket.blob(blob_name)
        blob.upload_from_string(
            html_content.encode("utf-8"),
            content_type="text/html; charset=utf-8",
        )
        return f"gs://{self.bucket_name}/{blob_name}"

    def read_html(self, uri: str) -> str:
        bucket_name, blob_name = self._parse_gs_uri(uri)
        bucket = self._get_client().bucket(bucket_name)
        blob = bucket.blob(blob_name)
        return str(blob.download_as_text(encoding="utf-8"))

    def exists(self, uri: str) -> bool:
        try:
            bucket_name, blob_name = self._parse_gs_uri(uri)
        except ValueError:
            return False
        bucket = self._get_client().bucket(bucket_name)
        blob = bucket.blob(blob_name)
        return bool(blob.exists())


def get_artifact_store(settings: Settings | None = None) -> ArtifactStore:
    """Return the configured ArtifactStore backend (local filesystem or GCS)."""
    resolved = settings or get_settings()
    if resolved.artifact_backend == "gcs":
        return GCSArtifactStore(resolved.gcs_bucket_name)
    return LocalArtifactStore(PROJECT_ROOT / "data")


__all__ = [
    "ArtifactStore",
    "GCSArtifactStore",
    "LocalArtifactStore",
    "get_artifact_store",
]
