/* Hinoter browser SDK, MIT. Use directly in the browser without a build step. */
(function (root, factory) {
  "use strict";
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.Hinoter = api;
})(globalThis, function () {
"use strict";

const OUTLINE_MODE = "compact";
const POINT_STRIDE = 36;
const PENKIT_MAGIC = "PENKITINFENG";
const DOT_GRID = { spacing: 73 };

/* ---------- 通用工具 ---------- */
const fmt = v => (+v).toFixed(3).replace(/\.?0+$/,"");
const te = new TextEncoder();

async function inflateRaw(bytes) {
  const ds = new DecompressionStream("deflate-raw");
  const stream = new Blob([bytes]).stream().pipeThrough(ds);
  return new Uint8Array(await new Response(stream).arrayBuffer());
}
async function gunzip(bytes) {
  const ds = new DecompressionStream("gzip");
  const stream = new Blob([bytes]).stream().pipeThrough(ds);
  return new Uint8Array(await new Response(stream).arrayBuffer());
}
async function deflate(bytes) {
  const cs = new CompressionStream("deflate");
  const stream = new Blob([bytes]).stream().pipeThrough(cs);
  return new Uint8Array(await new Response(stream).arrayBuffer());
}
function u8concat(parts) {
  let n = 0; for (const p of parts) n += p.length;
  const out = new Uint8Array(n); let o = 0;
  for (const p of parts) { out.set(p, o); o += p.length; }
  return out;
}
function base64(bytes) {
  let s = "";
  const CH = 0x8000;
  for (let i = 0; i < bytes.length; i += CH)
    s += String.fromCharCode.apply(null, bytes.subarray(i, i + CH));
  return btoa(s);
}
const MAX_ARCHIVE = 512 * 1024 * 1024;
const MAX_METADATA = 16 * 1024 * 1024;
const MAX_ENTRY = 128 * 1024 * 1024;
const decoder = new TextDecoder();

class HinoterError extends Error {
  constructor(code, message) { super(message); this.name = "HinoterError"; this.code = code; }
}

async function decompress(bytes, format, limit) {
  const reader = new Blob([bytes]).stream().pipeThrough(new DecompressionStream(format)).getReader();
  let size = 0;
  const chunks = [];
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) return u8concat(chunks);
      size += value.length;
      if (size > limit) throw new HinoterError("SIZE_LIMIT", "Expanded archive data is too large");
      chunks.push(value);
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

function readZip(buf) {
  const invalid = () => { throw new HinoterError("INVALID_ARCHIVE", "Invalid or unsupported .hinote ZIP archive"); };
  const dv = new DataView(buf.buffer, buf.byteOffset, buf.byteLength);
  const u16 = at => dv.getUint16(at, true), u32 = at => dv.getUint32(at, true);
  let end = -1;
  for (let i = buf.length - 22; i >= Math.max(0, buf.length - 65557); i--) {
    if (u32(i) === 0x06054b50 && i + 22 + u16(i + 20) === buf.length) { end = i; break; }
  }
  if (end < 0 || u16(end + 4) || u16(end + 6) || u16(end + 8) !== u16(end + 10)) invalid();
  const count = u16(end + 10), start = u32(end + 16);
  if (count === 0xffff || start + u32(end + 12) !== end) invalid();
  const entries = [], files = Object.create(null), names = new Set();
  let total = 0, at = start;
  for (let i = 0; i < count; i++) {
    if (at + 46 > end || u32(at) !== 0x02014b50) invalid();
    const method = u16(at + 10), flags = u16(at + 8);
    const crc = u32(at + 16), packedSize = u32(at + 20), size = u32(at + 24);
    const nameLength = u16(at + 28), local = u32(at + 42);
    const next = at + 46 + nameLength + u16(at + 30) + u16(at + 32);
    if (next > end || local + 30 > start || u32(local) !== 0x04034b50 || (flags & 1) || ![0, 8].includes(method)) invalid();
    const name = decoder.decode(buf.subarray(at + 46, at + 46 + nameLength));
    const dataStart = local + 30 + u16(local + 26) + u16(local + 28);
    if (!name || names.has(name) || dataStart + packedSize > start || (method === 0 && packedSize !== size)) invalid();
    names.add(name); at = next;
    total += size;
    if (total > MAX_ARCHIVE || size > MAX_ENTRY) throw new HinoterError("SIZE_LIMIT", ".hinote exceeds the archive size limit");
    if (name.endsWith("/")) continue;
    const raw = buf.subarray(dataStart, dataStart + packedSize);
    const short = name.split("/").pop();
    let result;
    const entry = { name, short, bytes() {
      return result ??= (async () => {
        const data = method === 0 ? raw : await decompress(raw, "deflate-raw", size);
        if (data.length !== size || crc32(data) !== crc) invalid();
        return data;
      })();
    } };
    entries.push(entry);
    if (name.startsWith("files/")) {
      if (Object.hasOwn(files, short)) invalid();
      files[short] = entry;
    }
  }
  if (at !== end) invalid();
  return { entries, files };
}

async function readJhinote(entry, budget) {
  const bytes = await entry.bytes();
  const json = await decompress(bytes, "gzip", Math.min(MAX_METADATA, budget.remaining));
  budget.remaining -= json.length;
  const data = JSON.parse(decoder.decode(json));
  if (!data || typeof data !== "object" || Array.isArray(data)) {
    throw new HinoterError("INVALID_ARCHIVE", "Invalid .jhinote metadata object");
  }
  return data;
}

/* ---------- PENCILENGINE 解析 ---------- */
const PEN_TYPES = [1, 2, 3, 5];
const validStrokeWidth = v => Number.isFinite(v) && v > 0 && v <= 100;

// 16 字节原始图层 UUID -> 32 位小写十六进制（无连字符）。
// 全 0 表示内置默认图层，其 layerId 就是字符串 "0"。
function layerIdFromBytes(bytes, off) {
  let hex = "", allZero = true;
  for (let i = 0; i < 16; i++) {
    const b = bytes[off + i];
    if (b !== 0) allZero = false;
    hex += b.toString(16).padStart(2, "0");
  }
  return allZero ? "0" : hex;
}

// 风格记录布局判定：
//   A = 紧邻点表之前的 60 字节（hinote_1.0.4 / 1.0.5，无图层信息）
//   B = 52 字节风格记录 + 其前 16 字节图层 UUID（hinote_1.0.6 多图层）
//   C = B 的字段布局，样式记录与点表之间多出 24 字节扩展区（hinote_1.0.7）
// 文件头 112 处的 u32 是该文件精确的笔画（点表）数量，用来交叉验证。
const STROKE_LAYOUTS = [
  { id: "A", distance: 60, layer: false },
  { id: "B", distance: 52, layer: true },
  { id: "C", distance: 76, layer: true },
];

function detectStrokeLayout(bytes, u32, f32, cands) {
  const hdrCount = bytes.length >= 116 ? u32(112) : 0;
  const counts = { A: 0, B: 0, C: 0 };
  for (const cand of cands) {
    for (const layout of STROKE_LAYOUTS) {
      const so = cand.off - layout.distance;
      if (so < 0) continue;
      if (layout.layer) {
        if (so - 16 >= 0 && PEN_TYPES.includes(u32(so)) && validStrokeWidth(f32(so + 28))) counts[layout.id]++;
      } else if (PEN_TYPES.includes(u32(so + 12)) && validStrokeWidth(f32(so + 40))) {
        counts[layout.id]++;
      }
    }
  }
  // hdrCount 不可信（0 或超出文件可能容纳的点表数）时不能作为判据
  const plausible = hdrCount > 0 && hdrCount <= bytes.length / 40;
  // 多套布局都命中头部计数时按从旧到新的顺序取第一套，保持向后兼容。
  const matched = STROKE_LAYOUTS.find(layout => plausible && counts[layout.id] === hdrCount);
  if (matched) return matched;
  // 没有匹配的计数时取有效笔画最多的布局，数量相同时优先旧版。
  return STROKE_LAYOUTS.reduce(
    (best, layout) => counts[layout.id] > counts[best.id] ? layout : best,
  );
}

// Tape lives in its own point-table section, outside the ordinary ink count.
// Its style always has the 24-byte extension, even on tape-only pages.
function readTape(bytes, off, points, u32, f32) {
  const so = off - 76;
  if (so < 16 || u32(so) !== 14) return null;
  const shape = ["line", "freehand", "rect"][u32(so + 52)];
  const baseWidth = f32(so + 28);
  if (!shape || !(baseWidth > 0 && baseWidth <= 1000) || (shape === "rect" && points.length !== 4)) return null;
  const bgr = [f32(so + 16), f32(so + 12), f32(so + 8)];
  const packed = u32(so + 4);
  const color = packed && packed !== 0xffffffff ? pageColor(packed) : bgr.map(c => Math.round(c * 255));
  if (!color.every(c => c >= 0 && c <= 255)) return null;
  const pattern = u32(so + 72) & 0xffff;
  if (shape === "line") points = [points[0], points[points.length - 1]];
  // The four stored vertices are column-major, not in perimeter order.
  if (shape === "rect") points = [points[0], points[1], points[3], points[2]];
  return { shape, pattern, baseWidth, points, color, layer: layerIdFromBytes(bytes, so - 16) };
}

function parsePencilEngine(bytes, tapes) {
  const dv = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const u32 = o => dv.getUint32(o, false);
  const f32 = o => dv.getFloat32(o, false);
  const magic = new TextDecoder().decode(bytes.subarray(0, 12));
  if (magic !== "PENCILENGINE") return [];
  const finite = v => Number.isFinite(v) && -100000 < v && v < 100000;

  // 第一遍：扫描并校验所有候选点表（几何过滤器与旧实现完全一致）
  const cands = [];
  for (let off = 60; off < bytes.length - 16; off += 4) {
    const prefix = u32(off), count = u32(off + 4), stride = u32(off + 8), resv = u32(off + 12);
    if (!(prefix === 0 || prefix === 2) || count < 2 || count > 16384 || stride !== POINT_STRIDE || resv !== 0) continue;
    const ptsEnd = off + 16 + count * stride;
    if (ptsEnd > bytes.length) continue;

    const points = [], pressures = [];
    let bad = false;
    for (let i = 0; i < count; i++) {
      const po = off + 16 + i * stride;
      const x = f32(po + 4), y = f32(po + 8), p = f32(po + 16);
      if (!finite(x) || !finite(y)) { bad = true; break; }
      points.push([x, y]);
      pressures.push(Number.isFinite(p) && p > 0 ? p : 0);
    }
    if (bad || points.length < 2) continue;
    const xs = points.map(p => p[0]), ys = points.map(p => p[1]);
    if (Math.max(...xs) === Math.min(...xs) && Math.max(...ys) === Math.min(...ys)) continue;

    const tape = readTape(bytes, off, points, u32, f32);
    if (tape) { tapes.push(tape); continue; }

    // 压感回填
    if (pressures.some(p => p > 0)) {
      let last = pressures.find(p => p > 0);
      for (let i = 0; i < pressures.length; i++) {
        if (pressures[i] === 0) pressures[i] = last; else last = pressures[i];
      }
    } else pressures.fill(0.2);
    cands.push({ off, points, pressures });
  }
  if (!cands.length) return [];

  // 布局判定后，第二遍按选定布局读取风格记录并生成笔画
  const layout = detectStrokeLayout(bytes, u32, f32, cands);
  const strokes = [];
  for (const cand of cands) {
    const { off, points, pressures } = cand;
    let baseWidth, penType, softness, colorValue, comps, rgbOrder, layer;
    const so = off - layout.distance;
    if (layout.layer) {
      if (so < 16) continue;
      baseWidth = f32(so + 28);
      penType = u32(so);
      // 新版格式没有 60 字节尾随风格，噪声候选只能用笔型 + 笔宽过滤
      if (!PEN_TYPES.includes(penType) || !validStrokeWidth(baseWidth)) continue;
      softness = f32(so + 20);
      colorValue = u32(so + 4);
      comps = [f32(so + 8), f32(so + 12), f32(so + 16)];
      // 1.0.6/1.0.7 的浮点分量都按 BGR 存放。彩色样本
      // 多图层测试_202610012341_5867.hinote 里最上面的「红」字存的是
      // (0.149, 0.251, 0.910)，按 BGR 读才是红色，按 RGB 读会变成蓝色。
      rgbOrder = false;
      layer = layerIdFromBytes(bytes, so - 16);
    } else {
      baseWidth = f32(so + 40);
      if (!Number.isFinite(baseWidth) || baseWidth <= 0 || baseWidth > 100) baseWidth = 4.0;
      penType = u32(so + 12);
      if (!PEN_TYPES.includes(penType)) continue;
      softness = f32(so + 32);
      colorValue = u32(so + 8);
      comps = [f32(so + 20), f32(so + 24), f32(so + 28)];
      // 颜色浮点分量顺序随版本不同：新版标志为 0x01000000/0x01010000 时
      // 普通笔/铅笔/毛笔按 RGB 存储；旧版按 BGR 存储（红蓝互换）。
      const flag = u32(so + 4);
      rgbOrder = flag === 0x01000000 || flag === 0x01010000;
      layer = "0";                            // 旧版无图层信息，全部归默认图层
    }

    let color, opacity;
    if (colorValue !== 0 && colorValue !== 0xFFFFFFFF) {
      color = [(colorValue >> 16) & 0xFF, (colorValue >> 8) & 0xFF, colorValue & 0xFF];
      opacity = 1.0;
    } else if (comps.every(c => Number.isFinite(c) && 0 <= c && c <= 1) && comps.some(c => c > 0)) {
      // 荧光笔 type5 在所有版本里都是 BGR
      const ordered = (penType === 5 || !rgbOrder) ? [...comps].reverse() : comps;
      color = ordered.map(c => Math.round(c * 255));
      if (penType === 5) opacity = (Number.isFinite(softness) && softness > 0 && softness <= 1) ? softness : 0.35;
      else if (penType === 3 && Number.isFinite(softness) && softness > 0 && softness <= 1) opacity = softness;
      else opacity = 1.0;
    } else { color = [0, 0, 0]; opacity = 1.0; }
    strokes.push({ points, pressures, baseWidth, color, opacity, penType, layer });
  }
  return strokes;
}

/* ---------- 笔画轮廓（分段圆角胶囊，避免急转弯自交） ---------- */
function strokeWidth(stroke, p) {
  // 荧光笔（type 5）是标记笔宽度，旧版 hinote 记录的压感值是噪声/极小，
  // 直接以 baseWidth 作为固定宽度渲染，避免早期文件的高亮条过细。
  if (stroke.penType === 5) return Math.max(0.1, stroke.baseWidth * 0.8);
  return Math.max(0.1, p * stroke.baseWidth * 0.8);
}

function cleanStrokeSamples(stroke) {
  const points = [], pressures = [];
  const minDistance = Math.max(0.01, stroke.baseWidth * 0.005);
  for (let i = 0; i < stroke.points.length; i++) {
    const point = stroke.points[i];
    if (!Number.isFinite(point[0]) || !Number.isFinite(point[1])) continue;
    let pressure = Number.isFinite(stroke.pressures[i]) && stroke.pressures[i] > 0
      ? stroke.pressures[i]
      : (pressures.length ? pressures[pressures.length - 1] : 0.2);
    if (points.length) {
      const previous = points[points.length - 1];
      if (Math.hypot(point[0] - previous[0], point[1] - previous[1]) < minDistance) {
        points[points.length - 1] = point;
        pressures[pressures.length - 1] = (pressures[pressures.length - 1] + pressure) / 2;
        continue;
      }
    }
    points.push(point);
    pressures.push(pressure);
  }
  if (pressures.length >= 3 && stroke.penType !== 5) {
    const smoothed = pressures.slice();
    for (let i = 1; i < pressures.length - 1; i++)
      smoothed[i] = (pressures[i - 1] + 2 * pressures[i] + pressures[i + 1]) / 4;
    return { points, pressures: smoothed };
  }
  return { points, pressures };
}

function angleBetween(ax, ay, bx, by) {
  const length = Math.hypot(ax, ay) * Math.hypot(bx, by);
  if (length < 1e-9) return 0;
  const cosine = Math.max(-1, Math.min(1, (ax * bx + ay * by) / length));
  return Math.acos(cosine);
}

function smoothStrokeSamples(points, pressures) {
  if (points.length < 3) return { points, pressures };

  const tangents = points.map((point, index) => {
    if (index === 0) {
      return [points[1][0] - point[0], points[1][1] - point[1]];
    }
    if (index === points.length - 1) {
      return [point[0] - points[index - 1][0], point[1] - points[index - 1][1]];
    }
    const previousDistance = Math.hypot(
      point[0] - points[index - 1][0], point[1] - points[index - 1][1]
    );
    const nextDistance = Math.hypot(
      points[index + 1][0] - point[0], points[index + 1][1] - point[1]
    );
    const dx = points[index + 1][0] - points[index - 1][0];
    const dy = points[index + 1][1] - points[index - 1][1];
    const length = Math.hypot(dx, dy);
    if (length < 1e-9) return [0, 0];
    const magnitude = Math.min(previousDistance, nextDistance);
    return [dx / length * magnitude, dy / length * magnitude];
  });

  const smoothPoints = [], smoothPressures = [];
  for (let index = 0; index < points.length - 1; index++) {
    const p0 = points[index], p1 = points[index + 1];
    const currentX = p1[0] - p0[0], currentY = p1[1] - p0[1];
    let curvature = 0;
    if (index > 0) {
      curvature = Math.max(curvature, angleBetween(
        p0[0] - points[index - 1][0], p0[1] - points[index - 1][1], currentX, currentY
      ));
    }
    if (index + 2 < points.length) {
      curvature = Math.max(curvature, angleBetween(
        currentX, currentY, points[index + 2][0] - p1[0], points[index + 2][1] - p1[1]
      ));
    }
    const subdivisions = Math.max(1, Math.min(8, Math.ceil(curvature / (Math.PI / 12))));
    for (let step = 0; step < subdivisions; step++) {
      const t = step / subdivisions;
      const t2 = t * t, t3 = t2 * t;
      const h00 = 2 * t3 - 3 * t2 + 1;
      const h10 = t3 - 2 * t2 + t;
      const h01 = -2 * t3 + 3 * t2;
      const h11 = t3 - t2;
      smoothPoints.push([
        h00 * p0[0] + h10 * tangents[index][0] + h01 * p1[0] + h11 * tangents[index + 1][0],
        h00 * p0[1] + h10 * tangents[index][1] + h01 * p1[1] + h11 * tangents[index + 1][1],
      ]);
      smoothPressures.push(pressures[index] + (pressures[index + 1] - pressures[index]) * t);
    }
  }
  smoothPoints.push(points[points.length - 1]);
  smoothPressures.push(pressures[pressures.length - 1]);
  return { points: smoothPoints, pressures: smoothPressures };
}

function circleContour(center, radius, steps = 16) {
  const contour = [];
  for (let i = 0; i < steps; i++) {
    const angle = Math.PI * 2 * i / steps;
    contour.push([center[0] + Math.cos(angle) * radius, center[1] + Math.sin(angle) * radius]);
  }
  return contour;
}

function capsuleContour(p0, p1, r0, r1, capSteps = 6) {
  const angle = Math.atan2(p1[1] - p0[1], p1[0] - p0[0]);
  const contour = [
    [p0[0] + Math.cos(angle + Math.PI / 2) * r0, p0[1] + Math.sin(angle + Math.PI / 2) * r0],
    [p1[0] + Math.cos(angle + Math.PI / 2) * r1, p1[1] + Math.sin(angle + Math.PI / 2) * r1],
  ];
  for (let step = 1; step <= capSteps; step++) {
    const a = angle + Math.PI / 2 - Math.PI * step / capSteps;
    contour.push([p1[0] + Math.cos(a) * r1, p1[1] + Math.sin(a) * r1]);
  }
  contour.push([
    p0[0] + Math.cos(angle - Math.PI / 2) * r0,
    p0[1] + Math.sin(angle - Math.PI / 2) * r0,
  ]);
  for (let step = 1; step <= capSteps; step++) {
    const a = angle - Math.PI / 2 - Math.PI * step / capSteps;
    contour.push([p0[0] + Math.cos(a) * r0, p0[1] + Math.sin(a) * r0]);
  }
  return contour;
}

/* 相邻采样点几乎共线、半宽几乎不变时并成一段长胶囊，轮廓数量少一个数量级。
   阈值按页面单位给出：页面宽恒为 1000 单位，150 dpi 下 1 单位约 2 像素，
   0.06 单位的中轴偏差只有 0.12 像素，肉眼分辨不出。与
   src/hinote_vector_export.py 的 CAPSULE_MERGE_* 常量保持一致。 */
const CAPSULE_MERGE_DEVIATION = 0.06;
const CAPSULE_MERGE_RADIUS = 0.05;
const CAPSULE_MERGE_LIMIT = 48;

function strokeSamples(stroke) {
  const cleaned = cleanStrokeSamples(stroke);
  const samples = smoothStrokeSamples(cleaned.points, cleaned.pressures);
  const points = samples.points, pressures = samples.pressures;
  if (!points.length) return { points: [], radii: [] };
  const minRadius = Math.max(0.05, stroke.baseWidth * 0.04);
  return { points, radii: pressures.map(p => Math.max(minRadius, strokeWidth(stroke, p) / 2)) };
}

// start..end 之间的采样能否用一条直胶囊近似（中轴与半径偏差都在阈值内）
function capsuleFits(points, radii, start, end) {
  const [ax, ay] = points[start], [bx, by] = points[end];
  const dx = bx - ax, dy = by - ay;
  const spanSquared = dx * dx + dy * dy;
  const span = Math.sqrt(spanSquared);
  const r0 = radii[start], r1 = radii[end];
  for (let i = start + 1; i < end; i++) {
    const [px, py] = points[i];
    let distance, t;
    if (span > 1e-9) {
      t = ((px - ax) * dx + (py - ay) * dy) / spanSquared;
      t = t < 0 ? 0 : t > 1 ? 1 : t;
      distance = Math.abs(dx * (ay - py) - (ax - px) * dy) / span;
    } else {
      t = 0;
      distance = Math.hypot(px - ax, py - ay);
    }
    if (distance > CAPSULE_MERGE_DEVIATION) return false;
    if (Math.abs(r0 + (r1 - r0) * t - radii[i]) > CAPSULE_MERGE_RADIUS) return false;
  }
  return true;
}

// 把整笔拆成相互重叠的圆角胶囊，避免闭合轮廓在急转弯处自交；能合并的段先合并
function strokeCapsules(stroke) {
  const { points, radii } = strokeSamples(stroke);
  if (!points.length) return [];
  if (points.length === 1) {
    const [x, y] = points[0];
    return [{ x0: x, y0: y, x1: x, y1: y, r0: radii[0], r1: radii[0] }];
  }
  const capsules = [];
  let index = 0;
  while (index < points.length - 1) {
    let end = index + 1;
    while (end < points.length - 1 && end - index < CAPSULE_MERGE_LIMIT) {
      const candidate = end + 1;
      if (!capsuleFits(points, radii, index, candidate)) break;
      end = candidate;
    }
    const [x0, y0] = points[index], [x1, y1] = points[end];
    if (Math.hypot(x1 - x0, y1 - y0) < 1e-6) { index = end; continue; }
    capsules.push({ x0, y0, x1, y1, r0: radii[index], r1: radii[end] });
    index = end;
  }
  return capsules;
}

// 旧的逐段胶囊算法：每两个相邻采样点一个胶囊（--outline classic 等价实现）
function classicCapsuleContours(stroke) {
  const { points, radii } = strokeSamples(stroke);
  if (!points.length) return [];
  if (points.length === 1) return [circleContour(points[0], radii[0])];
  const contours = [];
  for (let i = 0; i < points.length - 1; i++) {
    if (Math.hypot(points[i + 1][0] - points[i][0], points[i + 1][1] - points[i][1]) < 1e-6) continue;
    contours.push(capsuleContour(points[i], points[i + 1], radii[i], radii[i + 1]));
  }
  return contours;
}

function strokeContours(stroke, mode = OUTLINE_MODE) {
  if (mode === "classic") return classicCapsuleContours(stroke);
  const contours = [];
  for (const c of strokeCapsules(stroke)) {
    if (Math.hypot(c.x1 - c.x0, c.y1 - c.y0) < 1e-6) contours.push(circleContour([c.x0, c.y0], c.r0));
    else contours.push(capsuleContour([c.x0, c.y0], [c.x1, c.y1], c.r0, c.r1));
  }
  return contours;
}

// 路径坐标的紧凑写法：两位小数、省略前导零（SVG 允许写 ".5"）
function fmtGeo(value) {
  let text = value.toFixed(2);
  if (text.endsWith("0")) text = text.replace(/\.?0+$/, "");
  if (text === "" || text === "-" || text === "-0") return "0";
  if (text.startsWith("0.")) return text.slice(1);
  if (text.startsWith("-0.")) return "-" + text.slice(2);
  return text;
}

// 数字之间可以省掉空格：后一个数字带负号时不留分隔
function numberText(...values) {
  let text = "";
  for (const value of values) {
    const token = fmtGeo(value);
    if (text && !token.startsWith("-")) text += " ";
    text += token;
  }
  return text;
}

// 把一笔的胶囊轮廓拼成一条 path：相对坐标 + 两位小数，每 16 段绝对重锚一次，
// 免得增量的四舍五入沿长笔画一路累积。
// 旧的绝对坐标写法（三位小数），与 --outline classic 的导出保持一致
function classicPathData(contours) {
  const subpaths = [];
  for (const contour of contours) {
    if (!contour.length) continue;
    let d = `M ${fmt(contour[0][0])} ${fmt(contour[0][1])}`;
    for (let i = 1; i < contour.length; i++) d += ` L ${fmt(contour[i][0])} ${fmt(contour[i][1])}`;
    subpaths.push(d + " Z");
  }
  return subpaths.join(" ");
}

function svgPathData(contours, mode = OUTLINE_MODE) {
  if (mode === "classic") return classicPathData(contours);
  const parts = [];
  let cursor = null;
  contours.forEach((contour, index) => {
    if (!contour.length) return;
    const start = contour[0];
    if (!cursor || index % 16 === 0) parts.push("M" + numberText(start[0], start[1]));
    else parts.push("m" + numberText(start[0] - cursor[0], start[1] - cursor[1]));
    let previous = start;
    for (let i = 1; i < contour.length; i++) {
      parts.push("l" + numberText(contour[i][0] - previous[0], contour[i][1] - previous[1]));
      previous = contour[i];
    }
    parts.push("z");
    cursor = start;
  });
  return parts.join("");
}

const isHighlighter = s => s.penType === 5 || s.opacity < 1.0;
const colorHex = c => "#" + c.map(v => v.toString(16).padStart(2, "0")).join("");

/* 图层绘制顺序：按 layers（下 -> 上）依次分组，隐藏图层整体跳过；
   同一图层内仍然是荧光笔先画、不透明笔迹后画，与旧版单图层行为一致。 */
function strokesInPaintOrder(page) {
  const layers = page.layers && page.layers.length ? page.layers : null;
  const byLayer = layers ? layers.map(() => []) : null;
  const rest = [];
  for (const s of page.strokes) {
    const i = s.layerIndex;
    if (byLayer && Number.isInteger(i) && byLayer[i]) byLayer[i].push(s); else rest.push(s);
  }
  const out = [];
  const append = list => {
    for (const s of list.slice().sort((a, b) => (isHighlighter(a) ? 0 : 1) - (isHighlighter(b) ? 0 : 1))) out.push(s);
  };
  if (byLayer) for (let i = 0; i < layers.length; i++) if (layers[i].visible) append(byLayer[i]);
  append(rest);
  return out;
}

/* ---------- 背景网格 ---------- */
const GRID_COLOR = "#dddddd";
const GRID_LINE_WIDTH = 0.8, DOT_RADIUS = 1.3;
const BACKGROUND_GRIDS = {
  base2: { type: "grid",   spacing: 101.0, x0: 102, y0: 101 },
  base3: { type: "grid",   spacing: 58.3,  x0: 62,  y0: 59 },
  base4: { type: "hlines", spacing: 75.0,  x0: 0,   y0: 71 },
  base5: { type: "hlines", spacing: 47.0,  x0: 0,   y0: 47 },
  base6: { type: "dots",   spacing: 33.0,  x0: 18,  y0: 17 },
};

function gridSvg(spec, width, height) {
  const els = [];
  const { type, spacing, x0, y0 } = spec;
  if (type === "hlines" || type === "grid") {
    for (let y = y0; y < height; y += spacing)
      els.push(`<line x1="0" y1="${fmt(y)}" x2="${fmt(width)}" y2="${fmt(y)}" stroke="${GRID_COLOR}" stroke-width="${GRID_LINE_WIDTH}"/>`);
  }
  if (type === "grid") {
    for (let x = x0; x < width; x += spacing)
      els.push(`<line x1="${fmt(x)}" y1="0" x2="${fmt(x)}" y2="${fmt(height)}" stroke="${GRID_COLOR}" stroke-width="${GRID_LINE_WIDTH}"/>`);
  } else if (type === "dots") {
    for (let y = y0; y < height; y += spacing)
      for (let x = x0; x < width; x += spacing)
        els.push(`<circle cx="${fmt(x)}" cy="${fmt(y)}" r="${DOT_RADIUS}" fill="${GRID_COLOR}"/>`);
  }
  return els;
}

/* ---------- 页面构建 ---------- */
function pageColor(v) {
  const c = v >>> 0;
  return [(c >> 16) & 0xFF, (c >> 8) & 0xFF, c & 0xFF];
}

function parseTextElement(el, width, height) {
  const html = el.html || "";
  const scale = el.scale || 1.0;
  let srcDpi = 400;
  try { srcDpi = parseInt(JSON.parse(el.data1 || "{}").sourceDpi) || 400; } catch (e) {}
  const lines = [];
  for (const lineHtml of html.split("<br>")) {
    const m = /<font color\s*=\s*"#([0-9a-fA-F]+)">.*?<hw_font size\s*=\s*"([^"]+)">([\s\S]*?)<\/hw_font>/.exec(lineHtml);
    if (!m) continue;
    const col = m[1], size = parseFloat(m[2]);
    const text = m[3].replace(/<[^>]+>/g, "").replace(/&#x([0-9a-fA-F]+);/g, (_, h) => String.fromCodePoint(parseInt(h, 16))).replace(/&#(\d+);/g, (_, d) => String.fromCodePoint(+d));
    const a = col.length >= 8 ? parseInt(col.slice(0, 2), 16) : 255;
    if (a < 128) continue;
    const r = col.length >= 6 ? parseInt(col.slice(2, 4), 16) : 0;
    const g = col.length >= 6 ? parseInt(col.slice(4, 6), 16) : 0;
    const b = col.length >= 6 ? parseInt(col.slice(6, 8), 16) : 0;
    const fontPx = size * scale * srcDpi / 24;
    lines.push({ text, r, g, b, fs: fontPx });
  }
  if (!lines.length) return null;
  return {
    lines,
    x: Math.max(0, (el.positionX || 0) * width),
    y: Math.max(0, (el.positionY || 0) * height),
    width: (el.width || 1) * width,
    height: (el.height || 1) * height,
  };
}

/* ---------- 图层元数据（hinote_1.0.6 多图层） ---------- */
// 笔记/页面 data1 里的图层相关字段都是「JSON 字符串里的 JSON 字符串」（双重编码），
// 统一用这里的安全解析，任何一层坏掉都不影响旧格式。
function safeJson(text) {
  if (typeof text !== "string" || !text) return null;
  try { return JSON.parse(text); } catch (e) { return null; }
}
function jsonArrayOf(text) {
  const v = typeof text === "string" ? safeJson(text) : text;
  return Array.isArray(v) ? v : [];
}
// canvasLayerList / bindLayerInfos -> { layerId: {name, visible, locked, isDelete} }
function layerInfosFromList(list) {
  const map = {};
  for (const info of list) {
    if (!info || typeof info !== "object") continue;
    const id = String(info.layerId ?? "0");
    map[id] = {
      id,
      name: typeof info.name === "string" && info.name ? info.name : "",
      visible: (info.visibleStatus ?? 1) !== 0,
      locked: !!info.lockStatus,
      isDelete: !!info.isDelete,
    };
  }
  return map;
}
// 笔记级 data1 -> { order: [layerId...]（下 -> 上）, infos: {...} }
function parseNoteLayerMeta(noteData1) {
  const d1 = safeJson(noteData1) || {};
  const infos = layerInfosFromList(jsonArrayOf(d1.canvasLayerList));
  const ordered = jsonArrayOf(d1.layerOrderedInfo).map(String);
  const order = [], seen = new Set();
  for (const id of ordered) {
    if (id && !seen.has(id)) { seen.add(id); order.push(id); }
  }
  // layerOrderedInfo 缺失/不全时，用 canvasLayerList 的声明顺序补齐
  for (const id in infos) {
    if (!seen.has(id)) { seen.add(id); order.push(id); }
  }
  return { order, infos };
}
// 图层显示名：内置默认图层固定为「默认图层」，其余按最顶层序号回退为「图层 n」
const defaultLayerName = (id, index) => id === "0" ? "Default layer" : `Layer ${index}`;

// 解析某一页的图层顺序，并把 layerIndex 写回每条笔画。
// 顺序规则：bindLayerIds（页面绑定，下 -> 上）优先，否则用笔记级 layerOrderedInfo；
// 笔画里出现但元数据缺失的图层追加到最顶层，保证任何笔画都不会被丢掉。
function resolvePageLayers(noteMeta, pageData, strokes, layerName) {
  const d1 = safeJson(pageData.data1) || {};
  const bindIds = jsonArrayOf(d1.bindLayerIds).map(String);
  const infos = { ...((noteMeta && noteMeta.infos) || {}), ...layerInfosFromList(jsonArrayOf(d1.bindLayerInfos)) };
  const order = [], seen = new Set();
  const push = id => { if (id && !seen.has(id)) { seen.add(id); order.push(id); } };
  if (bindIds.length) {
    for (const id of bindIds) if (!infos[id] || !infos[id].isDelete) push(id);
  } else {
    for (const id of ((noteMeta && noteMeta.order) || [])) if (!infos[id] || !infos[id].isDelete) push(id);
  }
  for (const s of strokes) push(s.layer || "0");
  if (!order.length) push("0");   // 旧格式：只有默认图层

  const layers = order.map((id, index) => {
    const info = infos[id];
    return {
      id,
      name: (info && info.name) || layerName(id, index),
      visible: info ? info.visible : true,
      locked: info ? info.locked : false,
      count: 0,
    };
  });
  const layerIndex = {};
  layers.forEach((l, i) => { layerIndex[l.id] = i; });
  for (const s of strokes) {
    const i = layerIndex[s.layer || "0"];
    s.layerIndex = i;
    layers[i].count++;
  }
  return layers;
}

// 旧格式（无任何图层元数据）等价于只有默认图层
async function buildPage(pageData, files, bkgMap, noteLayers, options) {
  const ratio = Number.isFinite(pageData.pageRatio) && pageData.pageRatio >= .01 && pageData.pageRatio <= 10 ? pageData.pageRatio : .706;
  // 笔迹坐标系水平宽度恒为 1000；横向时 height=1000*ratio（长边水平），
  // 纵向时 height=1000/ratio。横向若取 width=1000/ratio 会让笔迹只占 70%≈2/3。
  const width = 1000.0;
  let height;
  if (pageData.pageOrientation === 1) {
    height = 1000.0 * ratio;   // 横向：长边水平 1000，垂直=1000*ratio
  } else {
    height = 1000.0 / ratio;   // 纵向：水平 1000，垂直=1000/ratio
  }
  const images = [], texts = [];
  let pdfText = [];

  // 背景：PDF 导入页（bkgAttachmentId -> *_pdf）或图像导入页（-> *_image）。
  // 解析为满页 JPEG，插入 images 首位（先绘制=最底层），笔迹/文本叠在其上。
  const bkgId = pageData.bkgAttachmentId || "";
  if (bkgId && bkgMap && bkgMap[bkgId]) {
    const bkgName = bkgMap[bkgId];
    const entry = files[bkgName];
    if (entry) {
      const d = await entry.bytes();
      let bd = null, bm = null;
      if (bkgName.endsWith("_pdf")) {
        const idx = pageData.bkgAttachmentIndex || 0;
        const pdf = await options.pdfDocument(entry, d);
        const result = pdf && await renderPdfPage(pdf, idx, width, height);
        if (result) {
          pdfText = result.text;
          images.push({ data: result.data, mime: "image/jpeg", x: result.x, y: result.y, width: result.width, height: result.height, angle: 0 });
        }
      } else if (bkgName.endsWith("_image")) {
        if (d[0] === 0xFF && d[1] === 0xD8) { bd = d; bm = "image/jpeg"; }
        else if (d[0] === 0x89 && d[1] === 0x50) { bd = d; bm = "image/png"; }
      }
      if (bd) images.push({ data: bd, mime: bm, x: 0, y: 0, width, height, angle: 0 });
    }
  }

  const els = (pageData.pageElement || []).slice().sort((a, b) => (a.positionZ || 0) - (b.positionZ || 0));
  for (const el of els) {
    if (el.elementType === 1) {
      const short = (el.filePath || "").split(/[\\/]/).pop();
      const entry = files[short];
      if (!entry) continue;
      const data = await entry.bytes();
      let mime = null;
      if (data[0] === 0xFF && data[1] === 0xD8) mime = "image/jpeg";
      else if (data[0] === 0x89 && data[1] === 0x50) mime = "image/png";
      if (!mime) continue;
      images.push({
        data, mime,
        x: (el.positionX || 0) * width, y: (el.positionY || 0) * height,
        width: (el.width || 1) * width, height: (el.height || 1) * height,
        angle: el.angle || 0,
      });
    } else if (el.elementType === 0) {
      const t = parseTextElement(el, width, height);
      if (t) texts.push(t);
    }
  }
  const strokes = [], tapes = [];
  let isInfinite = false;
  for (const att of (pageData.attachment || [])) {
    const short = (att.filePath || "").split(/[\\/]/).pop();
    const entry = files[short];
    if (!entry) continue;
    const data = await entry.bytes();
    const magic = new TextDecoder().decode(data.subarray(0, 12));
    if (magic === "PENCILENGINE") strokes.push(...parsePencilEngine(data, tapes));
    if (magic === "PENKITINFENG") isInfinite = true;
  }
  const layers = resolvePageLayers(noteLayers, pageData, strokes.concat(tapes), options.layerName);
  return {
    name: "page-" + (pageData.pageNumber || 0),
    number: pageData.pageNumber || 0,
    width, height,
    isLandscape: width > height,
    background: pageColor(pageData.pageColor ?? -1),
    backgroundTemplate: pageData.background || "",
    strokes, tapes, images, texts, layers, isInfinite, pdfText,
  };
}

/* ---------- SVG 生成 ---------- */
const NOTE_FONT = "Arial, 'Microsoft YaHei', 'PingFang SC', sans-serif";
// Match the Python exporter: use a shared tangent at each sample and limit
// its length to the shorter adjacent interval to avoid loops after long jumps.
function bezierHandles(points) {
  return points.map(([x, y], i) => {
    const prev = points[i - 1], next = points[i + 1];
    if (!prev) return [(next[0] - x) / 3, (next[1] - y) / 3];
    if (!next) return [(x - prev[0]) / 3, (y - prev[1]) / 3];
    const dx = next[0] - prev[0], dy = next[1] - prev[1];
    const limit = Math.min(Math.hypot(x - prev[0], y - prev[1]), Math.hypot(next[0] - x, next[1] - y));
    const scale = Math.min(1 / 6, limit / (3 * Math.hypot(dx, dy) || 1));
    return [dx * scale, dy * scale];
  });
}

function splitCubic([p, a, b, q], t) {
  const mix = (u, v) => [u[0] + (v[0] - u[0]) * t, u[1] + (v[1] - u[1]) * t];
  const pa = mix(p, a), ab = mix(a, b), bq = mix(b, q);
  const left = mix(pa, ab), right = mix(ab, bq), mid = mix(left, right);
  return [[p, pa, left, mid], [mid, right, bq, q]];
}

// SVG and PDF both use constant-width paths. Split only where pressure changes.
function bezierStroke(stroke) {
  const { points, pressures } = cleanStrokeSamples(stroke);
  if (!points.length) return null;
  const widths = pressures.map(p => strokeWidth(stroke, p));
  if (points.length === 1) return { dot: points[0], radius: widths[0] / 2 };
  const handles = bezierHandles(points), runs = [];
  const tolerance = 0.03, maxSteps = 32;
  let run;
  for (let i = 0; i + 1 < points.length; i++) {
    const p = points[i], q = points[i + 1], h = handles[i], k = handles[i + 1];
    let rest = [p, [p[0] + h[0], p[1] + h[1]], [q[0] - k[0], q[1] - k[1]], q];
    const delta = widths[i + 1] - widths[i];
    const chord = Math.hypot(q[0] - p[0], q[1] - p[1]);
    const steps = Math.max(1, Math.min(maxSteps, Math.ceil(Math.min(Math.abs(delta) / 2, chord) / tolerance)));
    for (let j = 0; j < steps; j++) {
      let part = rest;
      if (j + 1 < steps) [part, rest] = splitCubic(rest, 1 / (steps - j));
      const width = widths[i] + delta * ((delta > 0 ? j + 1 : j) / steps);
      if (!run || Math.abs(width - run.width) > tolerance) {
        run = { width, curves: [] };
        runs.push(run);
      }
      run.curves.push(part);
    }
  }
  return { runs };
}

function bezierSvg(stroke, shape) {
  const color = colorHex(stroke.color), opacity = fmt(stroke.opacity);
  if (shape.dot) {
    const [x, y] = shape.dot;
    return `<circle cx="${fmtGeo(x)}" cy="${fmtGeo(y)}" r="${fmtGeo(shape.radius)}" fill="${color}" fill-opacity="${opacity}"/>`;
  }
  const attrs = `fill="none" stroke="${color}" stroke-linecap="round" stroke-linejoin="round"`;
  const paths = shape.runs.map(({ width, curves }) => {
    let d = "M" + numberText(...curves[0][0]);
    for (const [, a, b, end] of curves) d += "C" + numberText(...a, ...b, ...end);
    const style = shape.runs.length === 1 ? ` ${attrs} stroke-opacity="${opacity}"` : "";
    return `<path${style} stroke-width="${fmtGeo(width)}" d="${d}"/>`;
  });
  // Apply transparency once to the complete pen stroke, not to each pressure run.
  return paths.length === 1 ? paths[0] : `<g ${attrs} opacity="${opacity}">${paths.join("")}</g>`;
}

function bezierPdf(stroke, shape, height) {
  const rgb = stroke.color.map(c => fmt(c / 255)).join(" ");
  const xy = ([x, y]) => `${fmtGeo(x)} ${fmtGeo(height - y)}`;
  if (shape.dot) {
    // A zero-length subpath with a round cap paints a disk (PDF 32000, 8.4.3.3).
    const point = xy(shape.dot);
    return `${rgb} RG 1 J ${fmtGeo(2 * shape.radius)} w ${point} m ${point} l S`;
  }
  const commands = [`${rgb} RG 1 J 1 j`];
  for (const { width, curves } of shape.runs) {
    commands.push(`${fmtGeo(width)} w ${xy(curves[0][0])} m`);
    for (const [, a, b, end] of curves) commands.push(`${xy(a)} ${xy(b)} ${xy(end)} c`);
    commands.push("S");
  }
  return commands.join("\n");
}

/* ---------- Tape: shared geometry for hit tests, previews and vector export ---------- */
function checkedTapeMode(value = "show") {
  if (!["show", "border", "hide"].includes(value)) throw new TypeError("tapeMode must be show, border or hide");
  return value;
}

function visibleTapes(page, mode) {
  if (mode === "hide" || !page.tapes?.length) return [];
  return page.tapes.map((tape, index) => ({ tape, index }))
    .filter(({ tape }) => page.layers?.[tape.layerIndex]?.visible !== false)
    .sort((a, b) => a.tape.layerIndex - b.tape.layerIndex);
}

function hitTestTape(page, x, y) {
  for (const { tape, index } of visibleTapes(page, "show").reverse()) {
    const { points, shape, baseWidth } = tape;
    let inside = false;
    for (let i = 0; i < points.length; i++) {
      const [ax, ay] = points[i], [bx, by] = points[(i + 1) % points.length];
      const dx = bx - ax, dy = by - ay;
      if (shape === "rect") {
        if ((ay > y) !== (by > y) && x < ax + (y - ay) * dx / dy) inside = !inside;
      } else if (i + 1 < points.length) {
        const t = Math.max(0, Math.min(1, ((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy || 1)));
        if (Math.hypot(x - ax - t * dx, y - ay - t * dy) <= baseWidth / 2) return index;
      }
    }
    if (inside) return index;
  }
  return -1;
}

const TAPE_EDGE = 1.5;
function tapeBounds(tape, page) {
  const pad = tape.shape === "rect" ? TAPE_EDGE : tape.baseWidth / 2;
  const xs = tape.points.map(p => p[0]), ys = tape.points.map(p => p[1]);
  return [Math.max(0, Math.min(...xs) - pad), Math.max(0, Math.min(...ys) - pad),
    Math.min(page.width, Math.max(...xs) + pad), Math.min(page.height, Math.max(...ys) + pad)];
}

// The print repeats in page space, not along the stroke. Reuse one small tile
// rather than expanding every mark into a page-sized list of polygons.
function tapeTile(pattern) {
  if (pattern === 2) return { size: 16, paths: [8, 24].map(d => [
    [d - 1, 0], [d + 1, 0], [d - 15, 16], [d - 17, 16],
  ]) };
  if (pattern !== 1) return null;
  const paths = [];
  for (let row = 0; row < 2; row++) for (let col = 0; col < 2; col++) {
    const radius = row === col ? 2.3 : 4;
    const polygon = [];
    for (let k = 0; k < 10; k++) {
      const angle = k * Math.PI / 5, r = k % 2 ? radius * .382 : radius;
      polygon.push([col * 15 + 6 + r * Math.sin(angle), row * 15 + 5 - r * Math.cos(angle)]);
    }
    paths.push(polygon);
  }
  return { size: 30, paths };
}

function tapeSvg(tape, page, index, mode, patterns) {
  const color = colorHex(tape.color), id = `tape-${index}`;
  const rect = tape.shape === "rect";
  const d = "M" + tape.points.map(p => numberText(...p)).join("L") + (rect ? "Z" : "");
  const shape = (paint, width) => width
    ? `<path d="${d}" fill="none" stroke="${paint}" stroke-width="${fmt(width)}" stroke-linecap="round" stroke-linejoin="round"/>`
    : `<path d="${d}" fill="${paint}"/>`;
  const width = rect ? 0 : tape.baseWidth;
  if (mode === "border") {
    if (rect) return shape(color, TAPE_EDGE);
    if (width <= TAPE_EDGE * 2) return shape(color, width);
    // A luminance mask removes the complete inner stroke, even at crossings.
    return `<mask id="${id}" maskUnits="userSpaceOnUse" x="0" y="0" width="${page.width}" height="${page.height}">` +
      shape("white", width) + shape("black", width - TAPE_EDGE * 2) + `</mask>` +
      `<rect width="100%" height="100%" fill="${color}" mask="url(#${id})"/>`;
  }
  let body = shape(color, width);
  const tile = tapeTile(tape.pattern);
  if (tile) {
    const key = `print-${tape.pattern}`;
    if (!patterns.has(key)) {
      patterns.add(key);
      body += `<pattern id="${key}" width="${tile.size}" height="${tile.size}" patternUnits="userSpaceOnUse">` +
        `<path d="${classicPathData(tile.paths)}" fill="white"/></pattern>`;
    }
    body += shape(`url(#${key})`, width);
  }
  return body;
}

function pdfPolyline(points) {
  return points.map(([x, y], i) => `${fmtGeo(x)} ${fmtGeo(y)} ${i ? "l" : "m"}`).join("\n");
}

async function appendPdfTapes(page, mode, cmds, addStream, states) {
  const patterns = new Map();
  for (const { tape, index } of visibleTapes(page, mode)) {
    const rgb = tape.color.map(c => fmt(c / 255)).join(" ");
    const rect = tape.shape === "rect", fill = rect && mode !== "border";
    const width = rect ? TAPE_EDGE : tape.baseWidth;
    const path = pdfPolyline(tape.points) + (rect ? " h" : "");
    const paint = fill ? `${path} f` : `1 J 1 j ${fmt(width)} w\n${path} S`;
    cmds.push("q", `1 0 0 -1 0 ${fmt(page.height)} cm`);
    if (mode === "border" && !rect && width > 2 * TAPE_EDGE) {
      const box = `0 0 ${fmt(page.width)} ${fmt(page.height)}`;
      const id = await addStream(`1 g ${box} re f 0 G 1 J 1 j ${fmt(width - 2 * TAPE_EDGE)} w\n${path} S`,
        ` /Type /XObject /Subtype /Form /BBox [${box}]` +
        " /Group << /S /Transparency /CS /DeviceGray /I true >> /Resources << >>");
      states.push(`/Tape${index} << /Type /ExtGState /SMask << /S /Luminosity /G ${id} 0 R >> >>`);
      cmds.push(`/Tape${index} gs`);
    }
    cmds.push(`${rgb} ${fill ? "rg" : "RG"}`, paint);
    const tile = mode === "show" && tapeTile(tape.pattern);
    if (tile) {
      const key = `/Print${tape.pattern}`;
      if (!patterns.has(key)) {
        const body = tile.paths.map(p => pdfPolyline(p) + " h").join("\n");
        const id = await addStream(`1 g\n${body} f`,
          ` /Type /Pattern /PatternType 1 /PaintType 1 /TilingType 1 /Resources << >>` +
          ` /BBox [0 0 ${tile.size} ${tile.size}] /XStep ${tile.size} /YStep ${tile.size}` +
          ` /Matrix [1 0 0 -1 0 ${fmt(page.height)}]`);
        patterns.set(key, `${key} ${id} 0 R`);
      }
      cmds.push(fill ? `/Pattern cs ${key} scn` : `/Pattern CS ${key} SCN`, paint);
    }
    cmds.push("Q");
  }
  return patterns.size ? ` /Pattern << ${[...patterns.values()].join(" ")} >>` : "";
}

function svgDocument(title, page, mode = OUTLINE_MODE, pixelWidth = page.width, pixelHeight = page.height, tapeMode = "show") {
  const parts = [];
  parts.push(`<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" version="1.1" width="${fmt(pixelWidth)}" height="${fmt(pixelHeight)}" viewBox="0 0 ${fmt(page.width)} ${fmt(page.height)}">`);
  parts.push(`<rect width="${fmt(page.width)}" height="${fmt(page.height)}" fill="${colorHex(page.background)}"/>`);
  const spec = BACKGROUND_GRIDS[page.backgroundTemplate];
  if (spec) parts.push(...gridSvg(spec, page.width, page.height));
  for (const im of page.images) {
    const b64 = base64(im.data);
    let tf = "";
    if (im.angle % 360) {
      const cx = im.x + im.width / 2, cyy = im.y + im.height / 2;
      tf = ` transform="rotate(${fmt(im.angle)} ${fmt(cx)} ${fmt(cyy)})"`;
    }
    parts.push(`<image href="data:${im.mime};base64,${b64}" x="${fmt(im.x)}" y="${fmt(im.y)}" width="${fmt(im.width)}" height="${fmt(im.height)}"${tf}/>`);
  }
  for (const t of page.texts) {
    const tspans = t.lines.map((ln, i) => {
      const by = t.y + ln.fs * (1 + 1.2 * i);
      const x = i === 0 ? t.x : t.x + t.width * 0.02;
      const esc = ln.text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
      return `<tspan x="${fmt(x)}" y="${fmt(by)}" style="fill:rgb(${ln.r},${ln.g},${ln.b});font-size:${fmt(ln.fs)}px">${esc}</tspan>`;
    }).join("");
    parts.push(`<text xml:space="preserve" font-family="${NOTE_FONT}">${tspans}</text>`);
  }
  const ordered = strokesInPaintOrder(page);
  for (const s of ordered) {
    if (mode === "bezier") {
      const shape = bezierStroke(s);
      if (shape) parts.push(bezierSvg(s, shape));
      continue;
    }
    const d = svgPathData(strokeContours(s, mode), mode);
    if (!d) continue;
    parts.push(`<path d="${d}" fill="${colorHex(s.color)}" fill-opacity="${fmt(s.opacity)}"/>`);
  }
  const patterns = new Set();
  for (const { tape, index } of visibleTapes(page, tapeMode)) parts.push(tapeSvg(tape, page, index, tapeMode, patterns));
  parts.push("</svg>");
  return parts.join("\n");
}

/* ============================================================
 * PDF 导出（from-scratch 写入器，与 Python 版一致）
 * 文本经 Canvas 高分辨率栅格后作为图片嵌入（保证中文显示）。
 * ============================================================ */

function jpegSize(data) {
  let off = 2;
  const dv = new DataView(data.buffer, data.byteOffset, data.byteLength);
  while (off + 9 < data.length) {
    if (data[off] !== 0xFF) { off++; continue; }
    const marker = data[off + 1]; off += 2;
    if (marker === 0xD8 || marker === 0xD9 || (marker >= 0xD0 && marker <= 0xD7)) continue;
    const len = dv.getUint16(off, false);
    if ([0xC0,0xC1,0xC2,0xC3,0xC5,0xC6,0xC7,0xC9,0xCA,0xCB,0xCD,0xCE,0xCF].includes(marker)) {
      return { width: dv.getUint16(off + 5, false), height: dv.getUint16(off + 3, false) };
    }
    off += len;
  }
  return { width: 1, height: 1 };
}

/* 使用 pdf.js 渲染 PDF 页面为图像，保持原始宽高比（contain 模式）并居中 */
function pdfTransform([a, b, c, d, e, f], [g, h, i, j, k, l]) {
  return [a*g + c*h, b*g + d*h, a*i + c*j, b*i + d*j, a*k + c*l + e, b*k + d*l + f];
}

async function renderPdfPage(pdf, pageIndex, targetWidth, targetHeight) {
  if (pageIndex < 0 || pageIndex >= pdf.numPages) return null;
  const page = await pdf.getPage(pageIndex + 1);
  const vp = page.getViewport({ scale: 1 });
  const scale = Math.min(targetWidth / vp.width, targetHeight / vp.height);
  const viewport = page.getViewport({ scale });
  const x = (targetWidth - viewport.width) / 2, y = (targetHeight - viewport.height) / 2;
  const canvas = document.createElement("canvas");
  canvas.width = viewport.width; canvas.height = viewport.height;
  await page.render({ canvasContext: canvas.getContext("2d"), viewport }).promise;
  const blob = await new Promise(resolve => canvas.toBlob(resolve, "image/jpeg", 0.92));
  const text = [];
  try {
    const content = await page.getTextContent();
    for (const item of content.items) {
      if (!item.str?.trim()) continue;
      const t = pdfTransform(viewport.transform, item.transform);
      const vertical = content.styles[item.fontName]?.vertical;
      text.push({ text: item.str, x: x + t[4], y: y + t[5],
        width: (vertical ? item.height : item.width) * scale,
        height: Math.hypot(t[2], t[3]), angle: Math.atan2(t[1], t[0]) * 180 / Math.PI + (vertical ? 90 : 0) });
    }
  } catch (err) {
    console.warn("Unable to read PDF background text", err);
  }
  if (!blob) throw new Error("Failed to encode PDF background");
  return { data: new Uint8Array(await blob.arrayBuffer()), x, y, width: viewport.width, height: viewport.height, text };
}

async function imageToRgba(data, mime) {
  const blob = new Blob([data], { type: mime });
  const bmp = await createImageBitmap(blob);
  const cv = document.createElement("canvas");
  cv.width = bmp.width; cv.height = bmp.height;
  const ctx = cv.getContext("2d");
  ctx.drawImage(bmp, 0, 0);
  const id = ctx.getImageData(0, 0, cv.width, cv.height);
  const rgb = new Uint8Array(cv.width * cv.height * 3);
  const alpha = new Uint8Array(cv.width * cv.height);
  let hasAlpha = false;
  for (let i = 0, j = 0; i < id.data.length; i += 4, j++) {
    rgb[j * 3] = id.data[i]; rgb[j * 3 + 1] = id.data[i + 1]; rgb[j * 3 + 2] = id.data[i + 2];
    alpha[j] = id.data[i + 3];
    if (id.data[i + 3] < 255) hasAlpha = true;
  }
  return { width: cv.width, height: cv.height, rgb, alpha: hasAlpha ? alpha : null };
}

// 把文本块栅格为高分辨率 RGBA 图（PDF 中文用）
function rasterizeTextElement(t) {
  const SCALE = 3;
  const lines = t.lines;
  const fs = lines[0].fs;
  const cv = document.createElement("canvas");
  // 高度：最后一行基线 + 一个字体高度的余量
  const contentH = fs * (1 + 1.2 * (lines.length - 1)) + fs * 0.55;
  cv.width = Math.max(2, Math.ceil(t.width * SCALE));
  cv.height = Math.max(2, Math.ceil(contentH * SCALE));
  const ctx = cv.getContext("2d");
  lines.forEach((ln, i) => {
    const by = t.y0local ?? (ln.fs * (1 + 1.2 * i));  // 局部坐标基线
    const baseLocal = ln.fs * (1 + 1.2 * i);
    const x = (i === 0 ? 0 : t.width * 0.02) * SCALE;
    ctx.fillStyle = `rgb(${ln.r},${ln.g},${ln.b})`;
    ctx.font = `${ln.fs * SCALE}px "SimHei","Microsoft YaHei","PingFang SC",sans-serif`;
    ctx.textBaseline = "alphabetic";
    ctx.fillText(ln.text, x, baseLocal * SCALE);
  });
  const id = ctx.getImageData(0, 0, cv.width, cv.height);
  const rgb = new Uint8Array(cv.width * cv.height * 3);
  const alpha = new Uint8Array(cv.width * cv.height);
  for (let i = 0, j = 0; i < id.data.length; i += 4, j++) {
    rgb[j * 3] = id.data[i]; rgb[j * 3 + 1] = id.data[i + 1]; rgb[j * 3 + 2] = id.data[i + 2];
    alpha[j] = id.data[i + 3];
  }
  return { width: cv.width, height: cv.height, rgb, alpha, pageW: t.width, pageH: contentH, pageX: t.x, pageY: t.y };
}

function gridPdfCommands(spec, width, height) {
  const cmds = [];
  const [r, g, b] = [221 / 255, 221 / 255, 221 / 255];
  if (spec.type === "hlines" || spec.type === "grid") {
    cmds.push(`${fmt(r)} ${fmt(g)} ${fmt(b)} RG`, `${GRID_LINE_WIDTH} w`);
    for (let y = spec.y0; y < height; y += spec.spacing) {
      const py = height - y;
      cmds.push(`0 ${fmt(py)} m ${fmt(width)} ${fmt(py)} l S`);
    }
    if (spec.type === "grid") {
      for (let x = spec.x0; x < width; x += spec.spacing)
        cmds.push(`${fmt(x)} 0 m ${fmt(x)} ${fmt(height)} l S`);
    }
  } else if (spec.type === "dots") {
    cmds.push(`${fmt(r)} ${fmt(g)} ${fmt(b)} rg`);
    const side = DOT_RADIUS * 2;
    for (let y = spec.y0; y < height; y += spec.spacing) {
      const py = height - y;
      for (let x = spec.x0; x < width; x += spec.spacing)
        cmds.push(`${fmt(x - DOT_RADIUS)} ${fmt(py - DOT_RADIUS)} ${fmt(side)} ${fmt(side)} re f`);
    }
  }
  return cmds;
}

async function buildPdf(pages, onProgress, mode = OUTLINE_MODE, tapeMode) {
  // 预解码所有图片 + 栅格化所有文本（异步）
  pages = pages.map(page => ({ ...page }));
  for (let pi = 0; pi < pages.length; pi++) {
    const page = pages[pi];
    page._pdfImages = [];
    for (const im of page.images) {
      if (im.mime === "image/jpeg") {
        const { width, height } = jpegSize(im.data);
        page._pdfImages.push({ kind: "jpeg", data: im.data, width, height, x: im.x, y: im.y, w: im.width, h: im.height, angle: im.angle });
      } else if (im.mime === "image/png") {
        const r = await imageToRgba(im.data, im.mime);
        page._pdfImages.push({ kind: "png", ...r, x: im.x, y: im.y, w: im.width, h: im.height, angle: im.angle });
      }
    }
    for (const t of page.texts) {
      const r = rasterizeTextElement(t);
      page._pdfImages.push({ kind: "png", ...r, x: r.pageX, y: r.pageY, w: r.pageW, h: r.pageH, angle: 0, isText: true });
    }
    if (onProgress) await onProgress(60 + Math.round(20 * (pi + 1) / pages.length));
  }

  const objects = [te.encode("<< /Type /Catalog /Pages 2 0 R /Metadata 4 0 R >>"), new Uint8Array(0)];
  // Document info (object 3)
  const now = new Date();
  const isoDate = now.toISOString();
  const ts = "D:" + isoDate.slice(0, 19).replace(/\D/g, "") + "Z";
  objects.push(te.encode(`<< /Title (Hinoter Export) /Author (Hinoter) /Subject (Huawei Hinote Vector Export) /Producer (Hinoter) /Creator (Hinote Vector Export) /CreationDate (${ts}) /ModDate (${ts}) >>`));
  // XMP metadata (object 4)
  const xmp = `<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?>\n<x:xmpmeta xmlns:x="adobe:ns:meta/">\n<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n<rdf:Description rdf:about=""\n xmlns:dc="http://purl.org/dc/elements/1.1/"\n xmlns:xmp="http://ns.adobe.com/xap/1.0/"\n xmlns:pdf="http://ns.adobe.com/pdf/1.3/">\n <dc:title><rdf:Alt><rdf:li xml:lang="x-default">Hinoter Export</rdf:li></rdf:Alt></dc:title>\n <dc:creator><rdf:Seq><rdf:li>Hinoter</rdf:li></rdf:Seq></dc:creator>\n <xmp:CreateDate>${isoDate}</xmp:CreateDate>\n <xmp:ModifyDate>${isoDate}</xmp:ModifyDate>\n <pdf:Producer>Hinoter</pdf:Producer>\n</rdf:Description>\n</rdf:RDF>\n</x:xmpmeta>\n<?xpacket end="w"?>\n`;
  objects.push(u8concat([te.encode(`<< /Type /Metadata /Subtype /XML /Length ${xmp.length} >>\nstream\n`), te.encode(xmp), te.encode("\nendstream")]));
  const pageIds = [];
  const enc = s => te.encode(s);
  async function addStream(text, attributes = "") {
    let bytes = enc(text + "\n");
    if (mode !== "classic" && bytes.length > 256 && typeof CompressionStream === "function") {
      const compressed = await deflate(bytes);
      if (compressed.length < bytes.length) {
        bytes = compressed;
        attributes += " /Filter /FlateDecode";
      }
    }
    objects.push(u8concat([enc(`<< /Length ${bytes.length}${attributes} >>\nstream\n`), bytes, enc("\nendstream")]));
    return objects.length;
  }

  for (let pi = 0; pi < pages.length; pi++) {
    const page = pages[pi];
    const imageIds = {}, opacityIds = {};
    // 图片 XObject
    for (let idx = 0; idx < page._pdfImages.length; idx++) {
      const im = page._pdfImages[idx];
      if (im.kind === "jpeg") {
        imageIds[idx] = objects.length + 1;
        objects.push(u8concat([
          enc(`<< /Type /XObject /Subtype /Image /Width ${im.width} /Height ${im.height} /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length ${im.data.length} >>\nstream\n`),
          im.data, enc("\nendstream")
        ]));
      } else {
        let smask = "";
        if (im.alpha) {
          const compA = await deflate(im.alpha);
          const alphaId = objects.length + 1;
          objects.push(u8concat([
            enc(`<< /Type /XObject /Subtype /Image /Width ${im.width} /Height ${im.height} /ColorSpace /DeviceGray /BitsPerComponent 8 /Filter /FlateDecode /Length ${compA.length} >>\nstream\n`),
            compA, enc("\nendstream")
          ]));
          smask = ` /SMask ${alphaId} 0 R`;
        }
        const compR = await deflate(im.rgb);
        imageIds[idx] = objects.length + 1;
        objects.push(u8concat([
          enc(`<< /Type /XObject /Subtype /Image /Width ${im.width} /Height ${im.height} /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode /Length ${compR.length}${smask} >>\nstream\n`),
          compR, enc("\nendstream")
        ]));
      }
    }
    for (const op of new Set(page.strokes.map(s => s.opacity))) {
      opacityIds[op] = objects.length + 1;
      objects.push(enc(`<< /Type /ExtGState /CA ${fmt(op)} /ca ${fmt(op)} >>`));
    }

    // 内容流
    const [br, bg, bb] = page.background.map(c => c / 255);
    const cmds = [`${fmt(br)} ${fmt(bg)} ${fmt(bb)} rg`, `0 0 ${fmt(page.width)} ${fmt(page.height)} re f`];
    const spec = BACKGROUND_GRIDS[page.backgroundTemplate];
    if (spec) cmds.push(...gridPdfCommands(spec, page.width, page.height));
    // 图片（背景图 + 文本图）
    for (let idx = 0; idx < page._pdfImages.length; idx++) {
      const im = page._pdfImages[idx];
      const angle = -im.angle * Math.PI / 180;
      const cos = Math.cos(angle), sin = Math.sin(angle);
      const cx = im.x + im.w / 2, cyy = page.height - im.y - im.h / 2;
      cmds.push("q",
        `1 0 0 1 ${fmt(cx)} ${fmt(cyy)} cm`,
        `${fmt(cos)} ${fmt(sin)} ${fmt(-sin)} ${fmt(cos)} 0 0 cm`,
        `${fmt(im.w)} 0 0 ${fmt(im.h)} ${fmt(-im.w / 2)} ${fmt(-im.h / 2)} cm`,
        `/Im${idx} Do`, "Q");
    }
    // 笔迹（按图层自下而上；层内荧光笔先画，隐藏图层跳过）
    const ordered = strokesInPaintOrder(page);
    const forms = [];
    cmds.push("q");
    for (const s of ordered) {
      if (mode === "bezier") {
        const shape = bezierStroke(s);
        if (!shape) continue;
        const ink = bezierPdf(s, shape, page.height);
        cmds.push("q", `/GS${fmt(s.opacity).replace(".", "_")} gs`);
        if (s.opacity < 1 && shape.runs?.length > 1) {
          // Composite the overlapping round caps before applying opacity.
          const id = await addStream(ink,
            ` /Type /XObject /Subtype /Form /BBox [0 0 ${fmt(page.width)} ${fmt(page.height)}]` +
            " /Group << /S /Transparency /I true >> /Resources << >>");
          const name = `/Ink${forms.length}`;
          forms.push(`${name} ${id} 0 R`);
          cmds.push(`${name} Do`);
        } else cmds.push(ink);
        cmds.push("Q");
        continue;
      }
      const contours = strokeContours(s, mode);
      if (!contours.length) continue;
      const [r, g, b] = s.color.map(c => c / 255);
      cmds.push(`${fmt(r)} ${fmt(g)} ${fmt(b)} rg`);
      cmds.push(`/GS${fmt(s.opacity).replace(".", "_")} gs`);
      // 与 SVG 侧同口径：classic 保留三位小数，compact 用两位
      const pc = v => (+v).toFixed(mode === "classic" ? 3 : 2).replace(/\.?0+$/, "");
      for (const contour of contours) {
        cmds.push(`${pc(contour[0][0])} ${pc(page.height - contour[0][1])} m`);
        for (let i = 1; i < contour.length; i++)
          cmds.push(`${pc(contour[i][0])} ${pc(page.height - contour[i][1])} l`);
        cmds.push("h");
      }
      cmds.push("f");
    }
    cmds.push("Q");
    const tapeStates = [];
    const patterns = await appendPdfTapes(page, tapeMode, cmds, addStream, tapeStates);
    const contentId = await addStream(cmds.join("\n")), pageId = contentId + 1;
    const xobjs = Object.entries(imageIds).map(([i, id]) => `/Im${i} ${id} 0 R`).concat(forms).join(" ");
    const states = Object.entries(opacityIds).map(([o, id]) => `/GS${fmt(+o).replace(".", "_")} ${id} 0 R`).concat(tapeStates).join(" ");
    objects.push(enc(
      `<< /Type /Page /Parent 2 0 R /MediaBox [0 0 ${fmt(page.width)} ${fmt(page.height)}] ` +
      `/Contents ${contentId} 0 R /Resources << /XObject << ${xobjs} >> /ExtGState << ${states} >>${patterns} >> >>`
    ));
    pageIds.push(pageId);
    if (onProgress) await onProgress(80 + Math.round(18 * (pi + 1) / pages.length));
  }

  objects[1] = enc(`<< /Type /Pages /Kids [${pageIds.map(id => id + " 0 R").join(" ")}] /Count ${pageIds.length} >>`);

  // 组装 + xref
  const out = [enc("%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")];
  const offsets = [0];
  let xrefPos = out[0].length;
  const endObject = enc("\nendobj\n");
  objects.forEach((obj, i) => {
    const header = enc(`${i + 1} 0 obj\n`);
    offsets.push(xrefPos);
    out.push(header, obj, endObject);
    xrefPos += header.length + obj.length + endObject.length;
  });
  out.push(enc(`xref\n0 ${objects.length + 1}\n0000000000 65535 f \n`));
  for (let i = 1; i < offsets.length; i++)
    out.push(enc(String(offsets[i]).padStart(10, "0") + " 00000 n \n"));
  out.push(enc(`trailer\n<< /Size ${objects.length + 1} /Root 1 0 R /Info 3 0 R >>\nstartxref\n${xrefPos}\n%%EOF\n`));
  return u8concat(out);
}

/* ---------- ZIP 写出（存储方式，供 SVG 打包下载） ---------- */
const CRC_TABLE = (() => {
  const t = new Uint32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xEDB88320 ^ (c >>> 1) : c >>> 1;
    t[n] = c >>> 0;
  }
  return t;
})();
function crc32(bytes) {
  let c = 0xFFFFFFFF;
  for (let i = 0; i < bytes.length; i++) c = CRC_TABLE[(c ^ bytes[i]) & 0xFF] ^ (c >>> 8);
  return (c ^ 0xFFFFFFFF) >>> 0;
}
function buildZip(entries) {
  // entries: [{name, data:Uint8Array}]，全部 stored
  const enc = new TextEncoder();
  const parts = [], central = [];
  let offset = 0;
  const push16 = v => { const b = new Uint8Array(2); new DataView(b.buffer).setUint16(0, v, true); return b; };
  const push32 = v => { const b = new Uint8Array(4); new DataView(b.buffer).setUint32(0, v, true); return b; };
  for (const e of entries) {
    const name = enc.encode(e.name);
    const crc = crc32(e.data);
    const local = u8concat([
      push32(0x04034b50), push16(20), push16(0x800), push16(0), push16(0), push16(0),
      push32(crc), push32(e.data.length), push32(e.data.length),
      push16(name.length), push16(0), name, e.data
    ]);
    central.push({ name, crc, size: e.data.length, offset });
    parts.push(local);
    offset += local.length;
  }
  const cdStart = offset;
  for (const c of central) {
    const record = u8concat([
      push32(0x02014b50), push16(20), push16(20), push16(0x800), push16(0), push16(0), push16(0),
      push32(c.crc), push32(c.size), push32(c.size),
      push16(c.name.length), push16(0), push16(0), push16(0), push16(0), push32(0), push32(c.offset), c.name
    ]);
    parts.push(record);
    offset += record.length;
  }
  const cdSize = offset - cdStart;
  parts.push(u8concat([
    push32(0x06054b50), push16(0), push16(0), push16(central.length), push16(central.length),
    push32(cdSize), push32(cdStart), push16(0)
  ]));
  return u8concat(parts);
}


function isPenkit(data) {
  const s = new TextDecoder("ascii").decode(data.subarray(0, 12));
  return s === PENKIT_MAGIC;
}

function parsePenkitHeader(data) {
  if (data.length < 52 || !isPenkit(data)) return null;
  const dv = new DataView(data.buffer, data.byteOffset, data.byteLength);
  const u32 = o => dv.getUint32(o, false);

  return {
    blockType: u32(12),
    flags: u32(16),
    blockIdHigh: u32(20),
    blockIdLow: u32(24),
    dataLength: u32(36),
    strokeCount: u32(44),
  };
}

function decodePenkitStrokes(data) {
  const dv = new DataView(data.buffer, data.byteOffset, data.byteLength);
  const f32 = o => dv.getFloat32(o, false);
  const u32 = o => dv.getUint32(o, false);
  const strokes = [];
  const HEADER = 52;
  const descriptorSize = 48;
  const stride = 28;
  const header = parsePenkitHeader(data);
  if (!header || header.blockType !== 1) return strokes;

  // Per stroke: 48-byte descriptor, [count, 28], 32 bytes (2 floats, bbox,
  // sequence, 0xFFFFFFFF), 0x01, style (16 bytes in early samples, 20 from
  // infinite_1.0.2 on), then count x 28-byte points [x, y, elapsed, pressure, ...].
  const walk = styleSize => {
    let o = HEADER;
    for (let i = 0; i < header.strokeCount; i++) {
      const t = o + descriptorSize;
      const styleAt = t + 41;
      if (styleAt + styleSize > data.length) return -1;
      const n = u32(t);
      const end = styleAt + styleSize + n * stride;
      if (u32(t + 4) !== stride || u32(o + 12) !== n * stride || u32(t + 36) !== 0xFFFFFFFF ||
          data[styleAt - 1] !== 1 || end > data.length) return -1;
      o = end;
    }
    for (let i = o; i < data.length; i++) if (data[i] !== 0) return -1;
    return o;
  };
  const styleSize = [20, 16].find(size => walk(size) >= 0);
  if (styleSize === undefined) return strokes;
  let off = HEADER;

  for (let strokeIndex = 0; strokeIndex < header.strokeCount; strokeIndex++) {
    const tableAt = off + descriptorSize;
    const count = u32(tableAt);
    const bbox = [f32(tableAt + 16), f32(tableAt + 20), f32(tableAt + 24), f32(tableAt + 28)];
    const styleAt = tableAt + 41;
    const penType = u32(styleAt);
    const baseWidth = f32(styleAt + 4);
    const abgr = u32(styleAt + 8);
    const styleOpacity = f32(styleAt + 12);
    // colours are 0xAABBGGRR (0xFF0000FF renders red in the app)
    const color = [abgr & 0xFF, (abgr >>> 8) & 0xFF, (abgr >>> 16) & 0xFF];
    const opacity = ((abgr >>> 24) & 0xFF) / 255 * styleOpacity;
    const pointsAt = styleAt + styleSize;
    const points = [];
    const pressures = [];
    const elapsedMs = [];
    for (let index = 0; index < count; index++) {
      const record = pointsAt + index * stride;
      const x = f32(record);
      const y = f32(record + 4);
      if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
      const pressureRaw = f32(record + 12);
      const pressure = Number.isFinite(pressureRaw) && pressureRaw > 0 && pressureRaw <= 1.5 ? pressureRaw : 0.5;
      points.push([x, y]);
      pressures.push(pressure);
      elapsedMs.push(u32(record + 8));
    }
    const tableEnd = pointsAt + count * stride;
    if (points.length >= 2) {
      const bounds = [Infinity, Infinity, -Infinity, -Infinity];
      for (const [x, y] of points) {
        bounds[0] = Math.min(bounds[0], x); bounds[1] = Math.min(bounds[1], y);
        bounds[2] = Math.max(bounds[2], x); bounds[3] = Math.max(bounds[3], y);
      }
      strokes.push({
        points,
        pressures,
        elapsedMs,
        bbox, bounds,
        color,
        baseWidth,
        opacity,
        penType,
        strokeIndex,
        tableOffset: tableAt,
      });
    }
    off = tableEnd;
  }

  return strokes;
}

function getPenkitStrokes(block) {
  if (!block.decodedStrokes) block.decodedStrokes = decodePenkitStrokes(block.data);
  return block.decodedStrokes;
}

function drawInfinite(ctx, discovered, options) {
  const { scale: zoomLevel, x: viewX, y: viewY, grid: showDotGrid, diagnostics } = options;
  const pixelRatio = options.pixelRatio;
  const width = ctx.canvas.width / pixelRatio, height = ctx.canvas.height / pixelRatio;
  ctx.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);
  ctx.clearRect(0, 0, width, height);
  ctx.fillStyle = "#f8f9fa";
  ctx.fillRect(0, 0, width, height);

  if (!discovered.length) {
    ctx.fillStyle = "#999";
    ctx.font = "14px sans-serif";
    ctx.textAlign = "center";
    ctx.fillText("No ink to render", width / 2, height / 2);
    return null;
  }

  // Pre-decode all strokes and calculate global bounding box
  let globalMinX = Infinity, globalMaxX = -Infinity;
  let globalMinY = Infinity, globalMaxY = -Infinity;
  let totalStrokesCount = 0;

  const allBlockStrokes = [];
  for (const b of discovered) {
    const strokes = getPenkitStrokes(b);
    allBlockStrokes.push({ block: b, strokes });
    totalStrokesCount += strokes.length;
    for (const s of strokes) {
      for (const p of s.points) {
        if (p[0] < globalMinX) globalMinX = p[0];
        if (p[0] > globalMaxX) globalMaxX = p[0];
        if (p[1] < globalMinY) globalMinY = p[1];
        if (p[1] > globalMaxY) globalMaxY = p[1];
      }
    }
  }

  // Apply zoom + pan transform
  ctx.save();
  ctx.translate(viewX, viewY);
  ctx.scale(zoomLevel, zoomLevel);

  const left = -viewX / zoomLevel, right = left + width / zoomLevel;
  const top = -viewY / zoomLevel, bottom = top + height / zoomLevel;
  // --- Grid lines ---
  // GSD 中确认的无边画布网格边长。BSD 坐标已经是全局坐标，
  // 网格只表示落笔归属，不能再用于平移笔迹。
  const WORLD_GRID = 2500.0;
  ctx.strokeStyle = "#cbd5e1";
  ctx.lineWidth = 1.0 / zoomLevel;

  for (const item of allBlockStrokes) {
    const b = item.block;
    const gx = b.gridX * WORLD_GRID;
    const gy = b.gridY * WORLD_GRID;

    if (!diagnostics || gx + WORLD_GRID < left || gx > right || gy + WORLD_GRID < top || gy > bottom) continue;
    ctx.fillStyle = "rgba(241, 245, 249, 0.4)";
    ctx.fillRect(gx, gy, WORLD_GRID, WORLD_GRID);
    ctx.strokeRect(gx, gy, WORLD_GRID, WORLD_GRID);

    // Block label
    ctx.fillStyle = "#64748b";
    ctx.font = `${Math.max(12, 16 / Math.sqrt(zoomLevel))}px sans-serif`;
    ctx.textAlign = "left";
    ctx.textBaseline = "top";
    ctx.fillText(`Grid (${b.gridX}, ${b.gridY})`, gx + 16, gy + 16);
  }

  // --- Dot grid background ---
  if (showDotGrid && Number.isFinite(globalMinX)) {
    ctx.fillStyle = "#94a3b8";
    const dotStep = DOT_GRID.spacing * Math.max(1, Math.ceil(8 / (zoomLevel * DOT_GRID.spacing)));
    const startX = Math.floor(left / dotStep) * dotStep;
    const endX = right;
    const startY = Math.floor(top / dotStep) * dotStep;
    const endY = bottom;
    const r = DOT_RADIUS;

    for (let y = startY; y <= endY; y += dotStep) {
      for (let x = startX; x <= endX; x += dotStep) {
        ctx.beginPath();
        ctx.arc(x, y, r, 0, Math.PI * 2);
        ctx.fill();
      }
    }
  }

  // --- Render Strokes ---
  const legend = [];
  for (const item of allBlockStrokes) {
    const b = item.block;
    const strokes = item.strokes;
    let bColorHex = "#1e40af";

    for (const s of strokes) {
      const cHex = "#" + s.color.map(v => v.toString(16).padStart(2, "0")).join("");
      bColorHex = cHex;
      ctx.strokeStyle = cHex;
      ctx.fillStyle = cHex;
      ctx.lineCap = "round";
      ctx.lineJoin = "round";
      ctx.globalAlpha = Number.isFinite(s.opacity) ? Math.max(0, Math.min(1, s.opacity)) : 1;

      const pts = s.points;
      const prs = s.pressures || [];
      const [sx, sy, ex, ey] = s.bounds;
      if (pts.length < 2 || ex < left || sx > right || ey < top || sy > bottom) continue;

      const baseW = s.baseWidth || 4.0;

      for (let i = 0; i < pts.length - 1; i++) {
        const p1 = pts[i];
        const p2 = pts[i + 1];
        const pStart = Number.isFinite(prs[i]) ? prs[i] : 0.5;
        const pEnd = Number.isFinite(prs[i + 1]) ? prs[i + 1] : pStart;
        const press = Math.max(0.08, (pStart + pEnd) / 2);
        const segW = baseW * press;

        ctx.beginPath();
        ctx.lineWidth = segW;
        ctx.moveTo(p1[0], p1[1]);
        ctx.lineTo(p2[0], p2[1]);
        ctx.stroke();
      }
    }
    ctx.globalAlpha = 1.0;
    legend.push({ gridX: b.gridX, gridY: b.gridY, color: bColorHex, file: b.name, count: strokes.length });
  }

  ctx.restore();

  if (diagnostics) {
  ctx.fillStyle = "rgba(15, 23, 42, 0.75)";
  if (typeof ctx.roundRect === "function") {
    ctx.beginPath();
    ctx.roundRect(width - 240, 12, 228, 32, 8);
    ctx.fill();
  } else {
    ctx.fillRect(width - 240, 12, 228, 32);
  }
  ctx.fillStyle = "#ffffff";
  ctx.font = "12px -apple-system, sans-serif";
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.fillText(`${Math.round(zoomLevel * 100)}% · ${totalStrokesCount} strokes · wheel to zoom, drag to pan`, width - 126, 28);

  }
  return { legend, globalMinX, globalMaxX, globalMinY, globalMaxY, totalStrokesCount };
}

