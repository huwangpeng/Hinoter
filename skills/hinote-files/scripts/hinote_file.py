#!/usr/bin/env python3
"""Read Huawei .hinote archives and make narrowly scoped edits to a copy."""

import argparse
from collections import defaultdict
from contextlib import contextmanager
from copy import copy
import gzip
import hashlib
import html
from html.parser import HTMLParser
import io
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
from zipfile import BadZipFile, ZipFile


MANIFEST = "custom_md.jhinote"
MAX_METADATA = 16 * 1024 * 1024
MAX_TOTAL_METADATA = 64 * 1024 * 1024
MAX_ENTRIES = 20_000
MAX_ARCHIVE_DATA = 2 * 1024**3


class InvalidNote(ValueError):
    pass


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise InvalidNote(f"Duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def invalid_constant(token):
    raise InvalidNote(f"Invalid JSON number: {token}")


def read_json(archive, name, budget=None):
    if archive.getinfo(name).file_size > MAX_METADATA:
        raise InvalidNote(f"Compressed metadata is too large: {name}")
    limit = min(MAX_METADATA, budget[0]) if budget is not None else MAX_METADATA
    with gzip.GzipFile(fileobj=io.BytesIO(archive.read(name))) as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise InvalidNote(f"Expanded metadata exceeds the allowed size: {name}")
    if budget is not None:
        budget[0] -= len(raw)
    obj = json.loads(raw, object_pairs_hook=unique_object, parse_constant=invalid_constant)
    if not isinstance(obj, dict):
        raise InvalidNote(f"Expected a JSON object: {name}")
    return obj


def write_json(obj):
    raw = json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_METADATA:
        raise InvalidNote("Edited metadata is too large")
    return gzip.compress(raw, mtime=0)


@contextmanager
def open_note(path):
    if path.suffix.lower() != ".hinote":
        raise InvalidNote("Expected a .hinote file")
    with ZipFile(path) as archive:
        infos = archive.infolist()
        if len(infos) > MAX_ENTRIES or sum(info.file_size for info in infos) > MAX_ARCHIVE_DATA:
            raise InvalidNote("Archive is larger than this tool's safety limits")
        seen = set()
        for info in infos:
            name = info.filename
            segments = name.rstrip("/").split("/")
            if name in seen or "\\" in name or any(not s or s in (".", "..") or ":" in s for s in segments):
                raise InvalidNote(f"Unsafe or duplicate ZIP entry: {name!r}")
            if info.flag_bits & 1:
                raise InvalidNote("Encrypted ZIP entries are not supported")
            seen.add(name)
        yield archive


def records(archive):
    names = archive.namelist()
    roots = [name for name in names if "/" not in name and name.endswith(".jhinote") and name != MANIFEST]
    if len(roots) != 1:
        raise InvalidNote("Expected exactly one root note record")
    budget = [MAX_TOTAL_METADATA]
    note = read_json(archive, roots[0], budget)
    content = note.get("customNoteContent")
    if not isinstance(content, dict):
        raise InvalidNote("Missing customNoteContent")
    pages = []
    for name in names:
        if not (name.startswith("pages/") and name.count("/") == 1 and name.endswith(".jhinote")):
            continue
        raw = read_json(archive, name, budget)
        page = raw.get("customNotePageContent", raw)
        if not isinstance(page, dict):
            raise InvalidNote(f"Invalid page object: {name}")
        pages.append((name, raw, page))
    pages.sort(key=lambda entry: entry[2].get("pageNumber") if type(entry[2].get("pageNumber")) is int else -1)
    return roots[0], note, content, pages


def note_kind(archive, content, pages):
    metadata = content.get("data1") or "{}"
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            metadata = {}
    for fields in (content, metadata):
        if isinstance(fields, dict) and (str(fields.get("isInfNote")).lower() in ("1", "true") or fields.get("infStylusPath")):
            return "infinite"
    for info in archive.infolist():
        if info.filename.startswith("files/") and info.file_size >= 12:
            with archive.open(info) as stream:
                if stream.read(12) == b"PENKITINFENG":
                    return "infinite"
    return "paged" if pages else "unknown"


class TextRuns(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.runs = []
        self.spans = []
        self.current = None
        self.offsets = [0, *(match.end() for match in re.finditer("\n", source))]
        self.feed(source)
        self.close()

    def source_offset(self):
        line, column = self.getpos()
        return self.offsets[line - 1] + column

    def handle_starttag(self, tag, attrs):
        if tag == "hw_font":
            if self.current is not None:
                raise InvalidNote("Nested hw_font elements are not supported")
            self.start = self.source_offset() + len(self.get_starttag_text())
            self.current = []
        elif tag == "br" and self.current is not None:
            self.current.append("\n")

    def handle_data(self, data):
        if self.current is not None:
            self.current.append(data)

    def handle_endtag(self, tag):
        if tag == "hw_font" and self.current is not None:
            self.runs.append("".join(self.current))
            self.spans.append((self.start, self.source_offset()))
            self.current = None

    def handle_startendtag(self, tag, attrs):
        if tag == "br" and self.current is not None:
            self.current.append("\n")


def get_elements(page):
    items = page.get("pageElement") or []
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise InvalidNote("Invalid pageElement array")
    return items


def is_text(item):
    return type(item.get("elementType")) is int and item["elementType"] == 0 and isinstance(item.get("html"), str)


def inspect(archive, content, pages, include_text):
    result = {
        "title": content.get("noteTitle"), "version": content.get("extendFields"),
        "kind": note_kind(archive, content, pages), "pageCount": len(pages),
        "hasManifest": MANIFEST in archive.namelist(),
        "pages": [],
    }
    for name, _, page in pages:
        elements = get_elements(page)
        summary = {
            "pageNumber": page.get("pageNumber"), "member": name,
            "textBoxes": sum(is_text(el) for el in elements),
            "images": sum(el.get("elementType") == 1 for el in elements),
            "hasImportedBackground": bool(page.get("bkgAttachmentId")),
        }
        if include_text:
            summary["text"] = [
                {"elementIndex": index, "runs": TextRuns(el["html"]).runs}
                for index, el in enumerate(elements) if is_text(el)
            ]
        result["pages"].append(summary)
    return result


def replace_text(pages, number, index, old, new):
    if not old or old == new or any(ord(ch) < 32 for ch in old + new):
        raise InvalidNote("Provide different single-line text and a nonempty --old value")
    matches = [record for record in pages if type(record[2].get("pageNumber")) is int and record[2]["pageNumber"] == number]
    if len(matches) != 1:
        raise InvalidNote("Page number was not found or is ambiguous")
    name, obj, page = matches[0]
    items = get_elements(page)
    if index < 0 or index >= len(items) or not is_text(items[index]):
        raise InvalidNote("Element index does not identify a text box")
    element = items[index]
    markup = element["html"]
    # The same literal must occur once, wholly inside one plain hw_font run.
    literal = re.compile(r"(?=" + re.escape(old) + r")")
    parsed = TextRuns(markup)
    if parsed.current is not None:
        raise InvalidNote("The selected text box contains an unclosed font run")
    selected = None
    for run, span in zip(parsed.runs, parsed.spans):
        for _ in literal.finditer(run):
            if selected is not None:
                raise InvalidNote("Expected exactly one literal match in the selected text box")
            selected = (run, span)
    if selected is None:
        raise InvalidNote("Expected exactly one literal match in the selected text box")
    run, (start, end) = selected
    if "<" in markup[start:end] or html.unescape(markup[start:end]) != run:
        raise InvalidNote("The match crosses formatting tags; this edit is not supported")
    text = run.replace(old, new, 1)
    if not text:
        raise InvalidNote("The edit would leave an empty font run")
    encoded = "".join(ch if ch.isascii() and ch not in "<>&\"'" else f"&#x{ord(ch):X};" for ch in text)
    element["html"] = markup[:start] + encoded + markup[end:]
    return name, write_json(obj)


def digest_member(archive, name):
    digest = hashlib.sha256()
    with archive.open(name) as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def check_manifest(archive, changes=None):
    if MANIFEST not in archive.namelist():
        return None
    manifest = read_json(archive, MANIFEST)
    rows = manifest.get("customMdContents")
    if not isinstance(rows, list):
        raise InvalidNote("Unsupported manifest structure")
    aliases = defaultdict(set)
    for info in archive.infolist():
        name = info.filename
        if info.is_dir() or name == MANIFEST:
            continue
        for alias in (name, name.rsplit("/", 1)[-1]):
            aliases[hashlib.sha256(alias.encode("utf-8")).hexdigest()].add(name)
    digests = {}
    updated = False
    for row in rows:
        if not isinstance(row, dict) or not all(isinstance(row.get(k), str) and re.fullmatch(r"[a-fA-F0-9]{64}", row[k]) for k in ("fileNameMdStr", "fileMdStr")):
            raise InvalidNote("Unsupported manifest row")
        candidates = aliases[row["fileNameMdStr"].lower()]
        if len(candidates) != 1:
            raise InvalidNote("Manifest references an unknown or ambiguous member")
        name = next(iter(candidates))
        if name not in digests:
            digests[name] = digest_member(archive, name)
        if row["fileMdStr"].lower() != digests[name]:
            raise InvalidNote(f"Manifest checksum mismatch: {name}")
        if changes is not None and name in changes:
            current = hashlib.sha256(changes[name]).hexdigest()
            row["fileMdStr"] = current if row["fileMdStr"].islower() else current.upper()
            updated = True
    if updated:
        changes[MANIFEST] = write_json(manifest)
    return len(rows)


def verify(archive):
    bad = archive.testzip()
    if bad:
        raise InvalidNote(f"ZIP CRC check failed: {bad}")
    _, _, content, pages = records(archive)
    return {"zipOk": True, "manifestEntriesChecked": check_manifest(archive),
            "kind": note_kind(archive, content, pages), "pageCount": len(pages)}


def save_copy(archive, changes, source, target):
    if target.suffix.lower() != ".hinote" or source.resolve() == target.resolve():
        raise InvalidNote("Choose a different .hinote output path")
    if target.exists():
        raise InvalidNote("Output already exists; choose a new name")
    check_manifest(archive, changes)
    with tempfile.TemporaryDirectory(prefix="hinote-", dir=target.parent) as tmp:
        staged = Path(tmp) / "checked.hinote"
        with ZipFile(staged, "w") as out:
            out.comment = archive.comment
            for info in archive.infolist():
                name = info.filename
                if name in changes or info.is_dir():
                    out.writestr(copy(info), changes.get(name, b""))
                else:
                    with archive.open(info) as incoming, out.open(copy(info), "w") as outgoing:
                        shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)
        with open_note(staged) as result:
            report = verify(result)
            if archive.namelist() != result.namelist():
                raise InvalidNote("Output member list changed")
            for name in archive.namelist():
                if name not in changes:
                    before, after = archive.getinfo(name), result.getinfo(name)
                    if (before.CRC, before.file_size) != (after.CRC, after.file_size):
                        raise InvalidNote(f"Unedited member changed: {name}")
        # Exclusive creation prevents a second process from overwriting an existing file.
        with target.open("xb") as output:
            try:
                with staged.open("rb") as ready:
                    shutil.copyfileobj(ready, output)
                output.flush()
            except BaseException:
                output.close()
                target.unlink()
                raise
    return {"output": str(target), "changedMembers": list(changes), **report}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("inspect", "verify", "rename", "replace-text"):
        action = sub.add_parser(name)
        action.add_argument("source", type=Path)
        if name == "inspect":
            action.add_argument("--text", action="store_true", help="Include decoded typed text")
        if name in ("rename", "replace-text"):
            action.add_argument("--output", type=Path, required=True)
        if name == "rename":
            action.add_argument("--title", required=True)
        if name == "replace-text":
            action.add_argument("--page", type=int, required=True, help="Stored pageNumber")
            action.add_argument("--element", type=int, required=True, help="Zero-based elementIndex from inspect --text")
            action.add_argument("--old", required=True)
            action.add_argument("--new", required=True)
    args = parser.parse_args()
    try:
        with open_note(args.source) as archive:
            if args.command == "verify":
                report = verify(archive)
            else:
                root, note, content, pages = records(archive)
                if args.command == "inspect":
                    report = inspect(archive, content, pages, args.text)
                else:
                    if note_kind(archive, content, pages) != "paged":
                        raise InvalidNote("Writing is supported only for recognized paged notes")
                    if args.command == "rename":
                        if not args.title.strip() or args.title == content.get("noteTitle") or any(ord(ch) < 32 for ch in args.title):
                            raise InvalidNote("Provide a different, nonempty, single-line title")
                        content["noteTitle"] = args.title
                        changes = {root: write_json(note)}
                    else:
                        name, updated = replace_text(pages, args.page, args.element, args.old, args.new)
                        changes = {name: updated}
                    report = save_copy(archive, changes, args.source, args.output)
    except (ValueError, OSError, EOFError, RuntimeError, BadZipFile, NotImplementedError) as exc:
        parser.exit(1, f"hinote-file: {exc}\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    main()
