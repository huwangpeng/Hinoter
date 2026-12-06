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
  const { pngPageSize } = require('../hinoter.js');
  const size = (width, height) => Array.from(pngPageSize({ width, height }, 'a4', 300));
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

test('the viewer loads the shared SDK instead of its own parser', () => {
  assert.match(viewer, /<script src="\.\.\/hinoter\.js"><\/script>/);
  for (const name of ['function readZip', 'function buildPdf', 'function parsePencilEngine', 'function svgDocument']) {
    assert.ok(!mainScript.includes(name), name + ' should come from hinoter.js');
  }
});