const PNG_PAPER = Object.freeze({ a4: [210, 297], a3: [297, 420], a5: [148, 210], letter: [215.9, 279.4] });

async function toBytes(source) {
  const suppliedSize = source?.size ?? source?.byteLength;
  if (suppliedSize > MAX_ARCHIVE) throw new HinoterError("SIZE_LIMIT", ".hinote exceeds the archive size limit");
  if (ArrayBuffer.isView(source)) return new Uint8Array(source.buffer, source.byteOffset, source.byteLength);
  if (Object.prototype.toString.call(source) === "[object ArrayBuffer]") return new Uint8Array(source);
  if (typeof source?.arrayBuffer === "function") {
    const bytes = new Uint8Array(await source.arrayBuffer());
    if (bytes.length > MAX_ARCHIVE) throw new HinoterError("SIZE_LIMIT", ".hinote exceeds the archive size limit");
    return bytes;
  }
  throw new TypeError("Pass a File, Blob, ArrayBuffer, or typed array");
}

async function progress(fn, phase, percent, current, total) {
  if (fn) await fn({ phase, percent, current, total });
}

function storedViewport(page) {
  const raw = safeJson(page.data1)?.thumbnail_area;
  const area = typeof raw === "string" ? safeJson(raw) : raw;
  return area && [area.centerX, area.centerY, area.scalingFactor].every(Number.isFinite) ? area : null;
}

