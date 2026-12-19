const assert = require('node:assert/strict');
const { gzipSync } = require('node:zlib');
const test = require('node:test');
const Hinoter = require('../hinoter.js');

function crc32(bytes) {
  let table = crc32.table;
  if (!table) {
    table = crc32.table = new Int32Array(256);
    for (let n = 0; n < 256; n++) {
      let c = n;
      for (let k = 0; k < 8; k++) c = c & 1 ? 0xEDB88320 ^ (c >>> 1) : c >>> 1;
      table[n] = c;
    }
  }
  let crc = -1;
  for (const byte of bytes) crc = (crc >>> 8) ^ table[(crc ^ byte) & 0xFF];
  return (crc ^ -1) >>> 0;
}

function zip(entries) {
  const encoder = new TextEncoder();
  const u16 = value => { const b = new Uint8Array(2); new DataView(b.buffer).setUint16(0, value, true); return b; };
  const u32 = value => { const b = new Uint8Array(4); new DataView(b.buffer).setUint32(0, value, true); return b; };
  const parts = [], central = [];
  let offset = 0;
  for (const [name, data] of Object.entries(entries)) {
    const key = encoder.encode(name), crc = crc32(data);
    const local = Buffer.concat([u32(0x04034b50), u16(20), u16(0x800), u16(0), u16(0), u16(0),
      u32(crc), u32(data.length), u32(data.length), u16(key.length), u16(0), key, data]);
    central.push(Buffer.concat([u32(0x02014b50), u16(20), u16(20), u16(0x800), u16(0), u16(0), u16(0),
      u32(crc), u32(data.length), u32(data.length), u16(key.length), u16(0), u16(0), u16(0), u16(0), u32(0), u32(offset), key]));
    parts.push(local);
    offset += local.length;
  }
  const directory = Buffer.concat(central);
  parts.push(directory, Buffer.concat([u32(0x06054b50), u16(0), u16(0), u16(central.length), u16(central.length),
    u32(directory.length), u32(offset), u16(0)]));
  return new Uint8Array(Buffer.concat(parts));
}

function pencilengineBinary(distance, strokes) {
  // distance = bytes from a style record to its point table:
  // 60 (hinote_1.0.5), 52 (1.0.6 style + 16-byte layer UUID), 76 (1.0.7 extension).
  const header = Buffer.alloc(128);
  header.write('PENCILENGINE', 0, 'ascii');
  header.writeUInt32BE(strokes.length, 112);
  const chunks = [header];
  const u32 = v => { const b = Buffer.alloc(4); b.writeUInt32BE(v); return b; };
  const f32 = v => { const b = Buffer.alloc(4); b.writeFloatBE(v); return b; };
  for (const line of strokes) {
    if (distance === 60) {
      chunks.push(f32(line.length), u32(0x01000000), u32(0xFFFFFFFF), u32(1), u32(0),
        f32(0), f32(0), f32(0), f32(1), f32(1), f32(4), Buffer.alloc(16));
    } else {
      chunks.push(Buffer.alloc(16, 0xab), u32(1), u32(0xFFFFFFFF),
        f32(.9686), f32(.349), f32(.0392), f32(1), f32(1), f32(4), Buffer.alloc(16), f32(1));
      if (distance === 76) chunks.push(Buffer.alloc(24, line === strokes[0] ? 1 : 0));
    }
    chunks.push(u32(0), u32(line.length), u32(36), u32(0));
    for (const [x, y] of line) {
      chunks.push(u32(0), f32(x), f32(y), u32(0), f32(0.5), Buffer.alloc(16));
    }
  }
  return new Uint8Array(Buffer.concat(chunks));
}

function storedZipNames(bytes) {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const names = [];
  let at = 0;
  while (at + 30 <= bytes.length && view.getUint32(at, true) === 0x04034b50) {
    const size = view.getUint32(at + 18, true), nameLength = view.getUint16(at + 26, true), extra = view.getUint16(at + 28, true);
    names.push(new TextDecoder().decode(bytes.subarray(at + 30, at + 30 + nameLength)));
    at += 30 + nameLength + extra + size;
  }
  return names;
}

const page = (number, elements = []) => gzipSync(Buffer.from(JSON.stringify({
  customNotePageContent: { pageNumber: number, pageRatio: .706, pageOrientation: 0, pageElement: elements },
  keep: true,
})));

function note(entries = {}) {
  return zip({
    'noteid.jhinote': gzipSync(Buffer.from(JSON.stringify({ customNoteContent: { noteTitle: 'Synthetic', extendFields: 'hinote_1.0.6', data1: '{}' } }))),
    'pages/b.jhinote': page(2, [{ elementType: 0, positionX: .1, positionY: .2, html: '<font color="#FF112233"><hw_font size="1.2">Second</hw_font></font>' }]),
    'pages/a.jhinote': gzipSync(Buffer.from(JSON.stringify({ customNotePageContent: { pageNumber: 1, pageRatio: .706, pageElement: [], data1: '{}' } }))),
    ...entries,
  });
}

