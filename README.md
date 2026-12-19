<div align="center">

<img src="docs/images/icon.png" alt="Hinoter" width="112">

<h1>Hinoter</h1>

<p>读写华为笔记 <code>.hinote</code> 的小工具：支持浏览器里预览与导出</p>

[![MIT License](https://img.shields.io/badge/license-MIT-3da639?style=flat-square)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square&logo=python&logoColor=white)](#命令行参考)
[![Format](https://img.shields.io/badge/hinote-PENCILENGINE%20%7C%20PENKITINFENG-2563eb?style=flat-square)](#支持范围)
[![Stars](https://img.shields.io/github/stars/huwangpeng/Hinoter?style=flat-square&color=eab308)](https://github.com/huwangpeng/Hinoter/stargazers)
[![](https://img.shields.io/badge/powered_by-dsh-4D6BFE?style=flat-square&logo=deepseek&logoColor=white)](https://github.com/deepseek-ai/deepseek-harness)

中文 | [English](README_EN.md) | [日本语](README_JP.md)

</div>

## 这是什么

Hinoter 可以在浏览器或 Python 命令行中读取华为笔记的 `.hinote` 文件，将手写笔迹导出为矢量 SVG 和 PDF，也可以导出 PNG 图片。

## 目录

- [快速开始](#快速开始)
- [命令行参考](#命令行参考)
- [多图层](#多图层)
- [支持范围](#支持范围)
- [解析流程](#解析流程)
- [项目结构](#项目结构)
- [路线图](#路线图)
- [许可](#许可)

## 快速开始

| 想做的事 | 入口 | 还要装什么 |
| --- | --- | --- |
| 预览笔记，导出 SVG / PDF / PNG | [在线查看器](https://huwangpeng.github.io/Hinoter/) | 无 |
| 批量导出 | [src/hinote_vector_export.py](src/hinote_vector_export.py) | Python 3.10+ |
| 导出 PNG | 同上，加 `--ppi` | `cairosvg` |
| PDF 转成笔记 | [src/pdf_to_hinote.py](src/pdf_to_hinote.py) | `pypdf` |
| 在网页中嵌入笔记预览与导出 | [hinoter.js](hinoter.js) | 无 |
| 让 AI 读取、改名或修改笔记文本 | [hinote-files](skills/hinote-files/SKILL.md) | Python 3.10+ |

将整个技能目录复制到所用 AI 客户端的技能目录，或让助手直接读取 [hinote-files](skills/hinote-files/SKILL.md)。配套脚本在本地运行，只写入新文件，不覆盖原件。

### 1. 网页查看器

在线打开 <https://huwangpeng.github.io/Hinoter/>，或在本地打开 [index.html](index.html)，按笔记类型选择查看器：

- [常规笔记](https://huwangpeng.github.io/Hinoter/web/hinote-viewer.html)（`PENCILENGINE`）。可拖动缩略图栏调整宽度，按住 `Ctrl` 滚动鼠标滚轮缩放正文，按 `Ctrl / Cmd + F` 查找笔记与导入 PDF 中可提取的文字。顶栏可切换图层，右上角「导出」可连续滚动预览所选页面。界面按浏览器首选语言自动选择中文或英文。

  在「导出」中选择「笔画轮廓」。默认的「紧凑轮廓」适合日常分享；想放大查看手写曲线时，试试「贝塞尔曲线」。切换后先看预览，再导出 PDF、SVG 或 PNG。笔压变化频繁时，贝塞尔模式生成的矢量文件可能更大。
- 两个网页查看器都只保留界面代码，解析、预览和导出来自 [hinoter.js](hinoter.js)，接入方式见 [API 文档](docs/HINOTER_JS.md)。
- [无边画布](https://huwangpeng.github.io/Hinoter/web/infinite-viewer.html)（`PENKITINFENG`），实验性

### 2. 命令行导出

```powershell
python src/hinote_vector_export.py "笔记.hinote"
```

首次导出到 `out/笔记/`，报告在该目录的 `report.md`。如果目标目录已存在，新结果会写到 `out/笔记-2/`、`out/笔记-3/` 等新目录，不覆盖旧文件。

Hinoter 也可以一次处理多个文件，示例如下：

```powershell
python src/hinote_vector_export.py "笔记一.hinote" "笔记二.hinote" -o export
```

### 3. 导出 PNG

```powershell
pip install cairosvg
python src/hinote_vector_export.py "笔记.hinote" --ppi 300 --size a4
```

可选依赖：  
嵌入中文文本需要 `fonttools`（系统同时要有可用的中文字体）；  
还原导入的 PDF 背景页需要 `pymupdf`。

```powershell
pip install fonttools pymupdf
```

### 4. PDF 转笔记

[src/pdf_to_hinote.py](src/pdf_to_hinote.py) 把 PDF 装进 `.hinote` 容器，类似华为笔记直接导入 PDF 效果

```powershell
pip install pypdf
python src/pdf_to_hinote.py "资料.pdf" -o "导入用.hinote" --title "项目资料"
```

默认输出在 PDF 同目录、同名 `.hinote`；输出已存在时停止，`--force` 才覆盖。

## 命令行参考

| 参数 | 作用 | 默认 |
| --- | --- | --- |
| `archives...` | 一个或多个 `.hinote` 文件 | 必填 |
| `-o, --output` | 输出根目录 | `out` |
| `--ppi` | 导出 PNG 的像素密度，如 `300` | `0`（不导 PNG） |
| `--size` | 纸张：`a4` / `a3` / `a5` / `letter` / `legal`，或 `宽x高` | `a4` |
| `--split-layers` | 额外按图层各导一张 SVG 到 `svg/layers/` | 关 |
| `--only-layer` | 只导出指定图层，可写图层名或 id，可重复 | 全部 |
| `--hide-layer` | 排除指定图层，可重复 | 无 |
| `--all-layers` | 连笔记里标记为隐藏的图层一起导出 | 跳过隐藏图层 |
| `--outline` | `compact` 合并共线笔段；`bezier` 用三次贝塞尔曲线平滑笔迹，随笔压调整线宽；`classic` 保留旧版逐段胶囊轮廓 | `compact` |

## 多图层

从华为笔记 `hinote_1.0.6` 起有页面图层。本工具会自动识别，并把图层信息写进 `report.md`：

```powershell
# 合并导出（默认行为，所有可见图层按自下而上合成）
python src/hinote_vector_export.py "多图层笔记.hinote"

# 额外按图层各导出一张 SVG 到 svg/layers/
python src/hinote_vector_export.py "多图层笔记.hinote" --split-layers

# 按图层名或 id 筛选
python src/hinote_vector_export.py "多图层笔记.hinote" --only-layer "图层 1"
python src/hinote_vector_export.py "多图层笔记.hinote" --hide-layer 0

# 连笔记里被隐藏的图层一起导出
python src/hinote_vector_export.py "多图层笔记.hinote" --all-layers
```

`--hide-layer` / `--only-layer` 都匹配图层名（不分大小写）或 `layerId`，可重复使用。默认跳过笔记自身标记为隐藏的图层；旧版本笔记没有图层信息，行为与以往一致。

笔迹归属靠每个笔画样式记录前的 16 字节图层 UUID 判定，格式细节与判别方法见 [HINOTE_FORMAT.md](docs/HINOTE_FORMAT.md#多图层hinote_106)。

## 支持范围

| 内容 | 有界笔记 `PENCILENGINE` | 无边画布 `PENKITINFENG` |
| --- | :---: | :---: |
| 钢笔 / 荧光笔（可变宽度、透明度） | ✅ | ⚠️ 试验性 |
| 文本、图片 | ✅ | ⚠️ 只还原坐标 |
| 横格 / 方格 / 点阵模板 | ✅ | ❌ |
| 导入的 PDF / 图片页 | ✅ | ❌ |
| 多图层（`hinote_1.0.6`） | ✅ | ❌ |
| 横竖页面混排 | ✅ | ❌ |
| 命令行导出 | ✅ | ❌ |

## 解析流程

```mermaid
flowchart LR
  A[".hinote<br/>ZIP 容器"] --> B["*.jhinote<br/>GZIP + JSON"]
  A --> C["files/*.bin<br/>笔迹 / 图片"]
  B --> D["页面与图层元数据"]
  C --> E["PENCILENGINE 解析"]
  C --> W["PENKITINFENG 解析<br/>实验性"]
  D --> F["Page 模型"]
  E --> F
  W --> F
  F --> G["SVG"]
  F --> H["PDF"]
  G --> I["PNG"]
```

## 项目结构

```text
hinoter/
├── index.html                      查看器入口
├── hinoter.js                      浏览器端统一 SDK（解析 / 预览 / 导出）
├── skills/
│   └── hinote-files/               AI 读取、校验与安全编辑技能包
├── src/
│   ├── hinote_vector_export.py     有界笔记导出（SVG / PDF / PNG）
│   ├── hinote_infinite.py          无边画布解析实验
│   └── pdf_to_hinote.py            PDF 转有界笔记
├── tests/
│   ├── test_export_regressions.py  多版本布局解析、回归与贝塞尔导出测试
│   ├── test_hinote_skill.py        hinote-files 技能读写与校验测试
│   ├── hinoter-sdk.test.cjs        浏览器 SDK 测试
│   ├── viewer-regressions.test.cjs 网页查看器回归测试
│   └── check-doc-links.cjs         文档链接与锚点检查
├── web/
│   ├── hinote-viewer.html          有界笔记查看器
│   └── infinite-viewer.html        无边画布查看器
├── docs/
│   ├── HINOTE_FORMAT.md            有界笔记格式记录（中文）
│   ├── HINOTE_FORMAT.en.md         English format record
│   ├── HINOTE_FORMAT.jp.md         日本語の形式メモ
│   ├── HINOTER_JS.md               浏览器 SDK 说明（中文）
│   ├── HINOTER_JS.en.md            browser SDK guide
│   ├── HINOTER_JS.jp.md            ブラウザー SDK ガイド
│   ├── 无界笔记格式分析.md           无边画布格式记录
│   └── images/                     README 截图
└── sample/                         本地样本，不入库
```

## 路线图

- [x] 有界笔记：笔迹、文本、图片、模板、多图层
- [x] 命令行导出 SVG / PDF / PNG
- [x] PDF 转 `.hinote`
- [ ] `PENKITINFENG` 保留字段与笔宽变化
- [ ] 无边画布接入主导出脚本
- [ ] 写回：生成带笔迹的 `.hinote`

## 许可

MIT License，详见 [LICENSE](LICENSE)。

## 致谢

如果这个项目对你有用，欢迎点个 star。

[![Star History Chart](https://api.star-history.com/svg?repos=huwangpeng/Hinoter&type=Date)](https://star-history.com/#huwangpeng/Hinoter&Date)