/** Import a .hinote file without reading or changing the host page. */
async function importNote(source, { name, pdfjs = globalThis.pdfjsLib, onProgress, layerName = defaultLayerName } = {}) {
  await progress(onProgress, "reading", 2);
  const archive = readZip(await toBytes(source));
  await progress(onProgress, "metadata", 20);
  const budget = { remaining: 64 * 1024 * 1024 };
  const pageData = [];
  let root = {};
  for (const entry of archive.entries) {
    if (!entry.name.endsWith(".jhinote") || entry.name === "custom_md.jhinote") continue;
    if (entry.name.startsWith("pages/")) {
      const data = await readJhinote(entry, budget);
      pageData.push(data.customNotePageContent || data);
    } else if (!entry.name.includes("/")) {
      const data = await readJhinote(entry, budget);
      if (data.customNoteContent && typeof data.customNoteContent === "object") root = data.customNoteContent;
    }
  }
  pageData.sort((a, b) => (a.pageNumber || 0) - (b.pageNumber || 0));
  const noteName = String(name || source?.name || "note").replace(/\.hinote$/i, "") || "note";
  const note = { name: noteName, title: root.noteTitle || noteName, version: root.extendFields ?? null, warnings: [] };
  const blocks = [];
  for (const entry of archive.entries) {
    const match = /^bsd_(-?\d+)_(-?\d+)_/.exec(entry.short);
    if (!match) continue;
    const data = await entry.bytes();
    const header = parsePenkitHeader(data);
    if (header && [Number(match[1]), Number(match[2])].every(Number.isSafeInteger)) {
      blocks.push({ name: entry.short, data, header, gridX: Number(match[1]), gridY: Number(match[2]) });
    }
  }
  if (blocks.length) {
    blocks.sort((a, b) => a.gridY - b.gridY || a.gridX - b.gridX);
    await progress(onProgress, "complete", 100);
    return { ...note, kind: "infinite", blocks, thumbnailArea: pageData.map(storedViewport).find(Boolean) ?? null };
  }
  if (!pageData.length) throw new HinoterError("NO_PAGES", "No supported pages or infinite-canvas blocks found in this .hinote file");
  const bkgMap = Object.create(null);
  for (const att of root.attachment || []) {
    if (att.id && typeof att.filePath === "string") bkgMap[att.id] = att.filePath.split(/[\\/]/).pop();
  }
  const tasks = new Map(), pages = [], layers = parseNoteLayerMeta(root.data1);
  const options = { layerName, async pdfDocument(entry, data) {
    if (typeof pdfjs?.getDocument !== "function") {
      if (!note.warnings.includes("PDF_BACKGROUND_UNAVAILABLE")) note.warnings.push("PDF_BACKGROUND_UNAVAILABLE");
      return null;
    }
    if (!tasks.has(entry)) tasks.set(entry, pdfjs.getDocument({ data: data.slice(), isEvalSupported: false }));
    return tasks.get(entry).promise;
  } };
  try {
    for (let i = 0; i < pageData.length; i++) {
      await progress(onProgress, "page", 24 + Math.round(72 * i / pageData.length), i + 1, pageData.length);
      const page = await buildPage(pageData[i], archive.files, bkgMap, layers, options);
      if (page.isInfinite) throw new HinoterError("UNSUPPORTED_INFINITE", "No supported infinite-canvas blocks found");
      pages.push(page);
    }
  } finally {
    await Promise.allSettled([...tasks.values()].map(async task => task.destroy()));
  }
  await progress(onProgress, "complete", 100);
  return { ...note, kind: "paged", pages };
}

