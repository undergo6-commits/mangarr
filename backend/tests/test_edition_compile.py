from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from mangarr.library.edition_compile import compile_edition


def test_export_preserves_inputs_and_refuses_overwrite(tmp_path):
    library = tmp_path / "library"
    export = tmp_path / "export"
    library.mkdir()
    export.mkdir()
    chapters = []
    for n in (1, 2):
        path = library / f"{n}.cbz"
        with ZipFile(path, "w") as archive:
            archive.writestr("001.jpg", bytes([n]) * 32)
        chapters.append(SimpleNamespace(number=n, excluded=False, downloaded=True, file_path=str(path)))
    manifest = SimpleNamespace(state="verified", language="en", catalog_id=42,
        publisher="Publisher", evidence_url="https://example.org", reviewed_at=True,
        expected_chapters=["1", "2"], series_id=1, id=1, volume=1)
    originals = [open(c.file_path, "rb").read() for c in chapters]
    result = compile_edition(manifest, 42, chapters, export, [library], "Series")
    assert result["pages"] == 2
    with ZipFile(result["path"]) as archive:
        assert archive.read("0001-0001.jpg") == bytes([1]) * 32
        assert archive.read("0002-0001.jpg") == bytes([2]) * 32
    with pytest.raises(FileExistsError):
        compile_edition(manifest, 42, chapters, export, [library], "Series")
    assert [open(c.file_path, "rb").read() for c in chapters] == originals
    with pytest.raises(ValueError, match="overlaps"):
        compile_edition(manifest, 42, chapters, library, [library], "Series")