test('all three PENCILENGINE style layouts decode handwriting', async () => {
  for (const distance of [60, 52, 76]) {
    const bin = pencilengineBinary(distance, [
      [[10, 20], [30, 40]],
      [[50, 60], [70, 80]],
    ]);
    const archive = zip({
      'noteid.jhinote': gzipSync(Buffer.from(JSON.stringify({
        customNoteContent: { noteTitle: 'Strokes', extendFields: distance === 76 ? 'hinote_1.0.7' : 'hinote_1.0.6', data1: '{}' },
      }))),
      'pages/a.jhinote': gzipSync(Buffer.from(JSON.stringify({
        customNotePageContent: {
          pageNumber: 1, pageRatio: .706, pageElement: [],
          attachment: [{ filePath: '/data/user/0/com.huawei.hinote/files/strokes.bin' }],
        },
      }))),
      'files/strokes.bin': bin,
    });
    const result = await Hinoter.importNote(archive, { name: 'strokes.hinote' });
    assert.equal(result.pages[0].strokes.length, 2, `layout distance ${distance}`);
    assert.deepEqual(result.pages[0].strokes[0].points, [[10, 20], [30, 40]]);
    assert.equal(result.pages[0].strokes[0].baseWidth, 4);
    assert.equal(result.pages[0].strokes[0].layer, distance === 60 ? '0' : 'ab'.repeat(16));
    assert.deepEqual(result.pages[0].strokes[0].color, distance === 60 ? [0, 0, 0] : [10, 89, 247]);
  }
});

test('importNote sorts pages, keeps blank pages and decodes text', async () => {
  const phases = [];
  const result = await Hinoter.importNote(note(), { name: 'sample.hinote', onProgress: event => phases.push(event.phase) });
  assert.equal(result.kind, 'paged');
  assert.equal(result.title, 'Synthetic');
  assert.equal(result.name, 'sample');
  assert.deepEqual(result.pages.map(p => p.number), [1, 2]);
  assert.equal(result.pages[0].strokes.length, 0);
  assert.equal(result.pages[1].texts[0].lines[0].text, 'Second');
  assert.ok(phases.includes('complete'));
});