function canvasContext(canvas, willReadFrequently = false) {
  const ctx = canvas?.getContext?.("2d", { alpha: false, willReadFrequently });
  if (!ctx) throw new HinoterError("CANVAS_UNAVAILABLE", "A canvas with a 2D context is required");
  return ctx;
}

function checkedCanvasSize(width, height) {
  if (![width, height].every(n => Number.isFinite(n) && n >= 1 && n <= 16384) || width * height > 64000000) {
    throw new HinoterError("SIZE_LIMIT", "Canvas dimensions exceed the supported limit");
  }
  return [Math.round(width), Math.round(height)];
}

function outlineMode(mode = OUTLINE_MODE) {
  if (mode === "compact" || mode === "classic" || mode === "bezier") return mode;
  throw new TypeError("outlineMode must be compact, bezier or classic");
}

function pageAt(note, index) {
  if (note?.kind !== "paged") throw new TypeError("A paged note is required");
  if (!Number.isInteger(index) || !note.pages[index]) throw new RangeError("Page index is out of range");
  return note.pages[index];
}

function pageToSvg(note, pageIndex = 0, options = {}) {
  const page = pageAt(note, pageIndex);
  const mode = outlineMode(options.outlineMode);
  const { pixelWidth, pixelHeight } = options;
  const tapeMode = checkedTapeMode(options.tapeMode);
  if (pixelWidth === undefined && pixelHeight === undefined) return svgDocument(page.name, page, mode, undefined, undefined, tapeMode);
  const size = checkedCanvasSize(pixelWidth ?? page.width, pixelHeight ?? page.height);
  return svgDocument(page.name, page, mode, size[0], size[1], tapeMode);
}

