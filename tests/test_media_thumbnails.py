"""PERF s5: image thumbnails for lists (app/thumbnails.py, `?size=thumb` on
/media and /api/media).

- generation: <=256px longest side, WebP, EXIF orientation applied, alpha kept
- written at upload time for list images, deleted with the original
- lazily generated + cached for an image uploaded before thumbnails existed
- non-image / undecodable file -> the original is served instead
- auth parity: `?size=thumb` passes exactly the same checks as the original
  (no token, another path's token, a caller who may not see it, another
  tenant), and the cache tree itself is never directly servable

    cd backend && venv/Scripts/python -m unittest tests.test_media_thumbnails -v
"""

from __future__ import annotations

import io
import os
import shutil
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi import UploadFile  # noqa: E402
from PIL import Image  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app import security, storage, thumbnails  # noqa: E402
from app.config import settings  # noqa: E402
from tests.test_people_visibility import OTHER_TENANT, PeopleTestBase  # noqa: E402


def _image_bytes(fmt: str, size=(800, 400), mode="RGB", orientation: int | None = None) -> bytes:
    img = Image.new(mode, size, (200, 30, 30, 128) if mode == "RGBA" else (200, 30, 30))
    buf = io.BytesIO()
    kwargs = {}
    if orientation is not None:
        exif = Image.Exif()
        exif[0x0112] = orientation
        kwargs["exif"] = exif
    img.save(buf, fmt, **kwargs)
    return buf.getvalue()


class ThumbnailGenerationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def _put(self, rel: str, data: bytes) -> str:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return rel

    def test_jpeg_resized_and_exif_rotated(self):
        # 800x400 stored with orientation 6 (rotate 90 CW) -> shown 400x800.
        rel = self._put(f"employee_photo/{uuid.uuid4()}/a.jpg", _image_bytes("JPEG", orientation=6))
        thumb = thumbnails.ensure_thumbnail(rel, self.root)
        self.assertIsNotNone(thumb)
        self.assertTrue(str(thumb).endswith("a.jpg.webp"))
        self.assertIn(thumbnails.THUMB_DIR, Path(thumb).parts)
        with Image.open(thumb) as im:
            self.assertEqual(im.format, "WEBP")
            self.assertEqual(im.size, (128, 256))

    def test_png_alpha_kept_and_small_image_not_upscaled(self):
        rel = self._put(f"company_logo/{uuid.uuid4()}/l.png", _image_bytes("PNG", size=(100, 40), mode="RGBA"))
        with Image.open(thumbnails.ensure_thumbnail(rel, self.root)) as im:
            self.assertEqual(im.size, (100, 40))
            self.assertEqual(im.mode, "RGBA")

    def test_cached_then_regenerated_when_original_is_newer(self):
        rel = self._put(f"asset_image/{uuid.uuid4()}/x.png", _image_bytes("PNG"))
        first = thumbnails.ensure_thumbnail(rel, self.root)
        mtime = Path(first).stat().st_mtime
        self.assertEqual(Path(thumbnails.ensure_thumbnail(rel, self.root)).stat().st_mtime, mtime)
        # A thumbnail older than its original (e.g. restored backup) is rebuilt.
        stale = (self.root / rel).stat().st_mtime - 100
        os.utime(first, (stale, stale))
        self.assertGreater(Path(thumbnails.ensure_thumbnail(rel, self.root)).stat().st_mtime, stale)

    def test_non_image_and_corrupt_fall_back(self):
        pdf = self._put(f"employee_document/{uuid.uuid4()}/d.pdf", b"%PDF-1.4 nothing")
        bad = self._put(f"employee_photo/{uuid.uuid4()}/b.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
        self.assertIsNone(thumbnails.ensure_thumbnail(pdf, self.root))
        with self.assertLogs("app.thumbnails", "WARNING"):
            self.assertIsNone(thumbnails.ensure_thumbnail(bad, self.root))
        self.assertFalse(thumbnails.thumb_path_for(bad, self.root).exists())
        self.assertIsNone(thumbnails.ensure_thumbnail(f"employee_photo/{uuid.uuid4()}/missing.png", self.root))

    def test_upload_writes_thumbnail_and_delete_removes_it(self):
        with mock.patch.object(settings, "uploads_dir", str(self.root)):
            upload = UploadFile(io.BytesIO(_image_bytes("PNG")), filename="me.png")
            url, _ = storage.save_uploaded_file(upload, entity_type="employee_photo", entity_id=uuid.uuid4())
            rel = url.removeprefix("/media/")
            thumb = thumbnails.thumb_path_for(rel)
            self.assertTrue(thumb.is_file(), "thumbnail written at upload time")
            # Documents are not thumbnailed eagerly.
            doc = UploadFile(io.BytesIO(_image_bytes("PNG")), filename="scan.png")
            durl, _ = storage.save_uploaded_file(doc, entity_type="employee_document", entity_id=uuid.uuid4())
            self.assertFalse(thumbnails.thumb_path_for(durl.removeprefix("/media/")).exists())
            storage.delete_uploaded_file(url)
            self.assertFalse(thumb.exists())
            self.assertFalse((self.root / rel).exists())


class MediaThumbRouteTests(PeopleTestBase):
    def setUp(self):
        super().setUp()
        self.owner = self.users["owner"]
        self.root = Path(settings.uploads_dir).resolve()
        self.photo = self._put(f"employee_photo/{self.owner.employee_id}/qa-{uuid.uuid4().hex[:8]}.png",
                               _image_bytes("PNG", size=(1200, 900)))

    def _put(self, rel: str, data: bytes) -> str:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        thumb = thumbnails.thumb_path_for(rel, self.root)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        self.addCleanup(lambda: thumb.unlink(missing_ok=True))
        return rel

    def get(self, rel: str, user=None, tenant=None, sign_for=None, size="thumb", prefix="/api/media/"):
        params = {"size": size} if size else {}
        if user is not None:
            params["t"] = security.sign_media_path(sign_for or rel, tenant or self.tenant, user.id)
        return self.client.get(prefix + rel, params=params)

    def test_lazy_thumbnail_for_existing_upload_on_both_paths(self):
        thumb = thumbnails.thumb_path_for(self.photo, self.root)
        self.assertFalse(thumb.exists(), "an 'old' upload has no thumbnail yet")
        for prefix in ("/api/media/", "/media/"):
            with self.subTest(prefix=prefix):
                r = self.get(self.photo, self.owner, prefix=prefix)
                self.assertEqual(r.status_code, 200, r.text[:200])
                self.assertEqual(r.headers["content-type"], "image/webp")
                self.assertEqual(r.headers.get("x-content-type-options"), "nosniff")
                with Image.open(io.BytesIO(r.content)) as im:
                    self.assertEqual(im.size, (256, 192))
                self.assertTrue(thumb.is_file(), "cached on disk")
        full = self.get(self.photo, self.owner, size=None)
        self.assertEqual(full.headers["content-type"], "image/png")
        self.assertEqual(full.content, (self.root / self.photo).read_bytes())
        # Unknown size values serve the original.
        self.assertEqual(self.get(self.photo, self.owner, size="huge").content, full.content)

    def test_non_image_falls_back_to_original(self):
        for name, data in (("doc.pdf", b"%PDF-1.4 nope"), ("bad.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)):
            with self.subTest(name):
                rel = self._put(f"employee_photo/{self.owner.employee_id}/qa-{uuid.uuid4().hex[:6]}-{name}", data)
                r = self.get(rel, self.owner)
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.content, data)
                self.assertNotEqual(r.headers["content-type"], "image/webp")

    def assert_parity(self, rel: str, **kw):
        orig = self.get(rel, size=None, **kw).status_code
        thumb = self.get(rel, **kw).status_code
        self.assertEqual(thumb, orig)
        self.assertIn(thumb, (401, 403, 404))
        return thumb

    def test_auth_parity(self):
        # A document the ESS employee may not open: same refusal for the thumb.
        doc = self._put(f"employee_document/{self.owner.employee_id}/qa-{uuid.uuid4().hex[:8]}.png",
                        _image_bytes("PNG"))
        self.assertEqual(self.get(doc, self.owner).status_code, 200)
        # (403, or 404 when that user belongs to another company of the tenant.)
        self.assertIn(self.assert_parity(doc, user=self.users["employee"]), (403, 404))
        # No token, and a token for another file.
        self.assertEqual(self.assert_parity(self.photo), 401)
        self.assertEqual(self.assert_parity(doc, user=self.owner, sign_for=self.photo), 401)
        # A record outside the caller's company.
        stray = self._put(f"employee_photo/{uuid.uuid4()}/qa.png", _image_bytes("PNG"))
        self.assertEqual(self.assert_parity(stray, user=self.owner), 404)
        # The thumbnail cache tree is never servable by its own path.
        self.assertEqual(self.get(self.photo, self.owner).status_code, 200)
        cached = thumbnails.thumb_path_for(self.photo, self.root).relative_to(self.root).as_posix()
        self.assertEqual(self.get(cached, self.owner, size=None).status_code, 404)
        self.assertEqual(self.get(cached, self.owner).status_code, 404)
        # Another tenant's user (last: may switch this session's search path).
        other = self.db.execute(text(
            "SELECT id FROM public.users WHERE tenant_slug = :s AND is_active LIMIT 1"),
            {"s": OTHER_TENANT}).first()
        if other is not None:
            self.assert_parity(self.photo, user=mock.Mock(id=other.id), tenant=OTHER_TENANT)


if __name__ == "__main__":
    unittest.main()
