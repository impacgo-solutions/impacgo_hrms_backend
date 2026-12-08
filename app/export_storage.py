"""Where finished background report exports live (app/report_export_jobs.py).

Two backends, picked by EXPORT_STORAGE_BACKEND (app/config.py):

* "local" (default) -- <UPLOADS_DIR>/_report_exports/<tenant>/<job>.<ext>,
  exactly as before this module existed: written to a .part file next to
  the final name and renamed, served with FileResponse. Never reachable
  through /media (media_access 404s the _report_exports folder).
* "s3" -- any S3-compatible object store (AWS S3, MinIO, Cloudflare R2...):
  the worker writes the file to a local temp file, uploads it to
  s3://EXPORT_S3_BUCKET/EXPORT_S3_PREFIX/<key> and removes the temp file.
  Downloads are STREAMED through the owner-only API endpoint (no public or
  presigned link is handed out), so the auth rule is unchanged.

Only report export files go through here; every other upload still uses
app/storage.py.

A job's `file_path` column holds the storage key
("_report_exports/<tenant>/<job id>.csv"); each backend maps it to its own
location.
"""

from __future__ import annotations

import logging
import os
import tempfile
import threading
from pathlib import Path
from urllib.parse import quote

from fastapi.responses import FileResponse, StreamingResponse

from .config import settings
from .storage import uploads_root, winlong_path

logger = logging.getLogger(__name__)

_CHUNK = 1024 * 1024


def content_disposition(filename: str) -> str:
    """The attachment header FileResponse sends (RFC 6266 filename* for
    non-ASCII names), so both backends name the download the same way."""
    quoted = quote(filename)
    if quoted != filename:
        return f"attachment; filename*=utf-8''{quoted}"
    return f'attachment; filename="{filename}"'


class LocalExportStorage:
    """Files under UPLOADS_DIR -- the behaviour exports always had."""

    name = "local"

    def absolute_path(self, key: str) -> Path:
        root = uploads_root().resolve()
        path = (root / key).resolve()
        if root not in path.parents:
            raise ValueError("export path escapes the uploads directory")
        return path

    def staging_path(self, key: str) -> Path:
        """Where the worker writes the file before commit(): a .part file
        beside the final name (so a half-written file is never served)."""
        final = self.absolute_path(key)
        winlong_path(final.parent).mkdir(parents=True, exist_ok=True)
        return winlong_path(final.with_name(final.name + ".part"))

    def commit(self, key: str, staging: Path, content_type: str) -> None:
        os.replace(staging, winlong_path(self.absolute_path(key)))

    def discard(self, staging: Path) -> None:
        Path(staging).unlink(missing_ok=True)

    def delete(self, key: str) -> None:
        winlong_path(self.absolute_path(key)).unlink(missing_ok=True)

    def exists(self, key: str) -> bool:
        return winlong_path(self.absolute_path(key)).is_file()

    def download_response(self, key: str, filename: str, media_type: str, headers: dict):
        """The response serving [key], or None when the file is gone."""
        path = winlong_path(self.absolute_path(key))
        if not path.is_file():
            return None
        return FileResponse(path, media_type=media_type, filename=filename, headers=headers)


def _s3_missing(exc: Exception) -> bool:
    code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code")
    return code in ("NoSuchKey", "404", "NotFound")


class S3ExportStorage:
    """An S3-compatible bucket. [client] is a boto3 S3 client (tests pass a
    stub with the same methods: upload_file, get_object, head_object,
    delete_object)."""

    name = "s3"

    def __init__(self, client, bucket: str, prefix: str = ""):
        if not bucket:
            raise RuntimeError("EXPORT_STORAGE_BACKEND=s3 needs EXPORT_S3_BUCKET.")
        self.client = client
        self.bucket = bucket
        self.prefix = prefix.strip("/")

    def object_key(self, key: str) -> str:
        key = key.lstrip("/")
        if ".." in key.split("/"):
            raise ValueError("invalid export key")
        return f"{self.prefix}/{key}" if self.prefix else key

    def staging_path(self, key: str) -> Path:
        fd, name = tempfile.mkstemp(prefix="report-export-", suffix=Path(key).suffix)
        os.close(fd)
        return Path(name)

    def commit(self, key: str, staging: Path, content_type: str) -> None:
        try:
            self.client.upload_file(
                str(staging), self.bucket, self.object_key(key),
                ExtraArgs={"ContentType": content_type},
            )
        finally:
            Path(staging).unlink(missing_ok=True)

    def discard(self, staging: Path) -> None:
        Path(staging).unlink(missing_ok=True)

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=self.object_key(key))

    def exists(self, key: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=self.object_key(key))
            return True
        except Exception as exc:  # noqa: BLE001
            if _s3_missing(exc):
                return False
            raise

    def download_response(self, key: str, filename: str, media_type: str, headers: dict):
        try:
            obj = self.client.get_object(Bucket=self.bucket, Key=self.object_key(key))
        except Exception as exc:  # noqa: BLE001
            if _s3_missing(exc):
                return None
            raise
        body = obj["Body"]

        def chunks():
            try:
                yield from body.iter_chunks(_CHUNK)
            finally:
                body.close()

        out = {**headers, "Content-Disposition": content_disposition(filename)}
        if obj.get("ContentLength") is not None:
            out["Content-Length"] = str(obj["ContentLength"])
        return StreamingResponse(chunks(), media_type=media_type, headers=out)


def _make_s3() -> S3ExportStorage:
    import boto3  # only needed when the s3 backend is configured

    kwargs = {}
    if settings.export_s3_endpoint_url:
        kwargs["endpoint_url"] = settings.export_s3_endpoint_url
    if settings.export_s3_region:
        kwargs["region_name"] = settings.export_s3_region
    if settings.export_s3_access_key_id:
        kwargs["aws_access_key_id"] = settings.export_s3_access_key_id
        kwargs["aws_secret_access_key"] = settings.export_s3_secret_access_key
    client = boto3.client("s3", **kwargs)
    return S3ExportStorage(client, settings.export_s3_bucket, settings.export_s3_prefix)


_backend = None
_lock = threading.Lock()


def get_storage():
    """The configured backend (built once per process)."""
    global _backend
    if _backend is None:
        with _lock:
            if _backend is None:
                kind = (settings.export_storage_backend or "local").strip().lower()
                if kind == "s3":
                    _backend = _make_s3()
                elif kind == "local":
                    _backend = LocalExportStorage()
                else:
                    raise RuntimeError(f"Unknown EXPORT_STORAGE_BACKEND: {kind!r} (use local or s3).")
    return _backend


def set_storage(backend) -> None:
    """Overrides the backend (tests); None = rebuild from settings."""
    global _backend
    with _lock:
        _backend = backend
