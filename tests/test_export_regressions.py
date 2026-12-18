import gzip
import json
from pathlib import Path
import struct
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


def pencilengine(strokes, layout):
    """Build a minimal PENCILENGINE binary for the three known style layouts.

    ``layout`` is the distance from a style record to its point table: 60 for
    1.0.5, 52 for 1.0.6 (plus a 16-byte layer UUID), 76 for 1.0.7 (plus the
    same UUID and 24 extra bytes after the style record).
    """
    out = bytearray(b"PENCILENGINE")
    out.extend(b"\x00" * (112 - len(out)))
    out.extend(struct.pack(">I", len(strokes)))  # file header's point-table count
    out.extend(b"\x00" * (128 - len(out)))
    for index, ((x0, y0), (x1, y1)) in enumerate(strokes):
        if layout == 60:
            out.extend(struct.pack(">f", 2))          # point count mirror
            out.extend(struct.pack(">I", 0x01000000))  # color-order flag
            out.extend(struct.pack(">I", 0xFFFFFFFF))  # black sentinel
            out.extend(struct.pack(">I", 1))           # pen type
            out.extend(struct.pack(">I", 0))           # reserved
            out.extend(struct.pack(">f", 0) * 3)       # BGR
            out.extend(struct.pack(">f", 1.0))         # softness
            out.extend(struct.pack(">f", 1.0))
            out.extend(struct.pack(">f", 4.0))         # base width
            out.extend(b"\x00" * 16)                   # reserved (60-byte record)
        else:
            out.extend(bytes([0xab]) * 16)             # custom layer UUID
            out.extend(struct.pack(">I", 1))           # pen type
            out.extend(struct.pack(">I", 0xFFFFFFFF))  # black sentinel
            out.extend(struct.pack(">fff", .9686, .349, .0392))  # BGR
            out.extend(struct.pack(">f", 1.0))         # softness
            out.extend(struct.pack(">f", 1.0))
            out.extend(struct.pack(">f", 4.0))         # base width
            out.extend(b"\x00" * 16)
            out.extend(struct.pack(">f", 1.0))
            if layout == 76:
                out.extend(bytes([1 if index == 0 else 0]) * 24)
        out.extend(struct.pack(">IIII", 0, 2, 36, 0))
        for x, y in ((x0, y0), (x1, y1)):
            out.extend(struct.pack(">I", 0))
            out.extend(struct.pack(">f", x))
            out.extend(struct.pack(">f", y))
            out.extend(struct.pack(">I", 0))
            out.extend(struct.pack(">f", 0.5))         # pressure
            out.extend(b"\x00" * 16)
    return bytes(out)


class ExportRegressions(unittest.TestCase):
    def test_all_three_pencilengine_style_layouts_parse(self):
        strokes = [((10.0, 20.0), (30.0, 40.0)), ((50.0, 60.0), (70.0, 80.0))]
        for layout in (60, 52, 76):  # 1.0.5, 1.0.6, 1.0.7
            with self.subTest(layout=layout):
                parsed = export.parse_pencilengine(pencilengine(strokes, layout))
                self.assertEqual(len(parsed), 2)
                self.assertEqual(parsed[0].points, list(strokes[0]))
                self.assertAlmostEqual(parsed[0].base_width, 4.0)
                self.assertEqual(parsed[0].color, (0, 0, 0) if layout == 60 else (10, 89, 247))
                self.assertEqual(parsed[0].layer, "0" if layout == 60 else "ab" * 16)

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