/* ---------- Paged Canvas renderer. All drawing coordinates are page units. ---------- */
function traceContours(ctx, contours) {
  ctx.beginPath();
  for (const path of contours) {
    ctx.moveTo(...path[0]);
    for (let i = 1; i < path.length; i++) ctx.lineTo(...path[i]);
    ctx.closePath();
  }
}

function paintGrid(ctx, spec, width, height) {
  const { type, spacing, x0, y0 } = spec;
  ctx.beginPath();
  ctx.fillStyle = ctx.strokeStyle = GRID_COLOR;
  ctx.lineWidth = GRID_LINE_WIDTH;
  if (type === "dots") {
    for (let y = y0; y < height; y += spacing) {
      for (let x = x0; x < width; x += spacing) {
        ctx.moveTo(x + DOT_RADIUS, y);
        ctx.arc(x, y, DOT_RADIUS, 0, 2 * Math.PI);
      }
    }
    ctx.fill();
    return;
  }
  for (let y = y0; y < height; y += spacing) { ctx.moveTo(0, y); ctx.lineTo(width, y); }
  if (type === "grid") {
    for (let x = x0; x < width; x += spacing) { ctx.moveTo(x, 0); ctx.lineTo(x, height); }
  }
  ctx.stroke();
}

async function paintImage(ctx, im, signal) {
  const bitmap = await createImageBitmap(new Blob([im.data], { type: im.mime }));
  ctx.save();
  try {
    signal?.throwIfAborted();
    ctx.translate(im.x + im.width / 2, im.y + im.height / 2);
    ctx.rotate((im.angle || 0) * Math.PI / 180);
    ctx.drawImage(bitmap, -im.width / 2, -im.height / 2, im.width, im.height);
  } finally {
    ctx.restore();
    bitmap.close();
  }
}

