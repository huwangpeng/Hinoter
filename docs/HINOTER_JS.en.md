# hinoter.js

[中文](HINOTER_JS.md) | English | [日本語](HINOTER_JS.jp.md)

[hinoter.js](../hinoter.js) is a single-file browser SDK for Huawei Notes `.hinote` files. It reads the archive, renders pages or an infinite canvas, and exports PDF, SVG, and PNG without a build step or server. Load it with a normal script tag; it also exports CommonJS for tests.

```html
<script src="hinoter.js"></script>
<script>
  const note = await Hinoter.importNote(file, { onProgress: console.log });
  const canvas = await Hinoter.renderPreview(note, { pageIndex: 0, width: 1200 });
  document.querySelector('#viewer').append(canvas);
  const { blob, filename } = await Hinoter.exportNote(note, { format: 'pdf' });
</script>
```

Use `file://` pages or any static host. Nothing is uploaded.

## API

| Function | Purpose |
| --- | --- |
| `importNote(source, options?)` | Parse a `File`, `Blob`, `ArrayBuffer`, or typed array. Resolves to a note. |
| `renderPreview(note, options?)` | Render one page of a paged note, or fit an infinite canvas. Resolves to a `<canvas>`. |
| `renderPage(page, options?)` | Render a single page from `note.pages`. |
| `renderInfinite(note, canvas, options?)` | Draw an infinite canvas with a given scale and offset. |
| `getInfiniteInfo(note)` | Bounds, stroke and point counts, and per-block metadata. |
| `fitInfinite(note, width, height, padding?)` | Scale and offset that fit the ink in a viewport. |
| `exportNote(note, options?)` | Resolve a `Blob` for PDF, SVG (ZIP), or PNG. |
| `pageToSvg(note, index, options?)` | Return the page as an SVG string. |
| `pngPageSize(page, paper?, ppi?)` | Pixel size of a page on a paper size. |
| `noteFont` | Font stack used for typed text in SVG, canvas, and PDF output. |

### importNote

```js
const note = await Hinoter.importNote(file, {
  name: 'meeting.hinote',        // optional; defaults to file.name
  pdfjs: window.pdfjsLib,        // optional; enables PDF backgrounds and PDF text search
  layerName: (id, index) => id === '0' ? 'Default' : 'Layer ' + index,
  onProgress: ({ phase, percent, current, total }) => {},
});
```

The result is `{ kind: 'paged', pages, name, title, version, warnings }` or `{ kind: 'infinite', blocks, thumbnailArea, ... }`. Paged notes keep blank pages and stay in stored page order. `warnings` lists `PDF_BACKGROUND_UNAVAILABLE` when a note needs pdf.js but none was passed.

### renderPreview

```js
const canvas = await Hinoter.renderPreview(note, {
  pageIndex: 0,          // paged notes only
  width: 1200,           // CSS pixels
  height: undefined,     // defaults to the page ratio
  outlineMode: 'compact' // or 'bezier', 'classic'
});
```

Pass `height` together with `width` for infinite canvases. Rendering a large page down to a thumbnail is supported; use a second call at a larger width when the user zooms in, rather than scaling one canvas.

For paged notes, pass the same `outlineMode` to `renderPreview`, `renderPage`, `pageToSvg` and `exportNote` to match the preview and export. Use `compact` (default), `bezier` for smooth pressure-sensitive curves, or `classic` for per-segment outlines.

### renderInfinite

```js
const info = Hinoter.getInfiniteInfo(note);
const view = Hinoter.fitInfinite(note, canvas.clientWidth, canvas.clientHeight);
Hinoter.renderInfinite(note, canvas, { ...view, grid: true, pixelRatio: devicePixelRatio });
```

Set `canvas.width` and `canvas.height` before drawing, multiplied by `pixelRatio` for sharp output on high-density screens.

### exportNote

```js
const { blob, filename } = await Hinoter.exportNote(note, {
  format: 'png',            // 'pdf' | 'svg' | 'png'
  pageIndices: [0, 2, 5],   // paged notes; defaults to every page
  name: 'meeting',          // file name without extension
  outlineMode: 'compact',
  paper: 'a4',              // png only: a4, a3, a5, letter
  ppi: 300,                 // png only: 72 to 1200
  onProgress: ({ phase, percent }) => {},
});
```

PDF and SVG export is vector based. A single PNG page resolves to a `.png`; several pages resolve to a `.zip`. Infinite canvases export as a single PNG fitted to `width` (default 1600). The function never starts a download; attach the blob to a link when the user asks to save it.

## Errors

Rejections are `HinoterError` instances with a `code`: `INVALID_ARCHIVE`, `SIZE_LIMIT`, `NO_PAGES`, `UNSUPPORTED_INFINITE`, `UNSUPPORTED_EXPORT`, `CANVAS_UNAVAILABLE`, and `ENCODE_FAILED`. Argument mistakes throw `TypeError` or `RangeError`.

## Limits

- Reads ZIP archives up to 512 MB with 128 MB per entry and 64 MB of page metadata.
- Unpacks on demand and keeps archive reads bounded.
- PDF backgrounds and searchable PDF text need pdf.js loaded before import.
- Writing notes back to `.hinote` is handled by the [hinote-files skill](../skills/hinote-files/SKILL.md), not this SDK.

## Repository viewers

[hinote-viewer.html](../web/hinote-viewer.html) and [infinite-viewer.html](../web/infinite-viewer.html) load `../hinoter.js` and contain only interface code. Diff or extend the SDK once; both viewers inherit the change.
