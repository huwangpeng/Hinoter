# hinoter.js

[中文](HINOTER_JS.md) | [English](HINOTER_JS.en.md) | 日本語

[hinoter.js](../hinoter.js) は Huawei Notes の `.hinote` ファイルを扱う 1 ファイル完結のブラウザー SDK です。アーカイブを読み取り、ページまたは無限キャンバスを描画し、PDF、SVG、PNG に書き出します。ビルドもサーバーも不要です。通常の script タグで読み込め、テスト用に CommonJS も公開します。

```html
<script src="hinoter.js"></script>
<script>
  const note = await Hinoter.importNote(file, { onProgress: console.log });
  const canvas = await Hinoter.renderPreview(note, { pageIndex: 0, width: 1200 });
  document.querySelector('#viewer').append(canvas);
  const { blob, filename } = await Hinoter.exportNote(note, { format: 'pdf' });
</script>
```

`file://` のページでも静的ホスティングでも動きます。データはどこにも送信されません。

## API

| 関数 | 役割 |
| --- | --- |
| `importNote(source, options?)` | `File`、`Blob`、`ArrayBuffer`、型付き配列を解析し、ノートを返します。 |
| `renderPreview(note, options?)` | ページ付きノートの 1 ページ、または無限キャンバスを表示し、`<canvas>` を返します。 |
| `renderPage(page, options?)` | `note.pages` の 1 ページを描画します。 |
| `renderInfinite(note, canvas, options?)` | 拡大率と位置を指定して無限キャンバスを描画します。 |
| `getInfiniteInfo(note)` | 範囲、ストローク数、点数、ブロックごとの情報を返します。 |
| `fitInfinite(note, width, height, padding?)` | 手書き全体が収まる拡大率と位置を返します。 |
| `exportNote(note, options?)` | PDF、SVG（ZIP）、PNG の `Blob` を返します。 |
| `pageToSvg(note, index, options?)` | ページを SVG 文字列で返します。 |
| `pngPageSize(page, paper?, ppi?)` | 用紙に対するページの画素サイズを返します。 |
| `noteFont` | SVG、キャンバス、PDF の文字に使うフォント指定です。 |

### importNote

```js
const note = await Hinoter.importNote(file, {
  name: 'meeting.hinote',        // 省略可。既定は file.name
  pdfjs: window.pdfjsLib,        // 省略可。PDF 背景と PDF 内テキストの検索を有効にする
  layerName: (id, index) => id === '0' ? '既定' : 'レイヤー ' + index,
  onProgress: ({ phase, percent, current, total }) => {},
});
```

戻り値は `{ kind: 'paged', pages, name, title, version, warnings }` または `{ kind: 'infinite', blocks, thumbnailArea, ... }` です。ページ付きノートは空白ページも保持し、保存された順序のままになります。pdf.js が必要なのに渡されていない場合、`warnings` に `PDF_BACKGROUND_UNAVAILABLE` が入ります。

### renderPreview

```js
const canvas = await Hinoter.renderPreview(note, {
  pageIndex: 0,          // ページ付きノートのみ
  width: 1200,           // CSS ピクセル
  height: undefined,     // 省略時はページの比率
  outlineMode: 'compact' // または 'bezier', 'classic'
});
```

無限キャンバスでは `width` と一緒に `height` を渡してください。大きなページをサムネイルに縮小できますが、拡大時は 1 つのキャンバスを引き伸ばすのではなく、より大きな幅で描き直してください。

通常ノートでは `renderPreview`、`renderPage`、`pageToSvg`、`exportNote` に同じ `outlineMode` を指定すると、プレビューと書き出しの輪郭が一致します。`compact`（既定）、筆圧に応じた曲線の `bezier`、従来の `classic` から選べます。

### renderInfinite

```js
const info = Hinoter.getInfiniteInfo(note);
const view = Hinoter.fitInfinite(note, canvas.clientWidth, canvas.clientHeight);
Hinoter.renderInfinite(note, canvas, { ...view, grid: true, pixelRatio: devicePixelRatio });
```

描画前に `canvas.width` と `canvas.height` を設定し、高精細画面では `pixelRatio` を掛けてください。

### exportNote

```js
const { blob, filename } = await Hinoter.exportNote(note, {
  format: 'png',            // 'pdf' | 'svg' | 'png'
  pageIndices: [0, 2, 5],   // ページ付きノートのみ。省略時は全ページ
  name: 'meeting',          // 拡張子なしのファイル名
  outlineMode: 'compact',
  paper: 'a4',              // png のみ：a4、a3、a5、letter
  ppi: 300,                 // png のみ：72〜1200
  onProgress: ({ phase, percent }) => {},
});
```

PDF と SVG はベクターで書き出します。PNG は 1 ページなら `.png`、複数ページなら `.zip` になります。無限キャンバスは `width`（既定 1600）に合わせた 1 枚の PNG になります。この関数はダウンロードを開始しません。保存は呼び出し側でリンクに Blob を渡してください。

## エラー

失敗時は `HinoterError` が返り、`code` に `INVALID_ARCHIVE`、`SIZE_LIMIT`、`NO_PAGES`、`UNSUPPORTED_INFINITE`、`UNSUPPORTED_EXPORT`、`CANVAS_UNAVAILABLE`、`ENCODE_FAILED` のいずれかが入ります。引数の誤りは `TypeError` または `RangeError` です。

## 制限

- 読み込める ZIP は 512 MB まで、1 項目 128 MB まで、ページメタデータは合計 64 MB までです。
- 展開は必要になった時点で行い、読み取り量を制限します。
- PDF 背景と PDF 内テキストの検索には、読み込み前に pdf.js が必要です。
- `.hinote` への書き戻しは [hinote-files スキル](../skills/hinote-files/SKILL.md) が担当し、この SDK の範囲外です。

## リポジトリ内のビューアー

[hinote-viewer.html](../web/hinote-viewer.html) と [infinite-viewer.html](../web/infinite-viewer.html) は `../hinoter.js` を読み込み、画面のコードだけを持ちます。SDK を 1 回直せば両方のビューアーに反映されます。