// Restrict an isolated transparency group to the affected device pixels.
// Erasing the inside of a revealed tape must not erase the underlying ink.
function paintGroup(ctx, bounds, paint) {
  const { a, d, e, f } = ctx.getTransform();
  const [left, top, right, bottom] = bounds;
  const x = Math.max(0, Math.floor(left * a + e) - 1);
  const y = Math.max(0, Math.floor(top * d + f) - 1);
  const w = Math.min(ctx.canvas.width, Math.ceil(right * a + e) + 1) - x;
  const h = Math.min(ctx.canvas.height, Math.ceil(bottom * d + f) + 1) - y;
  if (w <= 0 || h <= 0) return;
  const layer = document.createElement("canvas");
  layer.width = w; layer.height = h;
  const group = layer.getContext("2d");
  ctx.save();
  try {
    group.setTransform(a, 0, 0, d, e - x, f - y);
    paint(group);
    ctx.resetTransform();
    ctx.drawImage(layer, x, y);
  } finally {
    ctx.restore();
    layer.width = layer.height = 1;
  }
}

function paintBezierRuns(ctx, color, runs) {
  ctx.strokeStyle = color;
  ctx.lineJoin = ctx.lineCap = "round";
  for (const { width, curves } of runs) {
    ctx.lineWidth = width;
    ctx.beginPath();
    ctx.moveTo(...curves[0][0]);
    for (const [, a, b, end] of curves) ctx.bezierCurveTo(...a, ...b, ...end);
    ctx.stroke();
  }
}

