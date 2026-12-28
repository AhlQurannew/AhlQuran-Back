"""Login slides whose uploaded file disappeared are dropped instead of showing an empty panel."""
import asyncio

from app.api.v1.routes.site import BUILTIN_PATH, _drop_slides_without_file
from app.core.config import settings
from app.models.login_slide import LoginSlide


class FakeSession:
    def __init__(self):
        self.deleted = []
        self.commits = 0

    async def delete(self, obj):
        self.deleted.append(obj)

    async def commit(self):
        self.commits += 1


def test_drops_uploaded_slides_whose_file_is_gone(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    (tmp_path / "login_slides").mkdir()
    (tmp_path / "login_slides" / "kept.webp").write_bytes(b"img")
    builtin = LoginSlide(id=1, image_path=BUILTIN_PATH, position=1, is_builtin=True)
    kept = LoginSlide(id=2, image_path="login_slides/kept.webp", position=2, is_builtin=False)
    gone = LoginSlide(id=3, image_path="login_slides/gone.webp", position=3, is_builtin=False)
    db = FakeSession()

    result = asyncio.run(_drop_slides_without_file(db, [builtin, kept, gone]))

    assert result == [builtin, kept]
    assert db.deleted == [gone]
    assert db.commits == 1


def test_no_write_when_every_file_exists(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    builtin = LoginSlide(id=1, image_path=BUILTIN_PATH, position=1, is_builtin=True)
    db = FakeSession()

    assert asyncio.run(_drop_slides_without_file(db, [builtin])) == [builtin]
    assert db.deleted == [] and db.commits == 0
