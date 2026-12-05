const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const viewer = readFileSync(join(__dirname, '../web/hinote-viewer.html'), 'utf8');
const lines = viewer.split(/\r?\n/);
const mainScript = viewer.slice(viewer.lastIndexOf('<script>') + 8, viewer.lastIndexOf('</script>'));
new vm.Script(mainScript);

function section(start, end) {
  const first = lines.findIndex(line => line.startsWith(start));
  const last = lines.findIndex((line, i) => i > first && line.startsWith(end));
  assert.ok(first >= 0 && last > first);
  return lines.slice(first, last).join('\n');
}

function localizedContext(languages, globals = {}) {
  const ctx = vm.createContext({ navigator: { languages, language: languages[0] }, ...globals });
  vm.runInContext(section('const viewerMessages', 'function applyViewerLocale'), ctx);
  return ctx;
}

function harness(overrides) {
  const nodes = { ppiInput: { value: '300' }, sizeSelect: { value: 'a4' } };
  const notices = [];
  const ctx = localizedContext(["zh-CN"], {
    $: id => nodes[id] ??= { style: {} },
    setProgress: async () => {},
    setTimeout: () => {},
    clearTimeout() {},
    notice: message => notices.push(message),
    console: { error() {} },
    ...overrides,
  });
  return { ctx, nodes, notices };
}

test('the file loader retains text-only and blank pages in page order', async () => {
  const page = { pageNumber: 1, pageElement: [{
    elementType: 0,
    html: '<font color="#FF112233"><hw_font size="1.2">Text only</hw_font></font>',
  }] };
  const data = new TextEncoder().encode(JSON.stringify({ customNotePageContent: page }));
  const { ctx, notices } = harness({
    TextDecoder,
    loadingFile: false, exporting: false, progressTimer: undefined,
    pending: new Set(), setFindOpen() {},
    readZip: () => ({
      'blank.jhinote': { fullName: 'pages/blank.jhinote', raw: new TextEncoder().encode('{"pageNumber":2}'), method: 0 },
      'p.jhinote': { fullName: 'pages/p.jhinote', raw: data, method: 0 },
    }),
    gunzip: async bytes => bytes,
    BACKGROUND_GRIDS: {},
    resolvePageLayers: () => [], pageColor: () => 0,
    renderReader() {}, document: { body: { classList: { add() {} } } },
  });
  vm.runInContext([
    'let PAGES, ARCHIVE_NAME;',
    section('function parseTextElement(', '/* ---------- 图层元数据'),
    section('async function buildPage(', '/* ---------- SVG 生成'),
    section('async function processFile(', 'function renderReader'),
  ].join('\n'), ctx);
  await ctx.processFile({ name: 'text.hinote', size: data.length, arrayBuffer: async () => data.buffer });
  assert.equal(vm.runInContext('PAGES.length', ctx), 2);
  assert.equal(vm.runInContext('PAGES[1].number', ctx), 2);
  assert.equal(vm.runInContext('PAGES[0].texts[0].lines[0].text', ctx), 'Text only');
  assert.deepEqual(notices, []);
});

for (const scenario of ['decode error', 'encode error', 'success', 'multiple pages']) {
  test('PNG export: ' + scenario, { timeout: 1000 }, async () => {
    const revoked = [], downloads = [];
    const { ctx, nodes, notices } = harness({
      Blob, URL: { createObjectURL: () => 'blob:source', revokeObjectURL: url => revoked.push(url) },
      PAGES: [{ width: 1000, height: 1400 }, { width: 1000, height: 706 }],
      exportPdf() {}, exportSvg() {},
      buildZip: entries => entries.map(entry => entry.name).join(','),
      loadingFile: false, exporting: false, progressTimer: undefined,
      ensurePageSvg: () => '<svg></svg>',
      download: (...args) => downloads.push(args),
      Image: class { set src(_) { queueMicrotask(() => scenario === 'decode error' ? this.onerror?.() : this.onload()); } },
      document: { createElement: () => ({
        getContext: () => ({ fillRect() {}, drawImage() {} }),
        toBlob: callback => callback(scenario === 'encode error' ? null : new Blob(['png'])),
      }) },
    });
    nodes.progressWrap = { style: {} };
    nodes.exportDialog = { close() {} };
    nodes.btnExport = { focus() {} };
    vm.runInContext([
      section('const PNG_PAPER', 'function readExportSettings'),
      section('async function exportPng(', '</script>'),
    ].join("\n"), ctx);
    const selected = scenario === 'multiple pages' ? [0, 1] : [0];
    await ctx.runExport({ format: 'png', selected, name: 'text', paper: 'a4', ppi: 300 });
    assert.equal(nodes.btnExport.disabled, false);
    assert.equal(ctx.exporting, false);
    assert.deepEqual(revoked, selected.map(() => 'blob:source'));
    if (scenario === 'success') {
      assert.equal(notices.length, 0);
      assert.equal(downloads.length, 1);
      assert.deepEqual(downloads[0].slice(1), ['text.png', 'image/png']);
    } else if (scenario === 'multiple pages') {
      assert.deepEqual(notices, []);
      assert.deepEqual(downloads, [['page-1.png,page-2.png', 'text.zip', 'application/zip']]);
    } else {
      assert.equal(downloads.length, 0);
      assert.match(notices[0], scenario === 'decode error' ? /无法读取第 1 页/ : /无法编码第 1 页/);
      assert.equal(nodes.progressWrap.style.display, 'none');
    }
  });
}

