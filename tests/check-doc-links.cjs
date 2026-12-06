const fs = require('fs');
const path = require('path');
const files = ['README.md','README_EN.md','README_JP.md','docs/HINOTE_FORMAT.md','docs/HINOTE_FORMAT.en.md','docs/HINOTE_FORMAT.jp.md','docs/HINOTER_JS.md','docs/HINOTER_JS.en.md','docs/HINOTER_JS.jp.md'];
const slug = heading => heading.toLowerCase().replace(/[^\p{L}\p{N}\s_-]/gu, '').trim().replace(/\s+/g, '-');
const headingsOf = file => new Set(fs.readFileSync(file, 'utf8').split(/\r?\n/).filter(l => /^#{1,6}\s/.test(l)).map(l => slug(l.replace(/^#+\s*/, ''))));
let bad = 0;
for (const file of files) {
  const text = fs.readFileSync(file, 'utf8');
  for (const match of text.matchAll(/\]\(([^)]+)\)/g)) {
    const target = match[1];
    if (/^https?:/.test(target) || target.startsWith('#')) continue;
    const [relative, anchor] = target.split('#');
    const resolved = path.resolve(path.dirname(file), relative);
    if (!fs.existsSync(resolved)) { console.error(file + ' missing file ' + relative); bad++; continue; }
    if (anchor && !headingsOf(resolved).has(anchor.toLowerCase())) {
      console.error(file + ' missing anchor ' + target + ' | have: ' + [...headingsOf(resolved)].filter(h => h.includes('layer') || h.includes('レイヤー') || h.includes('图层')).join(' , '));
      bad++;
    }
  }
}
console.log(bad ? 'problems: ' + bad : 'all documentation links and anchors resolve');
process.exit(bad ? 1 : 0);