function paintInk(ctx, stroke, mode) {
  const color = colorHex(stroke.color);
  ctx.globalAlpha = stroke.opacity;
  ctx.fillStyle = color;
  if (mode !== "bezier") {
    traceContours(ctx, strokeContours(stroke, mode));
    ctx.fill();
    return;
  }
  const shape = bezierStroke(stroke);
  if (!shape) return;
  if (shape.dot) {
    ctx.beginPath();
    ctx.arc(...shape.dot, shape.radius, 0, Math.PI * 2);
    ctx.fill();
  } else if (stroke.opacity < 1 && shape.runs.length > 1) {
    // Each cubic lies within the convex hull of its four control points.
    let left = Infinity, top = Infinity, right = -Infinity, bottom = -Infinity;
    for (const { width, curves } of shape.runs) {
      const r = width / 2;
      for (const curve of curves) for (const [x, y] of curve) {
        left = Math.min(left, x - r); top = Math.min(top, y - r);
        right = Math.max(right, x + r); bottom = Math.max(bottom, y + r);
      }
    }
    paintGroup(ctx, [left, top, right, bottom], group => paintBezierRuns(group, color, shape.runs));
  } else paintBezierRuns(ctx, color, shape.runs);
}

function paintTape(ctx, page, tape, border, patterns) {
  const color = colorHex(tape.color), rect = tape.shape === "rect";
  function shape(target, style, width) {
    target.beginPath();
    target.moveTo(...tape.points[0]);
    for (let i = 1; i < tape.points.length; i++) target.lineTo(...tape.points[i]);
    if (rect) target.closePath();
    if (rect && !border) {
      target.fillStyle = style;
      target.fill();
    } else {
      target.lineCap = target.lineJoin = "round";
      target.lineWidth = width;
      target.strokeStyle = style;
      target.stroke();
    }
  }
  if (border && !rect && tape.baseWidth > 2 * TAPE_EDGE) {
    paintGroup(ctx, tapeBounds(tape, page), group => {
      shape(group, color, tape.baseWidth);
      group.globalCompositeOperation = "destination-out";
      shape(group, color, tape.baseWidth - 2 * TAPE_EDGE);
    });
    return;
  }
  shape(ctx, color, rect ? TAPE_EDGE : tape.baseWidth);
  if (border) return;
  if (!patterns.has(tape.pattern)) {
    const tile = tapeTile(tape.pattern);
    if (!tile) return;
    const surface = document.createElement("canvas");
    const scale = Math.max(4, Math.ceil(ctx.getTransform().a));
    surface.width = surface.height = scale * tile.size;
    const brush = surface.getContext("2d");
    brush.scale(scale, scale);
    traceContours(brush, tile.paths);
    brush.fillStyle = "white";
    brush.fill();
    const pattern = ctx.createPattern(surface, "repeat");
    pattern.setTransform(new DOMMatrix().scale(1 / scale));
    patterns.set(tape.pattern, pattern);
  }
  shape(ctx, patterns.get(tape.pattern), tape.baseWidth);
}

