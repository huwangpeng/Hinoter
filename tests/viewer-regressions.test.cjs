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

function harness(overrides) {
  const nodes = { ppiInput: { value: '300' }, sizeSelect: { value: 'a4' } };
  const notices = [];
  const ctx = vm.createContext({
    $: id => nodes[id] ??= { style: {} },
    setProgress: async () => {},
    setTimeout: () => {},
    notice: message => notices.push(message),
    console: { error() {} },
    ...overrides,
  });
  return { ctx, nodes, notices };
}

test('the file loader retains a page containing only text', async () => {
  const page = { pageNumber: 1, pageElement: [{
    elementType: 0,
    html: '<font color="#FF112233"><hw_font size="1.2">Text only</hw_font></font>',
  }] };
  const data = new TextEncoder().encode(JSON.stringify({ customNotePageContent: page }));
  const { ctx, notices } = harness({
    TextDecoder,
    svgPending: new Set(), svgVisible: new Set(),
    readZip: () => ({ 'p.jhinote': { fullName: 'pages/p.jhinote', raw: data, method: 0 } }),
    gunzip: async bytes => bytes,
    BACKGROUND_GRIDS: {},
    resolvePageLayers: () => [], pageColor: () => 0,
    renderGrid() {}, document: { body: { classList: { add() {} } } },
  });
  vm.runInContext([
    'let PAGES, SVG_CACHE, svgQueue, svgLru, ARCHIVE_NAME;',
    section('function parseTextElement(', '/* ---------- 图层元数据'),
    section('async function buildPage(', '/* ---------- SVG 生成'),
    section('async function processFile(', 'const escHtml'),
  ].join('\n'), ctx);
  await ctx.processFile({ name: 'text.hinote', size: data.length, arrayBuffer: async () => data.buffer });
  assert.equal(vm.runInContext('PAGES.length', ctx), 1);
  assert.equal(vm.runInContext('PAGES[0].texts[0].lines[0].text', ctx), 'Text only');
  assert.deepEqual(notices, []);
});

for (const scenario of ['decode error', 'encode error', 'success']) {
  test('PNG export: ' + scenario, { timeout: 1000 }, async () => {
    const revoked = [], downloads = [];
    const { ctx, nodes, notices } = harness({
      Blob, URL: { createObjectURL: () => 'blob:source', revokeObjectURL: url => revoked.push(url) },
      PAGES: [{ name: 'page-1', number: 1, width: 1000, height: 1400 }], ARCHIVE_NAME: 'text',
      svgExportBusy: 0, getSelectedPages: () => [0], ensurePageSvg: () => '<svg></svg>',
      trimSvgCache() {}, download: (...args) => downloads.push(args),
      Image: class { set src(_) { queueMicrotask(() => scenario === 'decode error' ? this.onerror?.() : this.onload()); } },
      document: { createElement: () => ({
        getContext: () => ({ fillRect() {}, drawImage() {} }),
        toBlob: callback => callback(scenario === 'encode error' ? null : new Blob(['png'])),
      }) },
    });
    nodes.progressWrap = { style: {} };
    vm.runInContext(section('$("btnPng").onclick', '</script>'), ctx);
    await nodes.btnPng.onclick();
    assert.equal(nodes.btnPng.disabled, false);
    assert.equal(ctx.svgExportBusy, 0);
    assert.deepEqual(revoked, ['blob:source']);
    if (scenario === 'success') {
      assert.equal(notices.length, 0);
      assert.equal(downloads.length, 1);
      assert.deepEqual(downloads[0].slice(1), ['text-page-1.png', 'image/png']);
    } else {
      assert.equal(downloads.length, 0);
      assert.match(notices[0], scenario === 'decode error' ? /无法读取第 1 页/ : /无法编码第 1 页/);
      assert.equal(nodes.progressWrap.style.display, 'none');
    }
  });
}
