import gzip
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZIP_DEFLATED, ZipFile


SCRIPT = Path(__file__).resolve().parents[1] / "skills/hinote-files/scripts/hinote_file.py"
MANIFEST = "custom_md.jhinote"
ROOT = "note.jhinote"
PAGE = "pages/b.jhinote"
OTHER = "pages/a.jhinote"
RESOURCE = "files/strokes.bin"


def packed(obj):
    return gzip.compress(json.dumps(obj, ensure_ascii=False).encode(), mtime=0)


def checksum(name, data):
    return {"fileMdStr": hashlib.sha256(data).hexdigest().upper(),
            "fileNameMdStr": hashlib.sha256(name.encode()).hexdigest()}


class HinoteSkillTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.original = self.folder / "original note.hinote"
        self.output = self.folder / "edited note.hinote"

    def fixture(self, text=None, *, infinite=False, corrupt=False, manifest=True):
        if text is None:
            text = '<note><font color="#ff112233"><hw_font size="1.15">草&#x7A3F; &amp; draft</hw_font></font><br><hw_font size="2">Keep me</hw_font></note>'
        page = {"pageNumber": 3, "id": "b", "pageElement": [
            {"elementType": 1, "filePath": "/private/manual.png"},
            {"elementType": 0, "html": text, "positionX": 0.125, "unknown": {"keep": True}},
        ]}
        entries = {
            PAGE: packed({"customNotePageContent": page, "outer": [1, 2]}),
            OTHER: packed({"customNotePageContent": {"pageNumber": 1, "pageElement": []}}),
            RESOURCE: b"PENKITINFENG strokes" if infinite else b"PENCILENGINE strokes",
            "files/manual.png": b"image bytes",
            ROOT: packed({"customNoteContent": {"noteTitle": "Before", "extendFields": "hinote_1.0.6", "data1": "{}"}}),
        }
        if manifest:
            rows = [checksum(PAGE, entries[PAGE]), checksum(ROOT, entries[ROOT]), checksum("strokes.bin", entries[RESOURCE])]
            if corrupt:
                rows[0]["fileMdStr"] = "0" * 64
            entries[MANIFEST] = packed({"customMdContents": rows, "unknown": "retain"})
        with ZipFile(self.original, "w", ZIP_DEFLATED) as archive:
            archive.comment = b"preserve comment"
            for name, value in entries.items():
                archive.writestr(name, value)
        return entries

    def run_cli(self, action, *args, path=None, error=None):
        result = subprocess.run([sys.executable, str(SCRIPT), action, str(path or self.original), *map(str, args)],
                                capture_output=True, encoding="utf-8", timeout=10)
        if error:
            self.assertEqual(result.returncode, 1, result)
            self.assertIn(error, result.stderr)
            return None
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def edit(self, old, new, error=None):
        return self.run_cli("replace-text", "--page", 3, "--element", 1,
                            "--old", old, "--new", new, "--output", self.output, error=error)

    def test_inspection_sorts_pages_and_decodes_text_at_original_index(self):
        self.fixture()
        result = self.run_cli("inspect", "--text")
        self.assertEqual(result["kind"], "paged")
        self.assertEqual([x["pageNumber"] for x in result["pages"]], [1, 3])
        self.assertEqual(result["pages"][1]["text"], [{"elementIndex": 1, "runs": ["草稿 & draft", "Keep me"]}])
        self.assertEqual(self.run_cli("verify")["manifestEntriesChecked"], 3)

    def test_replacement_escapes_markup_and_changes_only_target_and_manifest(self):
        before = self.fixture()
        source_bytes = self.original.read_bytes()
        result = self.edit("草稿 & draft", "定稿 <A> & 😀")
        self.assertEqual(result["changedMembers"], [PAGE, MANIFEST])
        self.assertEqual(self.original.read_bytes(), source_bytes)
        with ZipFile(self.output) as updated:
            self.assertEqual(updated.namelist(), list(before))
            self.assertEqual(updated.comment, b"preserve comment")
            for name, data in before.items():
                if name not in (PAGE, MANIFEST):
                    self.assertEqual(updated.read(name), data)
            page = json.loads(gzip.decompress(updated.read(PAGE)))
            self.assertEqual(page["outer"], [1, 2])
            item = page["customNotePageContent"]["pageElement"][1]
            self.assertNotIn("<A>", item["html"])
            self.assertIn('<font color="#ff112233"><hw_font size="1.15">', item["html"])
            self.assertEqual(item["positionX"], 0.125)
            self.assertEqual(item["unknown"], {"keep": True})
            manifest = json.loads(gzip.decompress(updated.read(MANIFEST)))
            self.assertEqual(manifest["customMdContents"][0], checksum(PAGE, updated.read(PAGE)))
        readback = self.run_cli("inspect", "--text", path=self.output)
        self.assertEqual(readback["pages"][1]["text"][0]["runs"], ["定稿 <A> & 😀", "Keep me"])

    def test_rename_rejects_overwrite_and_leaves_other_members_unchanged(self):
        before = self.fixture(manifest=False)
        args = ("--title", "After", "--output", self.output)
        self.assertEqual(self.run_cli("rename", *args)["changedMembers"], [ROOT])
        self.assertEqual(self.run_cli("inspect", path=self.output)["title"], "After")
        self.assertIsNone(self.run_cli("verify", path=self.output)["manifestEntriesChecked"])
        self.run_cli("rename", *args, error="Output already exists")
        self.run_cli("rename", "--title", "After", "--output", self.original, error="different .hinote output path")
        with ZipFile(self.output) as archive:
            for name in before.keys() - {ROOT}:
                self.assertEqual(archive.read(name), before[name])

    def test_duplicate_nested_and_cross_run_matches_do_not_write(self):
        candidates = [
            ('<hw_font size="1">aaa</hw_font>', "aa", "exactly one"),
            ('<!--<hw_font>Draft</hw_font>--><hw_font size="1"><b>Draft</b></hw_font>', "Draft", "formatting tags"),
            ('<hw_font size="1">Dra</hw_font><hw_font size="2">ft</hw_font>', "Draft", "exactly one"),
        ]
        for markup, old, error in candidates:
            with self.subTest(markup=markup):
                self.fixture(markup)
                self.edit(old, "Final", error)
                self.assertFalse(self.output.exists())

    def test_infinite_and_bad_hash_rejected_for_writing(self):
        self.fixture(infinite=True)
        self.assertEqual(self.run_cli("inspect")["kind"], "infinite")
        self.edit("draft", "final", "only for recognized paged notes")
        self.fixture(corrupt=True)
        self.run_cli("verify", error="Manifest checksum mismatch")
        self.edit("draft", "final", "Manifest checksum mismatch")
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