test('pageToSvg and SVG export produce one member per selected page', async () => {
  const result = await Hinoter.importNote(note());
  const svg = Hinoter.pageToSvg(result, 1);
  assert.match(svg, /<svg[^>]+viewBox="0 0 1000 /);
  assert.match(svg, />Second</);
  const exported = await Hinoter.exportNote(result, { format: 'svg', name: 'out.svg' });
  assert.equal(exported.filename, 'out.zip');
  const names = storedZipNames(new Uint8Array(await exported.blob.arrayBuffer()));
  assert.deepEqual(names, ['page-1.svg', 'page-2.svg']);
  const second = await Hinoter.exportNote(result, { format: 'svg', pageIndices: [1], name: 'part' });
  assert.deepEqual(storedZipNames(new Uint8Array(await second.blob.arrayBuffer())), ['page-2.svg']);
});

test('PDF export keeps every page and rejects bad selection', async () => {
  const blank = zip({
    'noteid.jhinote': gzipSync(Buffer.from(JSON.stringify({ customNoteContent: { noteTitle: 'Blank', data1: '{}' } }))),
    'pages/a.jhinote': gzipSync(Buffer.from(JSON.stringify({ customNotePageContent: { pageNumber: 1, pageRatio: .706, pageElement: [] } }))),
    'pages/b.jhinote': gzipSync(Buffer.from(JSON.stringify({ customNotePageContent: { pageNumber: 2, pageRatio: .706, pageElement: [] } }))),
  });
  const result = await Hinoter.importNote(blank);
  const exported = await Hinoter.exportNote(result, { format: 'pdf', name: 'out' });
  assert.equal(exported.filename, 'out.pdf');
  assert.equal(new TextDecoder().decode(new Uint8Array(await exported.blob.slice(0, 8).arrayBuffer())), '%PDF-1.7');
  const text = new TextDecoder().decode(await exported.blob.arrayBuffer());
  assert.match(text, /\/Count 2/);
  await assert.rejects(Hinoter.exportNote(result, { format: 'pdf', pageIndices: [] }), RangeError);
  await assert.rejects(Hinoter.exportNote(result, { format: 'pdf', pageIndices: [9] }), RangeError);
  await assert.rejects(Hinoter.exportNote(result, { format: 'gif' }), TypeError);
});

function inkPage() {
  const pen = { penType: 1, baseWidth: 10, color: [12, 34, 56], opacity: 1, layerIndex: 0,
    points: [[10, 50], [110, 50], [111, 50], [160, 50]], pressures: [.5, .5, .5, .5] };
  const strokes = [pen,
    { ...pen, points: [[30, 20], [30, 20]], pressures: [.5, .5] },
    { ...pen, points: [[10, 90], [90, 90], [170, 90]], pressures: [.2, .9, .4], opacity: .4 },
    { ...pen, penType: 5, points: [[10, 70], [140, 70]], pressures: [.01, .9], opacity: .35 },
    { ...pen, layerIndex: 1, color: [255, 0, 0] },
    { ...pen, points: [[NaN, 20]] },
  ];
  return { kind: 'paged', name: 'ink', pages: [{ width: 180, height: 120, strokes, images: [], texts: [],
    background: [255, 255, 255], layers: [{ visible: true }, { visible: false }] }] };
}

test('Bézier SVG respects pressure, pen order, dots, short intervals and hidden layers', async () => {
  const model = inkPage();
  const options = { outlineMode: 'bezier' };
  const svg = Hinoter.pageToSvg(model, 0, options);
  assert.match(svg, /<circle cx="30" cy="20" r="2"/);
  assert.match(svg, /stroke-opacity="0.35" stroke-width="8"/);
  assert.match(svg, /<g [^>]* opacity="0.4"><path [^>]*\/><path /);
  assert.ok(svg.indexOf('opacity="0.4"') < svg.indexOf('stroke-opacity="1"'));
  assert.match(svg, /C110\.33 50 110\.67 50 111 50/);
  assert.doesNotMatch(svg, /NaN|Infinity|#ff0000/);
  const { blob } = await Hinoter.exportNote(model, { format: 'svg', ...options });
  assert.ok((await blob.text()).includes(svg));
  assert.equal(Hinoter.pageToSvg(model), Hinoter.pageToSvg(model, 0, { outlineMode: 'compact' }));
  assert.throws(() => Hinoter.pageToSvg(model, 0, { outlineMode: 'unknown' }), TypeError);
});

test('PDF references resolve to byte offsets and transparent Bézier runs share one group', async () => {
  for (const outlineMode of ['compact', 'bezier', 'classic']) {
    const { blob } = await Hinoter.exportNote(inkPage(), { format: 'pdf', outlineMode });
    const bytes = Buffer.from(await blob.arrayBuffer());
    const pdf = bytes.toString('latin1');
    const xref = Number(pdf.match(/startxref\n(\d+)/)[1]);
    const lines = pdf.slice(xref).split('\n');
    assert.equal(lines[0], 'xref');
    const count = Number(lines[1].split(' ')[1]);
    for (let id = 1; id < count; id++) {
      const offset = Number(lines[id + 2].slice(0, 10));
      assert.ok(pdf.startsWith(id + ' 0 obj\n', offset));
    }
    assert.ok(pdf.includes('/Metadata 4 0 R') && pdf.includes('/Info 3 0 R'));
    assert.equal(pdf.includes('/FlateDecode'), outlineMode !== 'classic');
    if (outlineMode !== 'bezier') continue;
    assert.ok(pdf.includes('/S /Transparency /I true'));
    const streams = [...pdf.matchAll(/<< \/Length (\d+)([^\n]*)>>\nstream\n/g)].map(match => {
      const start = match.index + match[0].length;
      const chunk = bytes.subarray(start, start + Number(match[1]));
      assert.ok(pdf.startsWith('\nendstream', start + chunk.length));
      return (match[2].includes('/FlateDecode') ? require('node:zlib').inflateSync(chunk) : chunk).toString();
    });
    assert.equal(streams.length, 2);
    assert.ok(streams[0].includes(' c\n') && streams[1].includes('/Ink0 Do'));
    assert.ok(streams[1].includes('30 100 m 30 100 l S'));
  }
});

test('infinite notes are detected and limited to PNG export', async () => {
  const block = new Uint8Array(52);
  block.set(new TextEncoder().encode('PENKITINFENG'));
  new DataView(block.buffer).setUint32(12, 1);
  const result = await Hinoter.importNote(note({ 'files/bsd_1_-2_x': block }));
  assert.equal(result.kind, 'infinite');
  assert.equal(result.blocks.length, 1);
  await assert.rejects(Hinoter.exportNote(result, { format: 'pdf' }), error => error.code === 'UNSUPPORTED_EXPORT');
});

test('damaged or unsupported archives fail with a typed error', async () => {
  await assert.rejects(Hinoter.importNote(new Uint8Array(16)), error => error instanceof Hinoter.HinoterError && error.code === 'INVALID_ARCHIVE');
  await assert.rejects(Hinoter.importNote(zip({ 'x.txt': new TextEncoder().encode('none') })), error => error.code === 'NO_PAGES');
  await assert.rejects(Hinoter.importNote('not a file'), TypeError);
});
