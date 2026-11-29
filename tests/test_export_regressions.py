import gzip
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import hinote_vector_export as export


TEXT = {
    "elementType": 0,
    "html": '<font color="#FF112233"><hw_font size="1.2">Text only</hw_font></font>',
}


def write_note(path, *pages):
    path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(path, "w") as archive:
        for page in pages:
            data = json.dumps({"customNotePageContent": page}).encode()
            archive.writestr(f"pages/{page['pageNumber']}.jhinote", gzip.compress(data))


class ExportRegressions(unittest.TestCase):
    def test_text_only_page_is_exported(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            note = root / "text.hinote"
            write_note(note, {"pageNumber": 1, "pageElement": [TEXT]})
            result = export.export_archive(note, root / "out")
            self.assertIn("Text only", (result / "svg" / "page-1.svg").read_text(encoding="utf-8"))
            self.assertTrue((result / "text.pdf").read_bytes().startswith(b"%PDF"))

    def test_same_name_exports_do_not_touch_earlier_results(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = root / "a" / "same.hinote", root / "b" / "same.hinote"
            page = {"pageNumber": 1, "pageElement": [TEXT]}
            write_note(first, page, {**page, "pageNumber": 2})
            write_note(second, page)
            a = export.export_archive(first, root / "out")
            original_pdf = (a / "same.pdf").read_bytes()
            b = export.export_archive(second, root / "out")
            c = export.export_archive(second, root / "out")
            self.assertEqual([a.name, b.name, c.name], ["same", "same-2", "same-3"])
            self.assertEqual((a / "same.pdf").read_bytes(), original_pdf)
            self.assertTrue((a / "svg" / "page-2.svg").is_file())
            self.assertFalse((b / "svg" / "page-2.svg").exists())

    def test_invalid_text_metadata_uses_default_dpi(self):
        for metadata in ("", "broken", "null", "[]", '{"sourceDpi":"bad"}', '{"sourceDpi":0}'):
            with self.subTest(metadata=metadata):
                page = export.build_page({"pageElement": [{**TEXT, "data1": metadata}]}, {})
                self.assertAlmostEqual(page.texts[0].lines[0][-1], 20)
        page = export.build_page({"pageElement": [{**TEXT, "data1": '{"sourceDpi":200}'}]}, {})
        self.assertAlmostEqual(page.texts[0].lines[0][-1], 10)
