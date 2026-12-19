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

    def test_bezier_mode_emits_smooth_svg_and_highlighter_group(self):
        pen_stroke = export.Stroke(
            points=[(10.0, 20.0), (40.0, 25.0), (70.0, 15.0), (100.0, 40.0)],
            pressures=[0.3, 0.6, 0.8, 0.4],
            base_width=6.0,
            color=(10, 89, 247),
            opacity=1.0,
            pen_type=1,
        )
        hl_stroke = export.Stroke(
            points=[(10.0, 60.0), (80.0, 60.0), (80.0, 90.0)],
            pressures=[0.5, 0.5, 0.5],
            base_width=20.0,
            color=(255, 230, 0),
            opacity=0.35,
            pen_type=5,
        )
        page = export.Page(
            name="page-1",
            width=1000.0,
            height=1414.0,
            background=(255, 255, 255),
            strokes=[pen_stroke, hl_stroke],
            images=[],
            texts=[],
        )
        svg = export.svg_document("Bezier test", page, mode="bezier")
        self.assertIn('stroke-linecap="round"', svg)
        self.assertIn('stroke-linejoin="round"', svg)
        self.assertIn("C", svg)
        self.assertIn('stroke-opacity="0.35"', svg)
        self.assertIn('<g fill="none" stroke="#0a59f7"', svg)

        with TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "bezier.pdf"
            export.write_pdf(pdf_path, [page], mode="bezier")
            raw = pdf_path.read_bytes()
            self.assertTrue(raw.startswith(b"%PDF"))
            self.assertIn(b"/Group << /Type /Group /S /Transparency /I true >>", raw)

    def test_bezier_short_interval_does_not_loop_after_long_jump(self):
        stroke = export.Stroke(
            points=[(10, 50), (110, 50), (111, 50), (160, 50)],
            pressures=[0.5] * 4, base_width=10, color=(12, 34, 56), opacity=1, pen_type=1,
        )
        segments, dot = export.catmull_rom_segments(stroke)
        self.assertIsNone(dot)
        start, c1, c2, end, *_ = segments[1]
        self.assertLessEqual(start[0], c1[0])
        self.assertLessEqual(c1[0], c2[0])
        self.assertLessEqual(c2[0], end[0])
        self.assertAlmostEqual(c1[0] - start[0], start[0] - segments[0][2][0])

    def test_bezier_single_point_renders_dot(self):
        dot_stroke = export.Stroke(
            points=[(50.0, 50.0)],
            pressures=[0.5],
            base_width=8.0,
            color=(0, 0, 0),
            opacity=1.0,
            pen_type=1,
        )
        page = export.Page(
            name="page-1",
            width=1000.0,
            height=1414.0,
            background=(255, 255, 255),
            strokes=[dot_stroke],
            images=[],
            texts=[],
        )
        svg = export.svg_document("Dot test", page, mode="bezier")
        self.assertIn("<circle ", svg)
        cmds, is_dot = export._pdf_bezier_commands(dot_stroke, 1414.0)
        self.assertTrue(is_dot)
        self.assertIn("f", cmds)

    def test_bezier_svg_smaller_than_classic_and_pdf_smaller_than_compact_on_fixture(self):
        import math
        pts = [(50.0 + i * 10.0, 200.0 + math.sin(i * 0.3) * 40.0) for i in range(40)]
        prs = [0.4 + 0.3 * math.sin(i * 0.15) for i in range(40)]
        stroke = export.Stroke(
            points=pts, pressures=prs, base_width=5.0,
            color=(0, 0, 0), opacity=1.0, pen_type=1,
        )
        page = export.Page(
            name="page-1",
            width=1000.0, height=1414.0, background=(255, 255, 255),
            strokes=[stroke], images=[], texts=[],
        )
        svg_bezier = export.svg_document("Bezier", page, mode="bezier")
        self.assertLess(len(svg_bezier), len(export.svg_document("Classic", page, mode="classic")))
        with TemporaryDirectory() as directory:
            compact_pdf = Path(directory) / "compact.pdf"
            bezier_pdf = Path(directory) / "bezier.pdf"
            export.write_pdf(compact_pdf, [page], mode="compact")
            export.write_pdf(bezier_pdf, [page], mode="bezier")
            self.assertLess(bezier_pdf.stat().st_size, compact_pdf.stat().st_size)