/** Render an imported page directly, yielding between batches of vector operations. */
async function renderPage(page, { canvas, width = 900, height, outlineMode: mode, tapeMode, revealedTapes, signal } = {}) {
  signal?.throwIfAborted();
  mode = outlineMode(mode);
  tapeMode = checkedTapeMode(tapeMode);
  const dimensions = checkedCanvasSize(width, height ?? Math.max(1, Math.round(width * page.height / page.width)));
  canvas ??= document.createElement("canvas");
  // Prefer a CPU-backed 2D surface: dense overlapping capsules can produce
  // a blank bitmap on Chromium GPU backends, even without a contextlost event.
  const ctx = canvasContext(canvas, true);
  [canvas.width, canvas.height] = dimensions;
  const scale = Math.min(canvas.width / page.width, canvas.height / page.height);
  ctx.save();
  try {
    ctx.fillStyle = colorHex(page.background);
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.setTransform(scale, 0, 0, scale, (canvas.width - page.width * scale) / 2, (canvas.height - page.height * scale) / 2);
    const grid = BACKGROUND_GRIDS[page.backgroundTemplate];
    if (grid) paintGrid(ctx, grid, page.width, page.height);
    for (const im of page.images) await paintImage(ctx, im, signal);
    for (const text of page.texts) {
      text.lines.forEach((line, i) => {
        ctx.font = `${line.fs}px ${NOTE_FONT}`;
        ctx.fillStyle = `rgb(${line.r},${line.g},${line.b})`;
        ctx.fillText(line.text, text.x + (i ? text.width * .02 : 0), text.y + line.fs * (1 + 1.2 * i));
      });
    }
    let deadline = performance.now() + 10;
    for (const stroke of strokesInPaintOrder(page)) {
      paintInk(ctx, stroke, mode);
      if (performance.now() >= deadline) {
        if (globalThis.scheduler?.yield) await globalThis.scheduler.yield();
        else await new Promise(resolve => setTimeout(resolve, 0));
        signal?.throwIfAborted();
        deadline = performance.now() + 10;
      }
    }
    ctx.globalAlpha = 1;
    const patterns = new Map();
    for (const { tape, index } of visibleTapes(page, tapeMode)) {
      signal?.throwIfAborted();
      paintTape(ctx, page, tape, tapeMode === "border" || revealedTapes?.has(index), patterns);
    }
  } finally {
    ctx.restore();
  }
  return canvas;
}

const infiniteStats = new WeakMap();
function getInfiniteInfo(note) {
  if (note?.kind !== "infinite") throw new TypeError("An infinite-canvas note is required");
  if (infiniteStats.has(note)) return infiniteStats.get(note);
  const bounds = [Infinity, Infinity, -Infinity, -Infinity];
  let strokeCount = 0, pointCount = 0;
  const blocks = note.blocks.map(block => {
    const strokes = getPenkitStrokes(block);
    strokeCount += strokes.length;
    for (const stroke of strokes) {
      pointCount += stroke.points.length;
      bounds[0] = Math.min(bounds[0], stroke.bounds[0]);
      bounds[1] = Math.min(bounds[1], stroke.bounds[1]);
      bounds[2] = Math.max(bounds[2], stroke.bounds[2]);
      bounds[3] = Math.max(bounds[3], stroke.bounds[3]);
    }
    return { name: block.name, gridX: block.gridX, gridY: block.gridY, size: block.data.length, header: block.header, strokeCount: strokes.length };
  });
  const info = { bounds: Number.isFinite(bounds[0]) ? bounds : null, strokeCount, pointCount, blocks, dotSpacing: DOT_GRID.spacing };
  infiniteStats.set(note, info);
  return info;
}

function fitInfinite(note, width, height, padding = 24) {
  const bounds = getInfiniteInfo(note).bounds;
  if (!bounds) return { scale: 1, x: width / 2, y: height / 2 };
  const [left, top, right, bottom] = bounds;
  const scale = Math.min(Math.max(1, width - 2 * padding) / Math.max(1, right - left), Math.max(1, height - 2 * padding) / Math.max(1, bottom - top), 8);
  return { scale, x: width / 2 - (left + right) * scale / 2, y: height / 2 - (top + bottom) * scale / 2 };
}

function renderInfinite(note, canvas, { scale, x, y, grid = true, diagnostics = false, pixelRatio = 1 } = {}) {
  if (note?.kind !== "infinite") throw new TypeError("An infinite-canvas note is required");
  if (!Number.isFinite(pixelRatio) || pixelRatio <= 0) throw new RangeError("Invalid pixel ratio");
  const ctx = canvasContext(canvas);
  const fit = scale === undefined ? fitInfinite(note, canvas.width / pixelRatio, canvas.height / pixelRatio) : { scale, x: x ?? 0, y: y ?? 0 };
  if (![fit.scale, fit.x, fit.y].every(Number.isFinite) || fit.scale <= 0) throw new RangeError("Invalid infinite viewport");
  return drawInfinite(ctx, note.blocks, { ...fit, grid, diagnostics, pixelRatio });
}

/** Render a paged note or fit an infinite canvas. Resolves to a canvas. */
async function renderPreview(note, { pageIndex = 0, canvas, width = 900, height, ...options } = {}) {
  if (note?.kind !== "infinite") return renderPage(pageAt(note, pageIndex), { canvas, width, height, ...options });
  canvas ??= document.createElement("canvas");
  [canvas.width, canvas.height] = checkedCanvasSize(width, height ?? Math.round(width * .75));
  renderInfinite(note, canvas, options);
  return canvas;
}

function pngPageSize(page, paper = "a4", ppi = 300) {
  if (!Object.hasOwn(PNG_PAPER, paper)) throw new RangeError("Unknown paper size");
  if (!Number.isInteger(ppi) || ppi < 72 || ppi > 1200) throw new RangeError("PPI must be a whole number between 72 and 1200");
  const [short, long] = PNG_PAPER[paper].map(mm => Math.round(mm * ppi / 25.4));
  const [limitW, limitH] = page.width > page.height ? [long, short] : [short, long];
  const scale = Math.min(limitW / page.width, limitH / page.height);
  return [Math.max(1, Math.round(page.width * scale)), Math.max(1, Math.round(page.height * scale))];
}

function encodePng(canvas) {
  return new Promise((resolve, reject) => canvas.toBlob(blob => {
    if (blob) resolve(blob);
    else reject(new HinoterError("ENCODE_FAILED", "Canvas could not be encoded as PNG"));
  }, "image/png"));
}

function exportName(name) {
  return String(name || "note").replace(/\.(?:hinote|pdf|svg|png|zip)$/i, "").replace(/[<>:"/\\|?*\x00-\x1f]/g, "_").trim().replace(/[. ]+$/, "").slice(0, 160) || "note";
}

/** Export to a Blob without initiating a browser download. */
async function exportNote(note, { format = "pdf", pageIndices, name, outlineMode: mode, tapeMode, paper = "a4", ppi = 300, width, height, onProgress } = {}) {
  name = exportName(name ?? note?.name);
  if (!["pdf", "svg", "png"].includes(format)) throw new TypeError("Export format must be pdf, svg, or png");
  if (note?.kind === "infinite") {
    if (format !== "png" || pageIndices !== undefined) throw new HinoterError("UNSUPPORTED_EXPORT", "Infinite notes support PNG export only, without page selection");
    const canvas = await renderPreview(note, { width: width ?? 1600, height });
    try { return { blob: await encodePng(canvas), filename: name + ".png" }; }
    finally { canvas.width = canvas.height = 1; }
  }
  if (note?.kind !== "paged") throw new TypeError("A note returned by importNote is required");
  if (pageIndices !== undefined && !Array.isArray(pageIndices)) throw new TypeError("pageIndices must be an array");
  const indices = pageIndices === undefined ? note.pages.map((_, i) => i) : [...new Set(pageIndices)];
  if (!indices.length) throw new RangeError("At least one page is required");
  const pages = indices.map(i => pageAt(note, i));
  mode = outlineMode(mode);
  tapeMode = checkedTapeMode(tapeMode);
  if (format === "pdf") {
    const data = await buildPdf(pages, percent => progress(onProgress, "pdf", percent), mode, tapeMode);
    await progress(onProgress, "complete", 100);
    return { blob: new Blob([data], { type: "application/pdf" }), filename: name + ".pdf" };
  }
  const entries = [];
  for (let k = 0; k < pages.length; k++) {
    const page = pages[k], entryName = "page-" + (indices[k] + 1);
    await progress(onProgress, format, Math.round(95 * k / pages.length), k + 1, pages.length);
    if (format === "svg") {
      entries.push({ name: entryName + ".svg", data: te.encode(svgDocument(page.name, page, mode, undefined, undefined, tapeMode)) });
    } else {
      const [w, h] = pngPageSize(page, paper, ppi);
      const canvas = await renderPage(page, { width: w, height: h, outlineMode: mode, tapeMode });
      try {
        const blob = await encodePng(canvas);
        if (pages.length === 1) {
          await progress(onProgress, "complete", 100);
          return { blob, filename: name + ".png" };
        }
        entries.push({ name: entryName + ".png", data: new Uint8Array(await blob.arrayBuffer()) });
      } finally { canvas.width = canvas.height = 1; }
    }
  }
  await progress(onProgress, "zip", 96);
  const blob = new Blob([buildZip(entries)], { type: "application/zip" });
  await progress(onProgress, "complete", 100);
  return { blob, filename: name + ".zip" };
}

return Object.freeze({ importNote, renderPreview, renderPage, renderInfinite, getInfiniteInfo, fitInfinite,
  exportNote, pageToSvg, hitTestTape, pngPageSize, noteFont: NOTE_FONT, HinoterError });
});