test('search finds literal text on unloaded pages and handles multiple occurrences', () => {
  const ctx = vm.createContext({});
  vm.runInContext(section('function collectTextHits(', 'function paintSearchHits'), ctx);
  const pages = [
    { texts: [{ lines: [{ text: '😀 A+B a+b' }, { text: '文字' }] }] },
    { texts: [] },
    { texts: [], pdfText: [{ text: 'PDF A+B' }] },
  ];
  const find = q => Array.from(ctx.collectTextHits(pages, q), ({ i, start, end }) => [i, start, end]);
  assert.deepEqual(find(' a+b '), [[0, 3, 6], [0, 7, 10], [2, 4, 7]]);
  assert.deepEqual(find('文字'), [[0, 0, 2]]);
  assert.deepEqual(find('.*'), []);
  assert.deepEqual(find('  '), []);
});

test('export page ranges are sorted, deduplicated and validated', () => {
  const ctx = vm.createContext({});
  vm.runInContext(section('function parsePageRange(', 'function getSelectedPages'), ctx);
  const range = input => Array.from(ctx.parsePageRange(input, 8));
  assert.deepEqual(range('5, 1-3，3、8'), [0, 1, 2, 4, 7]);
  for (const input of ['0', '4-2', '7-9', '1,', '2.5', '']) assert.deepEqual(range(input), []);
});

test('PNG sizing rotates the paper limits to fit landscape pages', () => {
  const ctx = vm.createContext({ exportPdf() {}, exportSvg() {}, exportPng() {} });
  vm.runInContext(section('const PNG_PAPER', 'function readExportSettings'), ctx);
  const size = (width, height) => Array.from(ctx.pngPageSize({ width, height }, 'a4', 300));
  const landscape = size(1400, 1000), portrait = size(1000, 1400);
  assert.deepEqual(landscape, [...portrait].reverse());
  assert.equal(landscape[1], 2480);
});

test('browser language preferences select Chinese or English with an English fallback', () => {
  for (const [languages, lang, title, page] of [
    [['zh-TW', 'en-US'], 'zh', '导出笔记', '第 4 页'],
    [['en-GB', 'zh-CN'], 'en', 'Export note', 'Page 4'],
    [['fr-FR', 'zh-CN'], 'zh', '导出笔记', '第 4 页'],
    [['ja-JP'], 'en', 'Export note', 'Page 4'],
    [[], 'en', 'Export note', 'Page 4'],
  ]) {
    const ctx = localizedContext(languages);
    assert.equal(vm.runInContext('viewerLanguage', ctx), lang);
    assert.equal(ctx.t('exportTitle'), title);
    assert.equal(ctx.t('pageNumber', { page: 4 }), page);
  }
  const ctx = localizedContext(['en']);
  assert.equal(ctx.pageCount(1), '1 page');
  assert.equal(ctx.pageCount(2), '2 pages');
});

test('viewer raster sizes follow display density and cap oversized pages', () => {
  const ctx = vm.createContext({});
  vm.runInContext(section('function rasterSize(', 'function releaseRaster'), ctx);
  const size = (...args) => Array.from(ctx.rasterSize(...args));
  assert.deepEqual(size(800, 1000, 2, 6000000), [1600, 2000]);
  const [width, height] = size(4000, 5656, 3, 6000000);
  assert.ok(width * height <= 6000000);
  assert.ok(Math.abs(width / height - 4000 / 5656) < .001);
  assert.equal(size(500, 8000, 2, 6000000)[1], 4096);
});
