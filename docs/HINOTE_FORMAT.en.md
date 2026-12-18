# Huawei Hinote (.hinote) format notes and vector export

[中文](HINOTE_FORMAT.md) | English | [日本語](HINOTE_FORMAT.jp.md)

## Overview

Hinote is the private note format of the Huawei Notes app, stored with the `.hinote` extension. This document records the reverse-engineering results and the rendering approach used by the vector exporter `hinote_vector_export.py`.

---

## Container layout

A `.hinote` file is a standard ZIP archive containing:

### Root

- `{noteId}.jhinote` — note metadata (GZIP + JSON) with title, creation time, background, and more. `customNoteContent.extendFields` records the data version (for example `hinote_1.0.4`, `hinote_1.0.5`, `hinote_1.0.6`); use this field to tell revisions apart. From 1.0.6, `data1` also carries layer definitions. See [Layers (hinote_1.0.6)](#layers-hinote_106).
- `custom_md.jhinote` — file hash records.

### `files/`

- `*.bin` — stroke data in PENCILENGINE format.
- `*.jpg` / `*.png` — embedded images.
- `*_outline.json` — outline and table-of-contents data.

### `pages/`

- `{uuid}.jhinote` — per-page data (GZIP + JSON) with every element and attachment reference on that page.

---

## `pageElement` types

Each page keeps a `pageElement` array sorted by `positionZ`. Supported types:

| elementType | Meaning | Source |
|-------------|---------|--------|
| 0 | Text box | `html` field (custom XML) |
| 1 | Image | `filePath` → `files/*.jpg` / `*.png` |
| other | Unknown, not supported | — |

### Text box (elementType=0)

Structure of the `html` field:

```xml
<note><element type="TEXT">
  <font color="#ARGB"><hw_font size="1.15">Text</hw_font></font><br>
  <font color="#ARGB"><hw_font size="1.15">More text</hw_font></font>
</element></note>
```

- `color` is an ARGB hex string (for example `#ff000000` is opaque black).
- `hw_font size` is the font size in device units. Multiply by `scale` and `sourceDpi` to get page pixels.
- Text is HTML entity encoded (`&#x...;`).
- `sourceDpi` (for example 400) comes from `data1`.
- `positionX/Y` are page fractions (0 to 1); multiply by page width and height for absolute coordinates.
- `width/height` are fractions as well.
- `scale` is the device DPI scale factor.

---

## Stroke format (PENCILENGINE)

### File header (76 bytes)

```
offset  0: "PENCILENGINE" (12 bytes)
offset 12: 0x0000004C = 76 (header size)
offset 16: 0x00010001 (version and flags)
offset 24: 0x00000001
offset 76: first style record
```

### Stroke data chain

Every stroke contains the following parts.

#### 1. Style record (60 bytes)

> From `hinote_1.0.6` this record is **52 bytes** and is preceded by a 16-byte layer UUID, which shifts every field. The two layouts are compared in [Layers (hinote_1.0.6)](#layers-hinote_106).

| Offset | Size | Field | Notes |
|--------|------|-------|-------|
| 0 | 4B float | pointCount | Mirrors the count in the point table |
| 4 | 4B | uint[1] | Flags, usually 0x01000000 |
| 8 | 4B uint | color_sentinel | 0 or 0xFFFFFFFF means black; otherwise a direct ARGB color |
| 12 | 4B uint | **pen_type** | 1 pen, 2 pencil, 3 brush, 5 highlighter |
| 16 | 4B | reserved | |
| 20 | 4B float | **R** | Float color component. Type 5 stores BGR order. |
| 24 | 4B float | **G** | |
| 28 | 4B float | **B** | |
| 32 | 4B float | **softness** | Opacity or softness: highlighter 0.8, brush 0.2 |
| 36 | 4B float | unknown | Usually equals softness |
| 40 | 4B float | **base_width** | Base stroke width: pen 2 to 6, highlighter 20 to 24 |
| 44-56 | 12B | reserved | All zero |

**Color rules**

- `color_sentinel` neither 0 nor 0xFFFFFFFF: read it as ARGB directly.
- `color_sentinel` 0 or 0xFFFFFFFF: use the float RGB components.
- Type 5 highlighters store the float components as **BGR**.

**Pen type rules**

- Type 1 and 2 are opaque (opacity 1.0).
- Type 3 (brush) takes opacity from softness.
- Type 5 (highlighter) takes opacity from softness.

**Channel order differs by version**

- Newer style records carry `0x01000000` or `0x01010000` at offset 4, and float colors are stored as **RGB** for pen, pencil, and brush.
- Older files (for example pages 9 to 12 of `1.hinote`) carry a random value at offset 4 and store float colors as **BGR**. Reading them as RGB swaps red and blue. Decide the order from the flag at offset 4.
- Type 5 highlighters store **BGR** in every observed version, so red and blue always need swapping for them.

#### 2. Point table header (16 bytes)

| Offset | Size | Field |
|--------|------|-------|
| 0 | 4B | **prefix**: 0 normal stroke, 2 special stroke (highlighter and similar) |
| 4 | 4B | **count**: number of samples, 2 to 16384 |
| 8 | 4B | **stride**: always 36 |
| 12 | 4B | reserved: always 0 |

#### 3. Point data (count × 36 bytes)

| Offset | Field |
|--------|-------|
| 0 | reserved |
| 4 | **X coordinate** (big-endian float) |
| 8 | **Y coordinate** (big-endian float) |
| 12 | reserved |
| 16 | **pressure** (0 to 1) |
| 20 | unknown (highlighter 2.3) |
| 24 | unknown (highlighter 10.0) |
| 28 | unknown (always 0.2; not a width) |
| 32 | unknown |

#### 4. Index and padding (108 bytes)

Each point table is followed by roughly 108 bytes of index and padding data.

### Append-only storage (measured on hinote_1.0.5)

Comparing the same note before (`hinote_1.0.4`) and after (`hinote_1.0.5`) an upgrade shows:

- Stroke bins are **append-only**. When a page is edited, existing bytes stay untouched, including old style records and point tables, and new strokes are appended as separate segments. The data length at header offset 96 and the point table total grow accordingly. One bin can hold segments from several editing sessions.
- The upgrade does not reorder existing data. In the compared sample, 24 unedited pages had byte-identical bins, and the edited page kept a byte-identical prefix.
- `prefix` point tables were all 0 in the old sample. The new sample contains `prefix=2` highlighter segments of two points each, and old and new segments coexist in one file.
- The file-level index header right after the style record tracks data length and point table total: `0x0F06B8` (984760) with 703 tables became `0x1E50BC` (1986748) with 1522 tables.
- Page metadata references can be rewritten by the upgrade: the edited page's `attachment.filePath` points at the new bin and the old bin is removed from the container. New pages use a `/data/user/0/...` path style where old pages use `/data/data/...`, their `data1` may lack `book_mark`, and `data5` thumbnails may be empty. Parsers should not depend on these differences.
- Consequence: the existing scan-and-verify strategy handles append-only storage without splitting by session, and nothing is drawn twice because segments do not overlap.

### Parsing strategy

Scan and verify byte by byte instead of following the chain:

1. At every 4-byte boundary, look for the pattern `[prefix, count, 36, 0]`.
2. Accept `prefix` 0 or 2.
3. Check the style record: `pen_type` in 1, 2, 3, 5 and `base_width` in (0, 100].
4. Require at least one sample with valid coordinates.
5. Skip `16 + count × 36` bytes and continue scanning.

---

## Layers (hinote_1.0.6)

Huawei Notes introduced page layers in `hinote_1.0.6` (`customNoteContent.extendFields`). Layer definitions are **double-encoded JSON strings**: the outer field is itself a string that must be decoded a second time. Which layer a stroke belongs to is recorded in the stroke's own style record.

### Note-level layer definitions (`{noteId}.jhinote`)

After decoding `customNoteContent.data1`:

| Field | Meaning |
|-------|---------|
| `canvasLayerList` | JSON string that decodes to the layer array |
| `layerOrderedInfo` | JSON string that decodes to an array of `layerId` strings in paint order |
| `activeLayerId` | Currently selected layer |

One layer object:

```json
{"id":"96a0201cf65f4f958c731249db4729ee","noteId":"d444f48f726b4e909956db4483945986",
 "layerId":"297ea0829a4a4f10801e2fd0bc3f8abd","name":"Layer 1","visibleStatus":1,"lockStatus":0,
 "createdTime":1790298908177,"modifiedTime":1790298908177,"isDelete":0,"deleteTime":0,
 "cloudSync":1,"data1":"","data2":"","data3":"","data4":"","data5":""}
```

- `layerId` is 32 lowercase hex characters without hyphens.
- The built-in default layer uses the string `"0"`, which appears as 16 zero bytes in stroke files.
- `visibleStatus`: 1 visible, 0 hidden. `lockStatus`: 0 unlocked. Skip layers whose `isDelete` is non-zero.

### Page-level bindings (`pages/{uuid}.jhinote`)

After decoding `customNotePageContent.data1`:

| Field | Meaning |
|-------|---------|
| `bindLayerInfos` | JSON string that decodes to this page's layer array, with the same fields as above |
| `bindLayerIds` | JSON string that decodes to an array of `layerId` values |

`bindLayerIds` is authoritative for the page. When it is missing, fall back to the note-level definition. In 1.0.6, page `data1` also gained `localData1` and `note_time`; neither relates to layers.

### Stroke ownership: the 16-byte layer UUID before the style record

In 1.0.6 each stroke gains 16 bytes **before** its style record holding the raw bytes of the owning layer's `layerId`:

```
[layer UUID 16B][style record 52B][prefix, count, 36, 0 (16B)][count × 36B samples][index and padding 108B]
```

- 16 zero bytes means the default layer `"0"`. Otherwise the lowercase hex expansion of the bytes is the `layerId`.
- The style record also shrinks from 60 to 52 bytes, so every field moves:

| Offset | 1.0.4 / 1.0.5 (60B) | 1.0.6 (52B) |
|--------|---------------------|-------------|
| +0 | float pointCount (mirror) | uint32 **pen_type** (1, 2, 3, 5) |
| +4 | uint32 flags (channel order) | uint32 color sentinel (0 means use float components) |
| +8 | uint32 color sentinel | float **B** |
| +12 | uint32 **pen_type** | float **G** |
| +16 | reserved | float **R** |
| +20 | float **R** | float **softness** |
| +24 | float **G** | float (equal to softness) |
| +28 | float **B** | float **base_width** |
| +32 | float **softness** | reserved 16B |
| +36 | float (equal to softness) | — |
| +40 | float **base_width** | — |
| +44 | reserved 12B | — |
| +48 | — | float (observed as 1.0; meaning unknown) |

### Telling the layouts apart

Both layouts share the `[prefix, count, 36, 0]` point table header, so scanning point tables alone cannot distinguish them. The uint32 at file header offset **112** records the exact number of point tables in the file and serves as the discriminator:

1. Scan every point table candidate: header shape plus samples that are all finite and not collapsed onto a single point.
2. Validate each candidate as a 60-byte and as a 52-byte layout: `pen_type` in 1, 2, 3, 5 and `0 < base_width ≤ 100`.
3. Pick the layout whose valid stroke count equals the header count. If both match, or the count is untrustworthy, pick the layout with more valid strokes; ties keep the old layout.

The measured result is unambiguous. Across the 56 stroke files under `sample/`, the 60-byte layout decoded **every** scanned point table into a valid style, while the 52-byte layout matched at most one. Multi-layer samples invert this: the 60-byte layout matched 0 and the 52-byte layout matched 16, equal to the scanned table count and consistent with the header count of 16.

> The header count is occasionally a little higher than the decodable stroke count: 46 of the 56 old files show this gap, for example header 721 with 719 decodable. Those point tables are degenerate and both parsers skip them, so "valid strokes equal header count" does not always hit. When it does not, fall back to the layout with more valid strokes, which still puts old files on the 60-byte layout.

### Paint order and rendering

- Index 0 of `layerOrderedInfo` / `bindLayerIds` is the layer painted **first**, meaning the bottom one; higher indexes sit above. See [Layer paint order (confirmed)](#layer-paint-order-confirmed).
- Within a layer, highlighters still paint below opaque strokes.
- Images and text boxes (`pageElement`) are empty in samples that carry layer data and absent from old samples, so they stay unlayered and paint beneath every stroke layer.
- Command line: `--split-layers` writes one SVG per layer into `svg/layers/`; `--hide-layer` and `--only-layer` select layers by name or id; `--all-layers` includes hidden layers. The web viewer offers matching layer checkboxes.

### Float color channel order (confirmed)

In 1.0.4 and 1.0.5 the flag at style record offset +4 separates RGB from BGR. In 1.0.6 that slot holds the color sentinel, so the flag is gone. The sample `多图层测试_202610012341_5867.hinote`, which contains colored handwriting, settles it: **1.0.6 still stores BGR**, same as older versions.

The sample has the characters for red, green, and blue written in three colors on a dot-grid page, and the note's own thumbnail is the reference:

| Three stored floats | Read as BGR | Read as RGB | Strokes | y range on page | Character in thumbnail |
|---------------------|-------------|-------------|---------|-----------------|-----------------------|
| (0.149, 0.251, 0.910) | (232, 64, 38) red | (38, 64, 232) blue (wrong) | 4 | 176-234 | red (top) |
| (0.808, 0.992, 0.894) | (228, 253, 206) light green | (206, 253, 228) light cyan | 7 | 261-312 | green (middle) |
| (0.890, 0.694, 0.275) | (70, 177, 227) sky blue | (227, 177, 70) orange (wrong) | 13 | 332-420 | blue (bottom) |

Only the BGR reading puts red at the top and blue at the bottom, matching the thumbnail; the RGB reading gives blue, light green, and orange, which contradicts it. Type 5 highlighters are BGR in every version, so 1.0.6 can be handled as BGR throughout.

### Layer paint order (confirmed)

Index 0 of `layerOrderedInfo` / `bindLayerIds` is the **bottom** layer and paints first; higher indexes paint above.

The evidence is `多图层测试_202610012345_08610.hinote`: the user selected "Layer 1" and scribbled red over the blue character, and `activeLayerId` switched to `297ea0829a4a4f10801e2fd0bc3f8abd`. The data agrees on every point:

- The blue character sits on the default layer at `layerOrderedInfo` index **0** (x 514-615, y 332-420).
- The red scribble sits on "Layer 1" at index **1** and the stroke file records it under that layer (one stroke, width 4.0, x 491-611, y 333-436). The two overlap substantially.

Zooming into the note's own thumbnail shows red covering blue everywhere the strokes cross, with blue fully hidden in the overlap:

```
red   (Layer 1, index 1)  <- painted above
blue  (default layer, index 0) <- painted below
```

If index 0 were the top layer, Layer 1 would sit beneath the blue character, contradicting the thumbnail. Paint order is therefore the natural order of `layerOrderedInfo`, and both the Python and web implementations follow it.

### Verified and open

All three multi-layer samples export pixel-identical to the thumbnails Huawei Notes generates: three handwritten lines, the dot grid, the small mark right of "layer 2", the red, green, and blue handwriting, and the red scribble covering the blue character across layers in the third sample all match in position, color, and occlusion.

Points still to recheck with more samples:

- The float at +48 in the 1.0.6 style record (observed as 1.0) and the meaning of the 16 reserved bytes at +32 to +47.
- Whether text boxes and images can belong to a layer. The current samples cannot decide it.
- `lockStatus` is read but does not influence export. `visibleStatus` does.

---

## hinote_1.0.7 (style record extension)

`hinote_1.0.7` (`customNoteContent.extendFields`) keeps the 1.0.6 fields but inserts a **24-byte extension area** between the style record and the point table:

```
[layer UUID 16B][style record 52B][extension 24B][prefix, count, 36, 0 (16B)][count × 36B samples]
```

- The style record now starts **76 bytes** before the point table instead of 52; its internal field offsets (`pen_type` +0, color sentinel +4, float colors +8, `softness` +20, `base_width` +28) are unchanged from 1.0.6.
- Float colors remain **BGR**. In `考点.hinote`, strokes storing `(0.9686, 0.349, 0.0392)` appear blue in Huawei's own thumbnail, matching BGR `(10, 89, 247)`; RGB would be orange.
- The extension is usually all zero, but a few strokes in each of the five inspected binaries carry non-zero values, so an all-zero check is not a valid hard requirement.
- Layout detection still uses the point-table count at header offset 112: in 1.0.7 files the 60- and 52-byte layouts decode zero strokes, while the 76-byte layout matches the header count.
- Both the Python exporter and the web viewer now recognize this layout.

---

## Page layout

### Page size

```
pageRatio (for example 0.70695555)  always the short side divided by the long side, regardless of orientation
pageOrientation: 0 portrait, 1 landscape

Stroke coordinates are always 1000 wide; pageOrientation only changes the height:
  portrait  (orientation=0): width = 1000, height = 1000 / pageRatio (for example 1414.516)
  landscape (orientation=1): width = 1000, height = 1000 × pageRatio (for example 706.956)
```

> Stroke x coordinates fall in [0, 1000] on every page, so the horizontal width is fixed at 1000.
> If a landscape page used width = 1000/pageRatio, the strokes would fill only
> 1000/1414, about 70 percent of the page width, leaving a line that should span the page at two thirds.
> The measured `sample/2.hinote` (four pages with `pageOrientation=1`) has a 1080×763 thumbnail (1.4155),
> consistent with width=1000 and height=1000×0.70695555=706.956 (1.4145), and the strokes fill the width.

### Background color

```
pageColor (for example -1 is white, -1302 is warm white #FFFAEA)
Derive channels: ((value & 0xFFFFFFFF) >> 16 & 0xFF), (>> 8), (& 0xFF)
```

### Background templates (`background` field)

The page metadata `background` field selects a built-in Huawei Notes template. Values and meanings were measured on `页面样例.hinote`:

| background | Type | Spacing (page units) | Origin |
|-----------|------|----------------------|--------|
| `base1` | Blank | — | — |
| `base2` | Medium grid | 101 | (102, 101) |
| `base3` | Small grid | 58.3 | (62, 59) |
| `base4` | Wide rules | 75, horizontal only | y=71 |
| `base5` | Narrow rules | 47, horizontal only | y=47 |
| `base6` | Dot grid | 33 | (18, 17) |

- Grid lines and dots use the light blue `#E4E4FF`, sampled as RGB(228, 228, 255) from the thumbnail, with line width 0.8 and dot side 2.6.
- Spacing and origin were confirmed from thumbnail brightness profiles (local minima) and from user strokes drawn on grid intersections and lines.
- Rendering: SVG uses `<line>` and `<circle>`; PDF strokes lines with `m`, `l`, and `S` and fills small squares with `re f` instead of dots, because readers such as MuPDF do not support the PDF `arc` operator. The grid paints after the background color and before images, text, and strokes.

### Embedded images

Image elements use fractional coordinates (`positionX/Y × width/height`) and support rotation (`angle`). PNG images with transparency are split into RGB data plus a `/SMask` in PDF output.

### Imported page backgrounds (PDF or image)

Huawei Notes can use an external PDF or image as a full-page background (`bkgAttachmentId` plus `bkgAttachmentIndex`), with handwriting on top.

- **Mapping** lives in `customNoteContent.attachment[]` of the root `{noteId}.jhinote`: each entry is `{ id, filePath }`, where `id` matches the page's `bkgAttachmentId` and the `filePath` basename points at `files/*_pdf` or `files/*_image`.
- **PDF backgrounds (`*_pdf`)** are complete PDF documents. Render the page at `bkgAttachmentIndex` to a JPEG with a PDF renderer (PyMuPDF or fitz in Python, pdf.js on the web) and use that as the background. Do **not** extract JPEG XObjects from the PDF; those are usually thumbnails or small embedded images rather than a full page render.
- **Image backgrounds (`*_image`)** are already JPEG (`FFD8FF`) or PNG files and can be used directly.
- **Rendering**: insert the background as a full-page `ImageElement(x=0, y=0, w=pageW, h=pageH)` at the front of the image list, so the order is page color, background image, no grid, images and text, strokes.
- Measured samples: `pdf 示例.hinote` with two pages and one 2398×3172 or 3514 JPEG each, and `图像示例.hinote` with one background page plus 41 strokes.

---

## Rendering approach

### Stroke rendering

```
For each stroke:
1. Compute the tangent at every sample from neighboring points.
2. Compute normals and offset the left and right outlines.
3. Assemble a closed path:
   left[0] to left[n-1]
   then a 16-step half circle end cap from left[n-1] to right[n-1], bulging forward
   then right[n-1] back to right[0]
   then a 16-step half circle start cap from right[0] to left[0], bulging backward
4. When n > 4, taper both ends by r × 0.12 to form the stroke tip.
```

**Key parameters**

- End cap steps: 16, balancing accuracy and size.
- Stroke width: `pressure × base_width × 0.8`.
- Cap direction: subtract the angle so the cap bulges outward.
- Taper threshold: only when n > 4 and only at the first and last point.

### PDF transparency

Use `/ExtGState` with `/CA` for stroke alpha and `/ca` for fill alpha, applied through `/GS{opacity} gs`.

### PDF text boxes (embedded CJK font subsets)

SVG renders Unicode text directly, but the from-scratch PDF writer has no built-in CJK font. The approach:

1. **Font choice**: scan system directories for `C:/Windows/Fonts/simhei.ttf`, `msyh.ttc`, `/System/Library/Fonts/PingFang.ttc`, `/usr/share/fonts/.../NotoSansCJK-Regular.ttc`, and similar. Subsetting depends on `fonttools`, installed on demand.
2. **Subsetting**: keep only the characters that appear in the text with `fontTools.subset.Subsetter` and write an `Identity-H` Type0/CIDFontType2 font. Use `head.xMin/yMin/xMax/yMax` per glyph for `FontBBox`, scale `Ascent/Descent/CapHeight` to 1000 units, and convert `hmtx` advances into a `W` width array with `DW 1000`.
3. **upem normalization**: after subsetting, call `fontTools.ttLib.scaleUpem.scale_upem(font, 1000)` so fonts such as SimHei (upem 256) match the 1000-unit convention. Without it, some readers scale glyphs by about 3.9 and produce jagged edges.
4. **ToUnicode CMap**: also write a `/ToUnicode` stream (CMapType 2, `beginbfchar` mapping GIDs back to Unicode code points, at most 100 per block) so readers can copy and search text.
5. **Line layout**: baseline of line i is `y = te.y + fs × (1 + 1.2×i)`, and PDF Y is `page.height − y`. Content stream: `/F1 fs Tf  1 0 0 1 x pdf_y Tm  <gid_hex> Tj`.
6. **Layer order**: emit the `BT...ET` block after images and before strokes, matching SVG.
