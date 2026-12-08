"""PERF (Performance Guide s5): small thumbnails of uploaded images, so lists
(avatars, asset galleries, logos) never download a full-resolution upload.

A thumbnail is a WebP of at most THUMB_MAX_SIDE px on its longest side, EXIF
orientation applied, alpha kept (transparent PNG logos stay transparent). It
is cached on disk in a mirror tree:

    uploads/<entity_type>/<id>/<file>.png      original (storage.save_uploaded_file)
    uploads/_thumbs/<entity_type>/<id>/<file>.png.webp   its thumbnail

The mirror lives under "_thumbs", which media_access.authorize does not
recognise, so a thumbnail can never be fetched directly by its own path --
only as `/media/<original path>?size=thumb` (main.serve_uploaded_file), after
exactly the same authentication, signed-token and access checks as the
original. Thumbnails are written at upload time for image entity types
(EAGER_ENTITY_TYPES) and generated lazily (then cached) on the first thumb
request for anything else, including images uploaded before this existed.
Any failure -> None, and the caller serves the original instead.
"""

from __future__ import annotations

import logging
import os
import uuid
from pathlib import Path

from .storage import uploads_root, winlong_path

logger = logging.getLogger(__name__)

THUMB_MAX_SIDE = 256
THUMB_DIR = "_thumbs"
THUMB_SUFFIX = ".webp"
THUMB_MEDIA_TYPE = "image/webp"
IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png"})
# Uploads shown in lists: thumbnail written right after the upload is saved.
EAGER_ENTITY_TYPES = frozenset({"employee_photo", "asset_image", "company_logo"})
# Refuse to decode anything larger (decompression bombs); the original is
# served instead. Uploads are capped at 25MB anyway.
_MAX_PIXELS = 50_000_000


def thumb_path_for(rel_path: str, root: Path | None = None) -> Path:
    """Where the thumbnail of uploads/<rel_path> is cached."""
    root = root if root is not None else uploads_root()
    return root / THUMB_DIR / (rel_path + THUMB_SUFFIX)


def is_image_path(rel_path: str) -> bool:
    return Path(rel_path).suffix.lower() in IMAGE_EXTENSIONS


def _generate(original: Path, dest: Path) -> None:
    from PIL import Image, ImageOps

    with Image.open(winlong_path(original)) as img:
        if img.width * img.height > _MAX_PIXELS:
            raise ValueError(f"image too large to thumbnail ({img.width}x{img.height})")
        # JPEG: let the decoder downscale by a power of two while decoding.
        img.draft("RGB", (THUMB_MAX_SIDE * 2, THUMB_MAX_SIDE * 2))
        img = ImageOps.exif_transpose(img)
        has_alpha = img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info)
        img = img.convert("RGBA" if has_alpha else "RGB")
        img.thumbnail((THUMB_MAX_SIDE, THUMB_MAX_SIDE), Image.Resampling.LANCZOS)
        long_dest = winlong_path(dest)
        long_dest.parent.mkdir(parents=True, exist_ok=True)
        # Write to a temp file then rename: a concurrent request never sees
        # a half-written thumbnail.
        tmp = long_dest.with_name(f"{long_dest.name}.{uuid.uuid4().hex}.tmp")
        try:
            img.save(tmp, "WEBP", quality=80, method=4)
            os.replace(tmp, long_dest)
        finally:
            tmp.unlink(missing_ok=True)


def ensure_thumbnail(rel_path: str, root: Path | None = None) -> Path | None:
    """The cached thumbnail of uploads/<rel_path>, generating it if missing
    or older than the original. None when the file isn't an image (by
    extension or content) or generation fails -- serve the original then."""
    if not is_image_path(rel_path):
        return None
    root = root if root is not None else uploads_root()
    original = winlong_path(root / rel_path)
    dest = thumb_path_for(rel_path, root)
    long_dest = winlong_path(dest)
    try:
        src_mtime = original.stat().st_mtime
        if long_dest.is_file() and long_dest.stat().st_mtime >= src_mtime:
            return long_dest
        _generate(root / rel_path, dest)
        return long_dest
    except Exception as exc:  # noqa: BLE001 -- not an image / corrupt / IO: fall back to the original
        logger.warning("thumbnail generation failed for %s: %r", rel_path, exc)
        return None


def create_for_upload(file_url: str, entity_type: str) -> None:
    """Called after an upload is saved: eagerly thumbnails list images."""
    if entity_type in EAGER_ENTITY_TYPES and file_url.startswith("/media/"):
        ensure_thumbnail(file_url.removeprefix("/media/"))


def delete_thumbnail(rel_path: str) -> None:
    """Best-effort removal of a cached thumbnail (original deleted)."""
    try:
        winlong_path(thumb_path_for(rel_path)).unlink(missing_ok=True)
    except OSError:
        pass
