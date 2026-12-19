#!/usr/bin/env python3
"""Export verified Huawei PENCILENGINE strokes from .hinote files to SVG and PDF."""

from __future__ import annotations

import argparse
import base64
import gzip
import html
import json
import math
import re
import struct
import subprocess
import sys
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path

import os
from datetime import datetime

from hinote_infinite import (
    is_penkit_block,
    discover_blocks as discover_penkit_blocks,
)


PENCIL_ENGINE = b"PENCILENGINE"
POINT_STRIDE = 36
# 样式记录起点与点表之间的固定距离。hinote_1.0.4/1.0.5 为 60 字节，紧贴点表；
# hinote_1.0.6（多图层）缩短为 52 字节，并在其前面多出 16 字节的图层 UUID；
# hinote_1.0.7 沿用 1.0.6 的 52 字节样式记录与 16 字节图层 UUID，但在样式记录
# 与点表之间新增 24 字节扩展区，因此样式记录起点距点表 76 字节。
STYLE_V105_SIZE = 60
STYLE_V106_SIZE = 52
STYLE_V107_SIZE = 76
LAYER_UUID_SIZE = 16
# 内置的「默认图层」在 JSON 里 layerId 就是字符串 "0"，在笔迹文件里是 16 字节全零。
DEFAULT_LAYER_ID = "0"
PEN_TYPES = (1, 2, 3, 5)
TAPE_TYPE = 14
TAPE_BORDER = 1.5
HEADER_TABLE_COUNT_OFFSET = 112


@dataclass
class Stroke:
    points: list[tuple[float, float]]
    pressures: list[float]
    base_width: float
    color: tuple[int, int, int]
    opacity: float
    pen_type: int = 0
    layer: str = DEFAULT_LAYER_ID
    layer_index: int = 0
    layer_visible: bool = True


@dataclass
class Tape(Stroke):
    shape: int = 0    # 0: straight, 1: freehand, 2: rectangle
    texture: int = 0  # 0: solid, 1: stars, 2: diagonal stripes


@dataclass
class Layer:
    """页面中的一个图层。``Layer`` 在列表中的位置即绘制顺序，0 最先画（最底层）。"""
    id: str
    name: str
    visible: bool = True    # 笔记自身的 visibleStatus
    locked: bool = False
    exported: bool = True   # 本次导出是否包含（受 --hide-layer/--only-layer/--all-layers 影响）


def is_highlighter(stroke: Stroke) -> bool:
    """Highlighters (pen_type 5) are semi-transparent overlays that must sit
    below opaque ink so handwritten text shows on top of them."""
    return stroke.pen_type == 5 or stroke.opacity < 1.0


def normalize_layer_id(value: object) -> str:
    """图层 id 是 32 位十六进制（无连字符）；内置默认图层统一归一到 "0"。"""
    text = str(value or "").strip().lower().replace("-", "")
    if not text or set(text) == {"0"}:
        return DEFAULT_LAYER_ID
    return text


def layer_id_from_uuid(raw: bytes) -> str:
    if not raw or raw == b"\x00" * len(raw):
        return DEFAULT_LAYER_ID
    return normalize_layer_id(raw.hex())


@dataclass
class ImageElement:
    data: bytes
    mime_type: str
    x: float
    y: float
    width: float
    height: float
    angle: float


@dataclass
class TextElement:
    lines: list[tuple[str, int, int, int, float]]  # (text, r, g, b, font_size)
    x: float
    y: float
    width: float
    height: float


@dataclass
class Page:
    name: str
    width: float
    height: float
    background: tuple[int, int, int]
    strokes: list[Stroke]
    images: list[ImageElement]
    texts: list[TextElement]
    background_template: str = ""
    # 页面图层，按绘制顺序排列（0 = 最底层）。旧格式笔记只有隐式的一层。
    layers: list[Layer] = field(default_factory=list)
    active_layer: str = DEFAULT_LAYER_ID


def finite_coordinate(value: float) -> bool:
    return math.isfinite(value) and -100_000 < value < 100_000


def read_be_uint(data: bytes, offset: int) -> int:
    return struct.unpack_from(">I", data, offset)[0]


def read_be_float(data: bytes, offset: int) -> float:
    return struct.unpack_from(">f", data, offset)[0]


@dataclass
class PointTable:
    """一个点表的位置及其解码后的采样点。"""
    offset: int
    points: list[tuple[float, float]]
    pressures: list[float]


def read_point_table(data: bytes, offset: int, count: int) -> PointTable | None:
    points: list[tuple[float, float]] = []
    pressures: list[float] = []
    for index in range(count):
        point_offset = offset + 16 + index * POINT_STRIDE
        x = read_be_float(data, point_offset + 4)
        y = read_be_float(data, point_offset + 8)
        pressure = read_be_float(data, point_offset + 16)
        if not finite_coordinate(x) or not finite_coordinate(y):
            return None
        points.append((x, y))
        pressures.append(pressure if math.isfinite(pressure) and pressure > 0 else 0.0)
    if len(points) < 2:
        return None
    # Reject tables that happen to resemble a header inside metadata.
    first_x, first_y = points[0]
    if all(x == first_x and y == first_y for x, y in points):
        return None
    if any(pressures):
        first_pressure = next(pressure for pressure in pressures if pressure > 0)
        for index, pressure in enumerate(pressures):
            if pressure == 0:
                pressures[index] = first_pressure
            else:
                first_pressure = pressure
    else:
        pressures = [0.2] * len(points)
    return PointTable(offset, points, pressures)


def scan_point_tables(data: bytes) -> list[PointTable]:
    """扫描全部 ``[prefix, count, 36, 0]`` 点表，与样式布局无关。

    只按表头形状和采样点有效性筛选，样式是否合法留给 read_stroke_style 判断。
    """
    tables: list[PointTable] = []
    for offset in range(0, len(data) - 16, 4):
        prefix = read_be_uint(data, offset)
        count = read_be_uint(data, offset + 4)
        stride = read_be_uint(data, offset + 8)
        reserved = read_be_uint(data, offset + 12)
        if not (
            prefix in (0, 2)
            and 2 <= count <= 16_384
            and stride == POINT_STRIDE
            and reserved == 0
        ):
            continue
        if offset + 16 + count * stride > len(data):
            continue
        table = read_point_table(data, offset, count)
        if table is not None:
            tables.append(table)
    return tables


def detect_style_layout(data: bytes, tables: list[PointTable]) -> int:
    """判断笔迹文件用的是 1.0.5、1.0.6 还是 1.0.7 的样式布局。

    文件头偏移 112 处记录了普通笔迹数量，不含胶带。只有正确的布局才能解出
    同样多的合法样式。例如 1.0.7 样本中 60/52 字节布局都解出 0 条，76 字节布局
    解出全部笔画，而头部计数与之相等，因此按计数判定比按版本号猜测更可靠。
    """
    header_count = (
        read_be_uint(data, HEADER_TABLE_COUNT_OFFSET)
        if len(data) >= HEADER_TABLE_COUNT_OFFSET + 4
        else 0
    )
    plausible = 0 < header_count <= len(data) // 40
    layouts = (STYLE_V105_SIZE, STYLE_V106_SIZE, STYLE_V107_SIZE)
    valid = {
        size: sum(
            1 for table in tables
            if read_stroke_style(data, table.offset, size) is not None
        )
        for size in layouts
    }
    if plausible:
        # 多套都能解出同样多时按从旧到新的顺序取第一套，保证旧版解析不变。
        for size in layouts:
            if valid[size] == header_count:
                return size
    # 头部计数不可信时取合法笔数最多的一方；平票仍优先旧布局。
    return max(layouts, key=lambda size: valid[size])


def read_tape(data: bytes, table: PointTable) -> Tape | None:
    # Tape uses the 1.0.7 layout even when there are no ordinary strokes
    # from which to infer the layout. Its width is already a diameter.
    offset = table.offset - STYLE_V107_SIZE
    if offset < LAYER_UUID_SIZE or read_be_uint(data, offset) != TAPE_TYPE:
        return None
    width = read_be_float(data, offset + 28)
    shape = read_be_uint(data, offset + 52)
    texture = read_be_uint(data, offset + 72) & 0xFFFF  # e.g. 0x55440001
    if not 0 < width <= 1000 or shape not in (0, 1, 2):
        return None
    if shape == 2 and len(table.points) != 4:
        return None
    color, _ = stroke_style(data, offset + 8, read_be_uint(data, offset + 4), TAPE_TYPE, 1, False)
    return Tape(
        table.points, table.pressures, width, color, 1.0, TAPE_TYPE,
        layer_id_from_uuid(data[offset - LAYER_UUID_SIZE:offset]),
        shape=shape, texture=texture,
    )


def parse_pencilengine(data: bytes) -> list[Stroke]:
    """Recover the PENCILENGINE stroke chain, including each stroke's layer.

    三种磁盘布局共用同一个 ``[0, count, 36, 0]`` 点表头，区别只在点表之前的
    样式记录：

    * ``hinote_1.0.4`` / ``1.0.5``：60 字节样式记录，紧贴点表；
    * ``hinote_1.0.6``（多图层）：16 字节图层 UUID + 52 字节样式记录，共 68 字节；
    * ``hinote_1.0.7``：图层 UUID + 52 字节样式记录 + 24 字节扩展区，共 92 字节。

    逐字节扫描 + 样式校验是必要的：辅助几何数据同样长得像点表，直接当笔画会
    把手写内容拉成互不相干的路径。
    """
    if not data.startswith(PENCIL_ENGINE):
        return []

    tables = scan_point_tables(data)
    if not tables:
        return []
    # Offset 112 counts ink only. Do not let a tape vote for an older layout.
    strokes: list[Stroke] = []
    tapes: list[Tape] = []
    ink_tables: list[PointTable] = []
    for table in tables:
        tape = read_tape(data, table)
        if tape is None:
            ink_tables.append(table)
        else:
            tapes.append(tape)
    layout = detect_style_layout(data, ink_tables)
    for table in ink_tables:
        style = read_stroke_style(data, table.offset, layout)
        if style is None:
            continue
        pen_type, color, opacity, base_width, layer_id = style
        strokes.append(
            Stroke(
                table.points, table.pressures, base_width, color, opacity,
                pen_type, layer_id,
            )
        )
    return strokes + tapes


def stroke_color(value: int) -> tuple[int, int, int]:
    # Huawei uses 0xffffffff as the built-in black-ink sentinel. Other values
    # are stored as ARGB and can be copied directly into the vector output.
    if value in {0, 0xFFFFFFFF}:
        return (0, 0, 0)
    return ((value >> 16) & 0xFF, (value >> 8) & 0xFF, value & 0xFF)


def read_stroke_style(
    data: bytes, table_offset: int, style_size: int,
) -> tuple[int, tuple[int, int, int], float, float, str] | None:
    """解码紧贴在点表之前的样式记录。

    返回 ``(pen_type, color, opacity, base_width, layer_id)``；字节不构成一条
    可用笔画时返回 ``None``。``style_size`` 同时充当布局判别标志：
    ``STYLE_V106_SIZE`` / ``STYLE_V107_SIZE`` 表示多图层布局，样式记录前还有
    16 字节图层 UUID；1.0.7 的样式记录后另有 24 字节扩展区，但字段位置不变。
    """
    if style_size in (STYLE_V106_SIZE, STYLE_V107_SIZE):
        style_offset = table_offset - style_size
        if style_offset - LAYER_UUID_SIZE < 0:
            return None
        layer_id = layer_id_from_uuid(data[style_offset - LAYER_UUID_SIZE:style_offset])
        pen_type = read_be_uint(data, style_offset)
        color_value = read_be_uint(data, style_offset + 4)
        rgb_offset = style_offset + 8
        softness = read_be_float(data, style_offset + 20)
        base_width = read_be_float(data, style_offset + 28)
        # 1.0.6/1.0.7 的浮点颜色分量同样按 BGR 存放（与旧版一致）。用彩色样本
        # 多图层测试_202610012341_5867.hinote 核对：最上面的「红」字存的是
        # (0.149, 0.251, 0.910)，按 BGR 读才是 (232, 64, 38) 的红色。
        # 1.0.7 实测：存 (0.9686, 0.349, 0.0392) 的笔迹在华为笔记缩略图里是蓝色，
        # 同样只有按 BGR 读才能得到 (10, 89, 247)。
        rgb_first = False
    else:
        style_offset = table_offset - STYLE_V105_SIZE
        if style_offset < 0:
            return None
        layer_id = DEFAULT_LAYER_ID
        pen_type = read_be_uint(data, style_offset + 12)
        color_value = read_be_uint(data, style_offset + 8)
        rgb_offset = style_offset + 20
        softness = read_be_float(data, style_offset + 32)
        base_width = read_be_float(data, style_offset + 40)
        # 偏移 +4 的标志为 0x01000000/0x01010000 时按 RGB 存储，旧版按 BGR。
        rgb_first = read_be_uint(data, style_offset + 4) in {0x01000000, 0x01010000}
    if pen_type not in PEN_TYPES:
        return None
    if not math.isfinite(base_width) or not 0 < base_width <= 100:
        return None
    color, opacity = stroke_style(
        data, rgb_offset, color_value, pen_type, softness, rgb_first,
    )
    return pen_type, color, opacity, base_width, layer_id


def stroke_style(
    data: bytes, rgb_offset: int, color_value: int, pen_type: int, softness: float,
    rgb_first: bool,
) -> tuple[tuple[int, int, int], float]:
    if color_value not in {0, 0xFFFFFFFF}:
        return stroke_color(color_value), 1.0
    components = [read_be_float(data, rgb_offset + offset) for offset in (0, 4, 8)]
    if all(math.isfinite(c) and 0 <= c <= 1 for c in components) and any(components):
        # Color float triple storage order depends on the format version.
        # 新版的普通笔/铅笔/毛笔按 RGB 存储，旧版按 BGR（红蓝互换）。
        # 荧光笔（pen_type 5）在所有观测版本里都按 BGR 存储。
        if pen_type == 5 or not rgb_first:
            components = list(reversed(components))
        rgb = tuple(round(c * 255) for c in components)
        if pen_type == 5:
            return rgb, softness if math.isfinite(softness) and 0 < softness <= 1 else 0.35
        if pen_type == 3 and math.isfinite(softness) and 0 < softness <= 1:
            return rgb, softness
        return rgb, 1.0
    return (0, 0, 0), 1.0


def bounds(strokes: list[Stroke]) -> tuple[float, float, float, float]:
    xs = [x for stroke in strokes for x, _ in stroke.points]
    ys = [y for stroke in strokes for _, y in stroke.points]
    return min(xs), min(ys), max(xs), max(ys)


def page_geometry(strokes: list[Stroke]) -> tuple[float, float, float, float]:
    left, top, right, bottom = bounds(strokes)
    padding = 24.0
    return left - padding, top - padding, max(1.0, right - left + padding * 2), max(1.0, bottom - top + padding * 2)


def fmt(value: float, digits: int = 3) -> str:
    text = f"{value:.{digits}f}"
    if text.endswith("0"):
        text = text.rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def stroke_width(stroke: Stroke, pressure: float) -> float:
    if isinstance(stroke, Tape):
        return stroke.base_width
    # Highlighters (pen_type 5) are marker-like: the app records a fixed
    # base_width and, in early hinote versions, stores tiny/noise pressure
    # values.  Ignore per-point pressure for them so the highlight bar has
    # the intended constant width on both old and new files.
    if stroke.pen_type == 5:
        return max(0.1, stroke.base_width * 0.8)
    return max(0.1, pressure * stroke.base_width * 0.8)


def color_hex(color: tuple[int, int, int]) -> str:
    return "#" + "".join(f"{channel:02x}" for channel in color)


def clean_stroke_samples(stroke: Stroke) -> tuple[list[tuple[float, float]], list[float]]:
    """清理重复点，并对压感做一次轻量平滑。"""
    points: list[tuple[float, float]] = []
    pressures: list[float] = []
    min_distance = max(0.01, stroke.base_width * 0.005)
    for index, point in enumerate(stroke.points):
        if not (math.isfinite(point[0]) and math.isfinite(point[1])):
            continue
        pressure = stroke.pressures[index] if index < len(stroke.pressures) else 0.0
        if not math.isfinite(pressure) or pressure <= 0:
            pressure = pressures[-1] if pressures else 0.2
        if points and math.dist(point, points[-1]) < min_distance:
            points[-1] = point
            pressures[-1] = (pressures[-1] + pressure) / 2
            continue
        points.append(point)
        pressures.append(pressure)

    if len(pressures) >= 3 and stroke.pen_type != 5:
        smoothed = list(pressures)
        for index in range(1, len(pressures) - 1):
            smoothed[index] = (
                pressures[index - 1] + 2 * pressures[index] + pressures[index + 1]
            ) / 4
        pressures = smoothed
    return points, pressures


def angle_between(a: tuple[float, float], b: tuple[float, float]) -> float:
    length = math.hypot(*a) * math.hypot(*b)
    if length < 1e-9:
        return 0.0
    cosine = max(-1.0, min(1.0, (a[0] * b[0] + a[1] * b[1]) / length))
    return math.acos(cosine)


def smooth_stroke_samples(
    points: list[tuple[float, float]], pressures: list[float]
) -> tuple[list[tuple[float, float]], list[float]]:
    """在高曲率位置自适应增加 Hermite 插值点，直线段保持原始采样。"""
    if len(points) < 3:
        return points, pressures

    tangents: list[tuple[float, float]] = []
    for index, point in enumerate(points):
        if index == 0:
            tangents.append((points[1][0] - point[0], points[1][1] - point[1]))
            continue
        if index == len(points) - 1:
            tangents.append(
                (point[0] - points[index - 1][0], point[1] - points[index - 1][1])
            )
            continue
        previous_distance = math.dist(point, points[index - 1])
        next_distance = math.dist(point, points[index + 1])
        dx = points[index + 1][0] - points[index - 1][0]
        dy = points[index + 1][1] - points[index - 1][1]
        length = math.hypot(dx, dy)
        if length < 1e-9:
            tangents.append((0.0, 0.0))
            continue
        magnitude = min(previous_distance, next_distance)
        tangents.append((dx / length * magnitude, dy / length * magnitude))

    smooth_points: list[tuple[float, float]] = []
    smooth_pressures: list[float] = []
    for index in range(len(points) - 1):
        p0, p1 = points[index], points[index + 1]
        current = (p1[0] - p0[0], p1[1] - p0[1])
        curvature = 0.0
        if index > 0:
            previous = (p0[0] - points[index - 1][0], p0[1] - points[index - 1][1])
            curvature = max(curvature, angle_between(previous, current))
        if index + 2 < len(points):
            following = (points[index + 2][0] - p1[0], points[index + 2][1] - p1[1])
            curvature = max(curvature, angle_between(current, following))
        subdivisions = max(1, min(8, math.ceil(curvature / (math.pi / 12))))
        for step in range(subdivisions):
            t = step / subdivisions
            t2, t3 = t * t, t * t * t
            h00 = 2 * t3 - 3 * t2 + 1
            h10 = t3 - 2 * t2 + t
            h01 = -2 * t3 + 3 * t2
            h11 = t3 - t2
            smooth_points.append(
                (
                    h00 * p0[0] + h10 * tangents[index][0] + h01 * p1[0] + h11 * tangents[index + 1][0],
                    h00 * p0[1] + h10 * tangents[index][1] + h01 * p1[1] + h11 * tangents[index + 1][1],
                )
            )
            smooth_pressures.append(pressures[index] + (pressures[index + 1] - pressures[index]) * t)

    smooth_points.append(points[-1])
    smooth_pressures.append(pressures[-1])
    return smooth_points, smooth_pressures


def circle_contour(center: tuple[float, float], radius: float, steps: int = 16) -> list[tuple[float, float]]:
    return [
        (
            center[0] + math.cos(math.tau * index / steps) * radius,
            center[1] + math.sin(math.tau * index / steps) * radius,
        )
        for index in range(steps)
    ]


def capsule_contour(
    p0: tuple[float, float],
    p1: tuple[float, float],
    r0: float,
    r1: float,
    cap_steps: int = 6,
) -> list[tuple[float, float]]:
    """生成一段两端半径可变的圆角胶囊轮廓。"""
    angle = math.atan2(p1[1] - p0[1], p1[0] - p0[0])
    contour = [
        (p0[0] + math.cos(angle + math.pi / 2) * r0, p0[1] + math.sin(angle + math.pi / 2) * r0),
        (p1[0] + math.cos(angle + math.pi / 2) * r1, p1[1] + math.sin(angle + math.pi / 2) * r1),
    ]
    for step in range(1, cap_steps + 1):
        a = angle + math.pi / 2 - math.pi * step / cap_steps
        contour.append((p1[0] + math.cos(a) * r1, p1[1] + math.sin(a) * r1))
    contour.append(
        (p0[0] + math.cos(angle - math.pi / 2) * r0, p0[1] + math.sin(angle - math.pi / 2) * r0)
    )
    for step in range(1, cap_steps + 1):
        a = angle - math.pi / 2 - math.pi * step / cap_steps
        contour.append((p0[0] + math.cos(a) * r0, p0[1] + math.sin(a) * r0))
    return contour


# 相邻采样点几乎共线、半宽几乎不变时并成一段长胶囊。阈值按页面单位给出：
# 页面宽恒为 1000 单位，150 dpi 渲染时 1 单位约 2 像素，所以 0.06 单位的中轴
# 偏差只有 0.12 像素、0.05 单位的半径偏差只有 0.1 像素，肉眼看不出来。
CAPSULE_MERGE_DEVIATION = 0.06
CAPSULE_MERGE_RADIUS = 0.05
CAPSULE_MERGE_LIMIT = 48

# 轮廓算法可选：
#   compact — 合并共线因果胶囊 + 相对坐标两位小数（文件小，默认）
#   classic — 旧的逐段胶囊 + 绝对坐标三位小数（与优化前的输出逐字节一致）
OUTLINE_MODES = ("compact", "classic", "bezier")

# 贝塞尔包络算法参数（页面宽恒为 1000 单位）
BEZIER_WIDTH_TOL = 0.03       # 合并等宽描边段时的线宽容差（约 10 µm @ A4）
BEZIER_MAX_SUBDIV = 32        # 单段三次贝塞尔最大细分数
KAPPA = 0.5522847498          # 4 段三次贝塞尔逼近圆的控制点系数


@dataclass
class Capsule:
    """一段圆角胶囊：中轴两端点加两端半径。"""

    x0: float
    y0: float
    x1: float
    y1: float
    r0: float
    r1: float


def stroke_samples(stroke: Stroke) -> tuple[list[tuple[float, float]], list[float]]:
    """清理并平滑采样，同时算出每个采样点的半宽，也就是胶囊半径。"""
    points, pressures = clean_stroke_samples(stroke)
    points, pressures = smooth_stroke_samples(points, pressures)
    if not points:
        return [], []
    min_radius = max(0.05, stroke.base_width * 0.04)
    return points, [max(min_radius, stroke_width(stroke, pressure) / 2) for pressure in pressures]


def capsule_fits(
    points: list[tuple[float, float]], radii: list[float], start: int, end: int
) -> bool:
    """start..end 之间的采样能否用一条直胶囊近似（中轴与半径偏差都在阈值内）。"""
    ax, ay = points[start]
    bx, by = points[end]
    dx = bx - ax
    dy = by - ay
    span_squared = dx * dx + dy * dy
    span = math.sqrt(span_squared)
    r0 = radii[start]
    r1 = radii[end]
    for index in range(start + 1, end):
        px, py = points[index]
        if span > 1e-9:
            t = ((px - ax) * dx + (py - ay) * dy) / span_squared
            t = 0.0 if t < 0.0 else 1.0 if t > 1.0 else t
            distance = abs(dx * (ay - py) - (ax - px) * dy) / span
        else:
            t = 0.0
            distance = math.hypot(px - ax, py - ay)
        if distance > CAPSULE_MERGE_DEVIATION:
            return False
        if abs(r0 + (r1 - r0) * t - radii[index]) > CAPSULE_MERGE_RADIUS:
            return False
    return True


def stroke_capsules(stroke: Stroke) -> list[Capsule]:
    """把整笔拆成相互重叠的圆角胶囊，避免闭合轮廓在急转弯处自交。

    连续采样点几乎共线、半宽几乎不变时并成一段长胶囊（偏差受上面三个阈值
    约束），轮廓数量因此少一个数量级，形状与原逐段胶囊的并集保持一致。
    """
    points, radii = stroke_samples(stroke)
    if not points:
        return []
    if len(points) == 1:
        return [Capsule(points[0][0], points[0][1], points[0][0], points[0][1], radii[0], radii[0])]

    capsules: list[Capsule] = []
    index = 0
    while index < len(points) - 1:
        end = index + 1
        # 从 index 起尽量向后吞并；最后一个仍然满足偏差要求的终点就是所选。
        while end < len(points) - 1 and end - index < CAPSULE_MERGE_LIMIT:
            candidate = end + 1
            if not capsule_fits(points, radii, index, candidate):
                break
            end = candidate
        if math.dist(points[index], points[end]) < 1e-6:
            index = end
            continue
        capsules.append(
            Capsule(points[index][0], points[index][1], points[end][0], points[end][1], radii[index], radii[end])
        )
        index = end
    return capsules


def classic_capsule_contours(stroke: Stroke) -> list[list[tuple[float, float]]]:
    """旧算法：每两个相邻采样点一个胶囊，轮廓自交时靠重叠并集保证形状。"""
    points, pressures = clean_stroke_samples(stroke)
    points, pressures = smooth_stroke_samples(points, pressures)
    if not points:
        return []
    min_radius = max(0.05, stroke.base_width * 0.04)
    radii = [max(min_radius, stroke_width(stroke, pressure) / 2) for pressure in pressures]
    if len(points) == 1:
        return [circle_contour(points[0], radii[0])]
    contours: list[list[tuple[float, float]]] = []
    for index in range(len(points) - 1):
        if math.dist(points[index], points[index + 1]) < 1e-6:
            continue
        contours.append(capsule_contour(points[index], points[index + 1], radii[index], radii[index + 1]))
    return contours


def stroke_contours(stroke: Stroke, mode: str = "compact") -> list[list[tuple[float, float]]]:
    """折线形式的胶囊轮廓；mode 选 compact（合并）或 classic（逐段）。"""
    if mode == "classic":
        return classic_capsule_contours(stroke)
    contours: list[list[tuple[float, float]]] = []
    for capsule in stroke_capsules(stroke):
        if math.hypot(capsule.x1 - capsule.x0, capsule.y1 - capsule.y0) < 1e-6:
            contours.append(circle_contour((capsule.x0, capsule.y0), capsule.r0))
        else:
            contours.append(
                capsule_contour(
                    (capsule.x0, capsule.y0),
                    (capsule.x1, capsule.y1),
                    capsule.r0,
                    capsule.r1,
                )
            )
    return contours


# --- Catmull-Rom cubic Bezier & native round-cap/join envelope ----------

def _bezier_point(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    t: float,
) -> tuple[float, float]:
    mt = 1.0 - t
    mt2 = mt * mt
    t2 = t * t
    return (
        mt2 * mt * p0[0] + 3 * mt2 * t * p1[0] + 3 * mt * t2 * p2[0] + t2 * t * p3[0],
        mt2 * mt * p0[1] + 3 * mt2 * t * p1[1] + 3 * mt * t2 * p2[1] + t2 * t * p3[1],
    )


def _split_cubic(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    t: float,
) -> tuple[tuple, tuple]:
    """De Casteljau subdivision of a cubic Bezier curve at parameter t."""
    def lerp(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
        return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)

    a = lerp(p0, p1)
    b = lerp(p1, p2)
    c = lerp(p2, p3)
    d = lerp(a, b)
    e = lerp(b, c)
    m = lerp(d, e)
    return (p0, a, d, m), (m, e, c, p3)


def _sub_cubic(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    t0: float,
    t1: float,
) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float]]:
    if t0 <= 1e-9 and t1 >= 1.0 - 1e-9:
        return p0, p1, p2, p3
    _, right = _split_cubic(p0, p1, p2, p3, t0)
    local_t = (t1 - t0) / max(1e-9, 1.0 - t0)
    left, _ = _split_cubic(*right, max(0.0, min(1.0, local_t)))
    return left


def catmull_rom_segments(
    stroke: Stroke,
) -> tuple[list[tuple[tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float], float, float]], tuple[tuple[float, float], float] | None]:
    """Convert cleaned samples into Catmull-Rom cubics with bounded tangents.

    Returns ``(segments, single_dot)`` where each segment is
    ``(p0, c1, c2, p3, w0, w1)``; if the stroke collapses to a single point,
    ``segments`` is empty and ``single_dot`` is ``(center, diameter)``.
    """
    points, pressures = clean_stroke_samples(stroke)
    if not points:
        return [], None
    widths = [max(0.1, stroke_width(stroke, p)) for p in pressures]
    if len(points) == 1:
        return [], (points[0], widths[0])

    # A long interval followed by a short one can otherwise pull the next
    # curve far outside its samples. Share the same handle on both sides.
    handles = []
    for i, (x, y) in enumerate(points):
        if i == 0:
            handles.append(((points[1][0] - x) / 3, (points[1][1] - y) / 3))
        elif i == len(points) - 1:
            handles.append(((x - points[i - 1][0]) / 3, (y - points[i - 1][1]) / 3))
        else:
            prev, nxt = points[i - 1], points[i + 1]
            dx, dy = nxt[0] - prev[0], nxt[1] - prev[1]
            limit = min(math.dist(prev, points[i]), math.dist(nxt, points[i]))
            length = math.hypot(dx, dy)
            scale = min(1 / 6, limit / (3 * length)) if length else 0.0
            handles.append((dx * scale, dy * scale))

    segments = []
    for i in range(len(points) - 1):
        a, b = points[i], points[i + 1]
        c1 = (a[0] + handles[i][0], a[1] + handles[i][1])
        c2 = (b[0] - handles[i + 1][0], b[1] - handles[i + 1][1])
        segments.append((a, c1, c2, b, widths[i], widths[i + 1]))
    return segments, None


def _bezier_width_runs(
    stroke: Stroke, tol: float = BEZIER_WIDTH_TOL
) -> tuple[list[tuple[float, list[tuple]]], tuple[tuple[float, float], float] | None]:
    """Group Catmull-Rom cubic sub-segments into near-constant-width runs.

    Within each run, adjacent sub-segments stay within ``±tol`` width change and
    can share a single round-cap/round-join stroke command.
    """
    segments, dot = catmull_rom_segments(stroke)
    if dot is not None:
        return [], dot
    if not segments:
        return [], None

    runs: list[tuple[float, list[tuple]]] = []
    cur_width: float | None = None
    cur_segs: list[tuple] = []

    for p0, c1, c2, p3, w0, w1 in segments:
        chord = math.hypot(p3[0] - p0[0], p3[1] - p0[1])
        dw = abs(w1 - w0)
        if dw <= tol:
            steps = 1
        else:
            steps = max(1, min(BEZIER_MAX_SUBDIV, math.ceil(min(dw / 2.0, chord) / tol)))
        for s in range(steps):
            t0 = s / steps
            t1 = (s + 1) / steps
            sub = _sub_cubic(p0, c1, c2, p3, t0, t1)
            ws = w0 + (w1 - w0) * t0
            we = w0 + (w1 - w0) * t1
            w = max(ws, we)
            if cur_width is None or abs(w - cur_width) > tol:
                if cur_segs and cur_width is not None:
                    runs.append((cur_width, cur_segs))
                cur_width = w
                cur_segs = [sub]
            else:
                cur_segs.append(sub)
    if cur_segs and cur_width is not None:
        runs.append((cur_width, cur_segs))
    return runs, None


def _pdf_circle_path(cx: float, cy: float, r: float, digits: int = 2) -> str:
    k = r * KAPPA
    return "\n".join([
        f"{fmt(cx + r, digits)} {fmt(cy, digits)} m",
        f"{fmt(cx + r, digits)} {fmt(cy + k, digits)} {fmt(cx + k, digits)} {fmt(cy + r, digits)} {fmt(cx, digits)} {fmt(cy + r, digits)} c",
        f"{fmt(cx - k, digits)} {fmt(cy + r, digits)} {fmt(cx - r, digits)} {fmt(cy + k, digits)} {fmt(cx - r, digits)} {fmt(cy, digits)} c",
        f"{fmt(cx - r, digits)} {fmt(cy - k, digits)} {fmt(cx - k, digits)} {fmt(cy - r, digits)} {fmt(cx, digits)} {fmt(cy - r, digits)} c",
        f"{fmt(cx + k, digits)} {fmt(cy - r, digits)} {fmt(cx + r, digits)} {fmt(cy - k, digits)} {fmt(cx + r, digits)} {fmt(cy, digits)} c",
        "h",
    ])


def _svg_bezier_element(stroke: Stroke) -> str:
    """Render one stroke using native SVG cubic Bezier paths with round caps/joins."""
    runs, dot = _bezier_width_runs(stroke)
    col = color_hex(stroke.color)
    op = fmt(stroke.opacity)
    if dot is not None:
        (cx, cy), diameter = dot
        return (
            f'<circle cx="{fmt_geo(cx)}" cy="{fmt_geo(cy)}" r="{fmt_geo(diameter / 2)}" '
            f'fill="{col}" fill-opacity="{op}"/>'
        )
    if not runs:
        return ""

    paths: list[str] = []
    for width, segs in runs:
        d_parts: list[str] = []
        last_end: tuple[float, float] | None = None
        for p0, c1, c2, p3 in segs:
            if last_end is None or math.hypot(p0[0] - last_end[0], p0[1] - last_end[1]) > 1e-4:
                d_parts.append(f"M{number_text(p0[0], p0[1])}")
            d_parts.append(f"C{number_text(c1[0], c1[1], c2[0], c2[1], p3[0], p3[1])}")
            last_end = p3
        paths.append(f'<path stroke-width="{fmt_geo(width)}" d="{"".join(d_parts)}"/>')
    if len(paths) == 1:
        single = paths[0].replace(
            "<path ",
            f'<path fill="none" stroke="{col}" stroke-linecap="round" '
            f'stroke-linejoin="round" stroke-opacity="{op}" ',
            1,
        )
        return single
    # Hoist shared stroke attributes onto a single <g> so variable-width runs
    # stay compact; for highlighters, group opacity prevents self-overlap darkening.
    op_attr = f' opacity="{op}"' if is_highlighter(stroke) and stroke.opacity < 0.999 else f' stroke-opacity="{op}"'
    return (
        f'<g fill="none" stroke="{col}" stroke-linecap="round" stroke-linejoin="round"{op_attr}>'
        f'{"".join(paths)}</g>'
    )


def _pdf_bezier_commands(
    stroke: Stroke, page_height: float, digits: int = 2
) -> tuple[list[str], bool]:
    """Return PDF drawing operators for a stroke in bezier mode.

    Returns ``(commands, is_dot)``.  When ``is_dot`` is False the commands use
    stroking (``RG`` / ``w`` / ``1 J 1 j`` / ``S``).
    """
    runs, dot = _bezier_width_runs(stroke)
    r, g, b = (c / 255 for c in stroke.color)
    if dot is not None:
        (cx, cy), diameter = dot
        return [
            f"{fmt(r)} {fmt(g)} {fmt(b)} rg",
            _pdf_circle_path(cx, page_height - cy, diameter / 2, digits),
            "f",
        ], True
    if not runs:
        return [], False

    cmds = [f"{fmt(r)} {fmt(g)} {fmt(b)} RG", "1 J 1 j"]
    for width, segs in runs:
        cmds.append(f"{fmt(width, digits)} w")
        last_end: tuple[float, float] | None = None
        for p0, c1, c2, p3 in segs:
            if last_end is None or math.hypot(p0[0] - last_end[0], p0[1] - last_end[1]) > 1e-4:
                cmds.append(f"{fmt(p0[0], digits)} {fmt(page_height - p0[1], digits)} m")
            cmds.append(
                f"{fmt(c1[0], digits)} {fmt(page_height - c1[1], digits)} "
                f"{fmt(c2[0], digits)} {fmt(page_height - c2[1], digits)} "
                f"{fmt(p3[0], digits)} {fmt(page_height - p3[1], digits)} c"
            )
            last_end = p3
        cmds.append("S")
    return cmds, False


# --- Background templates (ruled / grid / dot pages) ---------------------

# Grid specs were measured from 页面样例.hinote thumbnails in page units
# (width = 1000).  Colors sampled from the app-rendered grid: a faint blue.
GRID_COLOR = (221, 221, 221)
GRID_LINE_WIDTH = 0.8
DOT_RADIUS = 1.3

BACKGROUND_GRIDS: dict[str, dict] = {
    "base2": {"type": "grid", "spacing": 101.0, "x0": 102.0, "y0": 101.0},   # medium grid
    "base3": {"type": "grid", "spacing": 58.3, "x0": 62.0, "y0": 59.0},      # small grid
    "base4": {"type": "hlines", "spacing": 75.0, "x0": 0.0, "y0": 71.0},     # wide ruled
    "base5": {"type": "hlines", "spacing": 47.0, "x0": 0.0, "y0": 47.0},    # narrow ruled
    "base6": {"type": "dots", "spacing": 33.0, "x0": 18.0, "y0": 17.0},      # dot grid
}


def grid_spec(background_template: str) -> dict | None:
    return BACKGROUND_GRIDS.get(background_template)


def grid_svg(spec: dict, width: float, height: float) -> list[str]:
    color = color_hex(GRID_COLOR)
    elements: list[str] = []
    kind = spec["type"]
    spacing = spec["spacing"]
    if kind in ("hlines", "grid"):
        y = spec["y0"]
        while y < height:
            elements.append(f'<line x1="0" y1="{fmt(y)}" x2="{fmt(width)}" y2="{fmt(y)}" stroke="{color}" stroke-width="{fmt(GRID_LINE_WIDTH)}"/>')
            y += spacing
    if kind == "grid":
        x = spec["x0"]
        while x < width:
            elements.append(f'<line x1="{fmt(x)}" y1="0" x2="{fmt(x)}" y2="{fmt(height)}" stroke="{color}" stroke-width="{fmt(GRID_LINE_WIDTH)}"/>')
            x += spacing
    elif kind == "dots":
        y = spec["y0"]
        while y < height:
            x = spec["x0"]
            while x < width:
                elements.append(f'<circle cx="{fmt(x)}" cy="{fmt(y)}" r="{fmt(DOT_RADIUS)}" fill="{color}"/>')
                x += spacing
            y += spacing
    return elements


def grid_pdf_commands(spec: dict, width: float, height: float) -> list[str]:
    kind = spec["type"]
    spacing = spec["spacing"]
    r, g, b = (c / 255 for c in GRID_COLOR)
    commands: list[str] = []
    if kind in ("hlines", "grid"):
        commands.append(f"{fmt(r)} {fmt(g)} {fmt(b)} RG")
        commands.append(f"{fmt(GRID_LINE_WIDTH)} w")
        y = spec["y0"]
        while y < height:
            py = height - y
            commands.append(f"0 {fmt(py)} m {fmt(width)} {fmt(py)} l S")
            y += spacing
        if kind == "grid":
            x = spec["x0"]
            while x < width:
                commands.append(f"{fmt(x)} 0 m {fmt(x)} {fmt(height)} l S")
                x += spacing
    elif kind == "dots":
        commands.append(f"{fmt(r)} {fmt(g)} {fmt(b)} rg")
        side = DOT_RADIUS * 2
        y = spec["y0"]
        while y < height:
            x = spec["x0"]
            py = height - y
            while x < width:
                # filled square centered at (x, py); 'arc' is not universally
                # supported by PDF readers, so a small rect is more portable.
                commands.append(f"{fmt(x - DOT_RADIUS)} {fmt(py - DOT_RADIUS)} {fmt(side)} {fmt(side)} re f")
                x += spacing
            y += spacing
    return commands


def fmt_geo(value: float) -> str:
    """路径坐标用的紧凑写法：两位小数，省略前导零（SVG 允许写 ".5"）。"""
    text = f"{value:.2f}"
    if text.endswith("0"):
        text = text.rstrip("0").rstrip(".")
    if text in ("", "-", "-0"):
        return "0"
    if text[:2] == "0.":
        return text[1:]
    if text.startswith("-0."):
        return "-" + text[2:]
    return text


def number_text(*values: float) -> str:
    """拼接路径数字：负数前可以省掉空格，其余用单空格分隔。"""
    text = ""
    for value in values:
        token = fmt_geo(value)
        if text and not token.startswith("-"):
            text += " "
        text += token
    return text


def classic_path_data(contours: list[list[tuple[float, float]]]) -> str:
    """旧写法：绝对坐标 + 三位小数，每个顶点一对 "L x y"。"""
    subpaths = []
    for contour in contours:
        d = f"M {fmt(contour[0][0])} {fmt(contour[0][1])}"
        for point in contour[1:]:
            d += f" L {fmt(point[0])} {fmt(point[1])}"
        subpaths.append(d + " Z")
    return " ".join(subpaths)


def svg_path_data(contours: list[list[tuple[float, float]]], mode: str = "compact") -> str:
    """把一笔的所有轮廓拼成一条 path；mode 选 compact（相对坐标）或 classic（绝对坐标）。

    绝对坐标每个顶点要写 10 个字符以上，相对坐标只留增量，通常不到 8 个；
    每 16 段用一次绝对 M 重新锚定，免得增量的四舍五入沿长笔画一路累积。
    """
    if mode == "classic":
        return classic_path_data(contours)
    parts: list[str] = []
    cursor: tuple[float, float] | None = None
    for index, contour in enumerate(contours):
        start = contour[0]
        if cursor is None or index % 16 == 0:
            parts.append("M" + number_text(start[0], start[1]))
        else:
            parts.append("m" + number_text(start[0] - cursor[0], start[1] - cursor[1]))
        previous = start
        for point in contour[1:]:
            parts.append("l" + number_text(point[0] - previous[0], point[1] - previous[1]))
            previous = point
        parts.append("z")
        cursor = start
    return "".join(parts)


def ordered_strokes(page: Page) -> list[Stroke]:
    # All visible tape sits above the ink, including ink on a higher layer.
    return sorted(page.strokes, key=lambda s: (isinstance(s, Tape), s.layer_index, not is_highlighter(s)))


def tape_points(tape: Tape) -> list[tuple[float, float]]:
    if tape.shape == 2:
        return [tape.points[i] for i in (0, 1, 3, 2)]
    if tape.shape == 0:
        return [tape.points[0], tape.points[-1]]
    return tape.points


def tape_stars() -> list[list[tuple[float, float]]]:
    # One repeating 30 x 30 tile in page coordinates, not stroke coordinates.
    stars = []
    for row in range(2):
        for col in range(2):
            x, y = 6 + 15 * col, 5 + 15 * row
            radius = 4 if row != col else 2.3
            star = []
            for i in range(10):
                angle = i * math.pi / 5
                r = radius * (0.382 if i % 2 else 1)
                star.append((x + r * math.sin(angle), y - r * math.cos(angle)))
            stars.append(star)
    return stars


def svg_tape_pattern(texture: int) -> str:
    if texture == 1:
        size = 30
        body = f'<path d="{classic_path_data(tape_stars())}" fill="white"/>'
    else:
        size = 16
        body = '<path d="M-1 9L9 -1M7 17L17 7" stroke="white" stroke-width="1.4"/>'
    return (f'<pattern id="texture-{texture}" width="{size}" height="{size}" '
            f'patternUnits="userSpaceOnUse">{body}</pattern>')


def svg_tape_shape(tape: Tape, paint: str, width: float) -> str:
    path = "M" + "L".join(number_text(x, y) for x, y in tape_points(tape))
    if tape.shape == 2:
        if not width:
            return f'<path d="{path}Z" fill="{paint}"/>'
        path += "Z"
    return (f'<path d="{path}" fill="none" stroke="{paint}" stroke-width="{fmt(width)}" '
            'stroke-linecap="round" stroke-linejoin="round"/>')


def svg_tape_mask(tape: Tape) -> str:
    if tape.shape == 2:
        return svg_tape_shape(tape, "white", TAPE_BORDER)
    if tape.base_width <= 2 * TAPE_BORDER:
        return svg_tape_shape(tape, "white", tape.base_width)
    return (svg_tape_shape(tape, "white", tape.base_width)
            + svg_tape_shape(tape, "black", tape.base_width - 2 * TAPE_BORDER))


def svg_tape(tape: Tape, idx: int, mode: str, patterns: set[int]) -> str:
    color = color_hex(tape.color)
    width = 0 if tape.shape == 2 else tape.base_width
    if mode == "border" and tape.shape == 2:
        return svg_tape_shape(tape, color, TAPE_BORDER)
    shape = svg_tape_shape(tape, color, width)
    if mode == "border":
        if width <= 2 * TAPE_BORDER:
            return shape
        # A luminance mask removes the entire inner stroke, even at crossings.
        # Give horizontal and vertical paths a nonzero user-space mask region.
        x0, y0, x1, y1 = bounds([tape])
        return (f'<mask id="border-{idx}" maskUnits="userSpaceOnUse" '
                f'x="{fmt(x0 - width)}" y="{fmt(y0 - width)}" '
                f'width="{fmt(x1 - x0 + 2 * width)}" height="{fmt(y1 - y0 + 2 * width)}">'
                f'{svg_tape_mask(tape)}</mask><g mask="url(#border-{idx})">{shape}</g>')
    if tape.texture in (1, 2):
        if tape.texture not in patterns:
            patterns.add(tape.texture)
            shape = svg_tape_pattern(tape.texture) + shape
        shape += svg_tape_shape(tape, f"url(#texture-{tape.texture})", width)
    return shape


def svg_document(title: str, page: Page, mode: str = "compact", tape: str = "show") -> str:
    paths = []
    patterns: set[int] = set()
    for idx, stroke in enumerate(ordered_strokes(page)):
        if not stroke.layer_visible:
            continue
        if isinstance(stroke, Tape):
            if tape != "hide":
                paths.append(svg_tape(stroke, idx, tape, patterns))
            continue
        if mode == "bezier":
            el = _svg_bezier_element(stroke)
            if el:
                paths.append(el)
            continue
        contours = stroke_contours(stroke, mode)
        if not contours:
            continue
        paths.append(
            f'<path d="{svg_path_data(contours, mode)}" fill="{color_hex(stroke.color)}" '
            f'fill-opacity="{fmt(stroke.opacity)}"/>'
        )
    images = []
    for image in page.images:
        encoded = base64.b64encode(image.data).decode("ascii")
        transform = ""
        if image.angle % 360:
            center_x = image.x + image.width / 2
            center_y = image.y + image.height / 2
            transform = f' transform="rotate({fmt(image.angle)} {fmt(center_x)} {fmt(center_y)})"'
        images.append(
            f'<image href="data:{image.mime_type};base64,{encoded}" x="{fmt(image.x)}" y="{fmt(image.y)}" '
            f'width="{fmt(image.width)}" height="{fmt(image.height)}"{transform}/>'
        )
    color = "#" + "".join(f"{channel:02x}" for channel in page.background)
    spec = grid_spec(page.background_template)
    grid_elements = grid_svg(spec, page.width, page.height) if spec else []
    text_els = []
    for te in page.texts:
        tspans = []
        for i, (txt, r, g, b, fs) in enumerate(te.lines):
            style = f"fill:rgb({r},{g},{b});font-size:{fmt(fs)}px"
            # Baseline of line i: top of box + font_size, each following line
            # advances by 1.2x font_size (matches the PDF text matrix math).
            baseline_y = te.y + fs * (1 + 1.2 * i)
            x_str = fmt(te.x) if i == 0 else fmt(te.x + te.width * 0.02)
            tspans.append(f'<tspan x="{x_str}" y="{fmt(baseline_y)}" style="{style}">{html.escape(txt)}</tspan>')
        text_els.append(f'<text xml:space="preserve">{chr(10).join(tspans)}</text>')
    return "\n".join(
        [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<svg xmlns="http://www.w3.org/2000/svg" version="1.1" '
            f'viewBox="0 0 {fmt(page.width)} {fmt(page.height)}">',
            f"<title>{html.escape(title)}</title>",
            f'<rect width="{fmt(page.width)}" height="{fmt(page.height)}" fill="{color}"/>',
            *grid_elements,
            *images,
            *text_els,
            *paths,
            "</svg>",
            "",
        ]
    )


def pdf_path_data(
    contours: list[list[tuple[float, float]]], page_height: float, mode: str = "compact"
) -> str:
    """把一笔的胶囊轮廓写成 PDF 路径；PDF 没有相对路径运算符，坐标一次性翻 y。

    compact 用两位小数，classic 保持旧版的三位小数。
    """
    digits = 3 if mode == "classic" else 2
    commands: list[str] = []
    for contour in contours:
        commands.append(f"{fmt(contour[0][0], digits)} {fmt(page_height - contour[0][1], digits)} m")
        for point in contour[1:]:
            commands.append(f"{fmt(point[0], digits)} {fmt(page_height - point[1], digits)} l")
        commands.append("h")
    return "\n".join(commands)


def pdf_tape_shape(tape: Tape, height: float, width: float) -> str:
    points = tape_points(tape)
    path = "\n".join(
        f"{fmt(x)} {fmt(height - y)} {'l' if i else 'm'}" for i, (x, y) in enumerate(points)
    )
    if tape.shape == 2:
        path += " h"
        if not width:
            return path + " f"
    return f"1 J 1 j {fmt(width)} w\n{path} S"


def pdf_tape_pattern(texture: int, height: float) -> bytes:
    if texture == 1:
        size = 30
        body = "1 g\n" + pdf_path_data(tape_stars(), size) + " f"
    else:
        size = 16
        body = "1 G 1.4 w -1 7 m 9 17 l 7 -1 m 17 9 l S"
    # The PDF page origin is bottom left; anchor the tile to the top instead.
    return (f"<< /Type /Pattern /PatternType 1 /PaintType 1 /TilingType 1 "
            f"/BBox [0 0 {size} {size}] /XStep {size} /YStep {size} "
            f"/Matrix [1 0 0 1 0 {fmt(height)}] /Resources << >> /Length {len(body)} >>\n"
            f"stream\n{body}\nendstream").encode("ascii")


def pdf_tape_resources(page: Page, mode: str, objects: list[bytes]) -> tuple[str, str]:
    patterns: dict[int, int] = {}
    masks: list[str] = []
    if mode == "hide" or not any(isinstance(s, Tape) for s in page.strokes):
        return "", ""
    for idx, stroke in enumerate(ordered_strokes(page)):
        if not isinstance(stroke, Tape) or not stroke.layer_visible:
            continue
        if mode == "border":
            if stroke.shape == 2 or stroke.base_width <= 2 * TAPE_BORDER:
                continue
            # A white mask with a black centre affects only the tape, never the ink.
            box = f"0 0 {fmt(page.width)} {fmt(page.height)}"
            inner = pdf_tape_shape(stroke, page.height, stroke.base_width - 2 * TAPE_BORDER)
            body = zlib.compress(f"1 g {box} re f 0 G\n{inner}".encode("ascii"))
            objects.append((
                f"<< /Type /XObject /Subtype /Form /BBox [{box}] /Resources << >> "
                f"/Group << /S /Transparency /CS /DeviceGray /I true >> "
                f"/Filter /FlateDecode /Length {len(body)} >>\nstream\n"
            ).encode("ascii") + body + b"\nendstream")
            masks.append(f"/Border{idx} << /Type /ExtGState /SMask << /S /Luminosity /G {len(objects)} 0 R >> >>")
        elif stroke.texture in (1, 2) and stroke.texture not in patterns:
            objects.append(pdf_tape_pattern(stroke.texture, page.height))
            patterns[stroke.texture] = len(objects)
    refs = " ".join(f"/Texture{key} {ref} 0 R" for key, ref in patterns.items())
    return (f" /Pattern << {refs} >>" if refs else ""), " ".join(masks)


def pdf_tape(tape: Tape, height: float, idx: int, mode: str) -> list[str]:
    color = " ".join(fmt(c / 255) for c in tape.color)
    width = 0 if tape.shape == 2 else tape.base_width
    commands = ["q", "/GS1 gs"]
    if mode == "border":
        if tape.shape == 2:
            width = TAPE_BORDER
        elif width > 2 * TAPE_BORDER:
            commands.append(f"/Border{idx} gs")
    shape = pdf_tape_shape(tape, height, width)
    commands.extend([color + (" RG" if width else " rg"), shape])
    if mode == "show" and tape.texture in (1, 2):
        pattern = f"/Texture{tape.texture}"
        commands.append(f"/Pattern CS {pattern} SCN" if width else f"/Pattern cs {pattern} scn")
        commands.append(shape)
    return commands + ["Q"]


def pdf_stream(
    page: Page,
    pdf_font: dict | None,
    mode: str = "compact",
    highlighter_xobjects: dict[int, str] | None = None,
    tape: str = "show",
) -> bytes:
    red, green, blue = (channel / 255 for channel in page.background)
    commands = [f"{fmt(red)} {fmt(green)} {fmt(blue)} rg", f"0 0 {fmt(page.width)} {fmt(page.height)} re f"]
    spec = grid_spec(page.background_template)
    if spec:
        commands.extend(grid_pdf_commands(spec, page.width, page.height))
    for index, image in enumerate(page.images):
        if image.mime_type not in {"image/jpeg", "image/png"}:
            continue
        angle = math.radians(-image.angle)
        cosine = math.cos(angle)
        sine = math.sin(angle)
        center_x = image.x + image.width / 2
        center_y = page.height - image.y - image.height / 2
        commands.extend(
            [
                "q",
                f"1 0 0 1 {fmt(center_x)} {fmt(center_y)} cm",
                f"{fmt(cosine)} {fmt(sine)} {fmt(-sine)} {fmt(cosine)} 0 0 cm",
                f"{fmt(image.width)} 0 0 {fmt(image.height)} {fmt(-image.width / 2)} {fmt(-image.height / 2)} cm",
                f"/Im{index} Do",
                "Q",
            ]
        )
    if pdf_font:
        cp_to_gid = pdf_font["cp_to_gid"]
        for text_element in page.texts:
            for index, (txt, red, green, blue, font_size) in enumerate(text_element.lines):
                # Baseline of line i sits font_size below the box top, then
                # each subsequent line advances by 1.2× the font size.
                baseline_y = text_element.y + font_size * (1 + 1.2 * index)
                pdf_y = page.height - baseline_y
                hex_glyphs = "".join(f"{cp_to_gid.get(ord(ch), 0):04x}" for ch in txt)
                if not hex_glyphs:
                    continue
                commands.append(f"{fmt(red / 255)} {fmt(green / 255)} {fmt(blue / 255)} rg")
                commands.append("BT")
                commands.append(f"/F1 {fmt(font_size)} Tf")
                commands.append(f"1 0 0 1 {fmt(text_element.x)} {fmt(pdf_y)} Tm")
                commands.append(f"<{hex_glyphs}> Tj")
                commands.append("ET")
    for s_idx, stroke in enumerate(ordered_strokes(page)):
        if not stroke.layer_visible:
            continue
        if isinstance(stroke, Tape):
            if tape != "hide":
                commands.extend(pdf_tape(stroke, page.height, s_idx, tape))
            continue
        if mode == "bezier":
            if highlighter_xobjects and s_idx in highlighter_xobjects:
                xo_name = highlighter_xobjects[s_idx]
                commands.append("q")
                commands.append(f"/GS{fmt(stroke.opacity).replace('.', '_')} gs")
                commands.append(f"/{xo_name} Do")
                commands.append("Q")
                continue
            cmds, _ = _pdf_bezier_commands(stroke, page.height)
            if not cmds:
                continue
            commands.append("q")
            commands.append(f"/GS{fmt(stroke.opacity).replace('.', '_')} gs")
            commands.extend(cmds)
            commands.append("Q")
            continue
        contours = stroke_contours(stroke, mode)
        if not contours:
            continue
        r, g, b = (c / 255 for c in stroke.color)
        commands.append(f"{fmt(r)} {fmt(g)} {fmt(b)} rg")
        commands.append(f"/GS{fmt(stroke.opacity).replace('.', '_')} gs")
        commands.append(pdf_path_data(contours, page.height, mode))
        commands.append("f")
    return ("\n".join(commands) + "\n").encode("ascii")


def jpeg_size(data: bytes) -> tuple[int, int]:
    offset = 2
    while offset + 9 < len(data):
        if data[offset] != 0xFF:
            offset += 1
            continue
        marker = data[offset + 1]
        offset += 2
        if marker in {0xD8, 0xD9} or 0xD0 <= marker <= 0xD7:
            continue
        length = struct.unpack_from(">H", data, offset)[0]
        if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}:
            height, width = struct.unpack_from(">HH", data, offset + 3)
            return width, height
        offset += length
    raise ValueError("JPEG dimensions were not found")


def png_to_pdf_image(data: bytes) -> tuple[int, int, bytes, bytes | None]:
    """Decode a non-interlaced RGB/RGBA PNG into PDF image sample data."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("not a PNG")
    offset = 8
    chunks: list[bytes] = []
    width = height = bit_depth = color_type = interlace = None
    while offset + 8 <= len(data):
        length = struct.unpack_from(">I", data, offset)[0]
        name = data[offset + 4:offset + 8]
        payload = data[offset + 8:offset + 8 + length]
        offset += 12 + length
        if name == b"IHDR":
            width, height, bit_depth, color_type, _, _, interlace = struct.unpack(">IIBBBBB", payload)
        elif name == b"IDAT":
            chunks.append(payload)
        elif name == b"IEND":
            break
    if bit_depth != 8 or color_type not in {2, 6} or interlace != 0:
        raise ValueError("unsupported PNG layout")
    channels = 4 if color_type == 6 else 3
    raw = zlib.decompress(b"".join(chunks))
    stride = width * channels
    rows: list[bytearray] = []
    cursor = 0
    for _ in range(height):
        filter_type = raw[cursor]
        cursor += 1
        row = bytearray(raw[cursor:cursor + stride])
        cursor += stride
        previous = rows[-1] if rows else bytearray(stride)
        for index in range(stride):
            left = row[index - channels] if index >= channels else 0
            up = previous[index]
            up_left = previous[index - channels] if index >= channels else 0
            if filter_type == 1:
                row[index] = (row[index] + left) & 0xFF
            elif filter_type == 2:
                row[index] = (row[index] + up) & 0xFF
            elif filter_type == 3:
                row[index] = (row[index] + ((left + up) // 2)) & 0xFF
            elif filter_type == 4:
                prediction = left + up - up_left
                distances = (abs(prediction - left), abs(prediction - up), abs(prediction - up_left))
                row[index] = (row[index] + (left, up, up_left)[distances.index(min(distances))]) & 0xFF
            elif filter_type != 0:
                raise ValueError("unsupported PNG filter")
        rows.append(row)
    if channels == 3:
        return width, height, b"".join(rows), None
    rgb = bytearray()
    alpha = bytearray()
    for row in rows:
        for index in range(0, stride, 4):
            rgb.extend(row[index:index + 3])
            alpha.append(row[index + 3])
    return width, height, bytes(rgb), bytes(alpha)


def render_pdf_page(pdf: bytes, page_index: int, target_width: float, target_height: float) -> tuple | None:
    """Render a PDF page as a JPEG image using PyMuPDF (fitz).

    Preserves the PDF's native aspect ratio (``min`` zoom, "contain" mode)
    and returns the JPEG bytes together with the centred placement rect
    within the target page, so the caller can letterbox the image.

    Returns ``(jpeg_bytes, x, y, width, height)`` or ``None`` on failure.
    """
    try:
        import fitz
    except ImportError:
        print("warning: PyMuPDF (fitz) 未安装，无法渲染 PDF 背景。运行 `pip install pymupdf` 后重试。")
        return None
    try:
        doc = fitz.open(stream=pdf, filetype="pdf")
    except Exception as exc:
        print(f"warning: 无法打开 PDF 流：{exc}")
        return None
    if page_index < 0 or page_index >= len(doc):
        doc.close()
        return None
    page_obj = doc.load_page(page_index)
    pw, ph = page_obj.rect.width, page_obj.rect.height
    # 保持 PDF 原始宽高比，等比例缩放至完全适配目标尺寸（contain 模式）
    scale = min(target_width / pw, target_height / ph)
    rendered_w = pw * scale
    rendered_h = ph * scale
    mat = fitz.Matrix(scale, scale)
    pix = page_obj.get_pixmap(matrix=mat)
    jpeg_bytes = pix.tobytes("jpeg")
    doc.close()
    # 返回居中放置的位置参数
    return (jpeg_bytes,
            (target_width - rendered_w) / 2,
            (target_height - rendered_h) / 2,
            rendered_w,
            rendered_h)


# --- CJK font subsetting for PDF text rendering ---------------------------

CJK_FONT_CANDIDATES = [
    # Windows
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/simsun.ttc",
    "C:/Windows/Fonts/Deng.ttf",
    # macOS
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/Library/Fonts/Songti.ttc",
    # Linux
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
]


def find_cjk_font() -> str | None:
    for candidate in CJK_FONT_CANDIDATES:
        if Path(candidate).exists():
            return candidate
    return None


def subset_cjk_font(characters: set[str]) -> dict | None:
    """Subset the system CJK font to only the glyphs needed for ``characters``.

    Returns a dict with the subsetted TrueType bytes, a codepoint→GID map,
    per-GID advance widths (scaled to 1000 units) and font metrics. Returns
    ``None`` when fontTools is unavailable or no CJK font is installed.
    """
    try:
        from fontTools import subset as ftsubset
        from fontTools.ttLib import TTFont
    except ImportError:
        return None
    font_path = find_cjk_font()
    if not font_path:
        return None
    text = "".join(sorted(characters))
    if not text:
        return None
    try:
        font = TTFont(font_path)
        options = ftsubset.Options()
        options.glyph_names = False
        options.name_IDs = []
        options.name_legacy = False
        options.name_languages = []
        options.notdef_outline = True
        options.recalc_bounds = True
        options.recalc_timestamp = False
        options.drop_tables = ["BASE", "JSTF", "DSIG", "EBDL", "EBDT", "EBSC", "PCLT", "LTSH", "MERG", "meta"]
        subsetter = ftsubset.Subsetter(options)
        subsetter.populate(text=text)
        subsetter.subset(font)
        # Normalize to 1000 unitsPerEm. SimHei ships with upem=256; some PDF
        # viewers assume a 1000-unit em for CIDFontType2 and would otherwise
        # rasterise the glyphs ~3.9x too large and jagged.
        from fontTools.ttLib.scaleUpem import scale_upem
        scale_upem(font, 1000)
    except Exception:
        return None
    import io
    buffer = io.BytesIO()
    font.save(buffer)
    cmap = font.getBestCmap()
    hmtx = font["hmtx"]
    head = font["head"]
    hhea = font["hhea"]
    upem = head.unitsPerEm
    cp_to_gid: dict[int, int] = {}
    gid_to_width: dict[int, int] = {}
    for codepoint, glyph_name in cmap.items():
        try:
            gid = font.getGlyphID(glyph_name)
        except KeyError:
            continue
        cp_to_gid[codepoint] = gid
        try:
            advance = hmtx[glyph_name][0]
        except (KeyError, TypeError):
            advance = upem
        gid_to_width[gid] = round(advance * 1000 / upem)
    return {
        "data": buffer.getvalue(),
        "cp_to_gid": cp_to_gid,
        "gid_to_width": gid_to_width,
        "units_per_em": upem,
        "ascent": hhea.ascent,
        "descent": hhea.descent,
        "bbox": (head.xMin, head.yMin, head.xMax, head.yMax),
    }


def write_pdf(destination: Path, pages: list[Page], mode: str = "compact", tape: str = "show") -> None:
    objects: list[bytes] = [b"<< /Type /Catalog /Pages 2 0 R /Metadata 3 0 R >>", b""]
    # Document information dictionary + XMP metadata
    now = datetime.now().strftime("D:%Y%m%d%H%M%S+08'00'")
    info = (
        f"<< /Title (Hinoter Export) /Author (Hinoter) /Subject (Huawei Hinote Vector Export) "
        f"/Producer (Hinoter) /Creator (Hinote Vector Export) /CreationDate ({now}) /ModDate ({now}) >>"
    ).encode("ascii")
    objects.append(info)
    xmp = (
        '<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">\n'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
        '<rdf:Description rdf:about=""\n'
        ' xmlns:dc="http://purl.org/dc/elements/1.1/"\n'
        ' xmlns:xmp="http://ns.adobe.com/xap/1.0/"\n'
        ' xmlns:pdf="http://ns.adobe.com/pdf/1.3/">\n'
        f' <dc:title><rdf:Alt><rdf:li xml:lang="x-default">Hinoter Export</rdf:li></rdf:Alt></dc:title>\n'
        f' <dc:creator><rdf:Seq><rdf:li>Hinoter</rdf:li></rdf:Seq></dc:creator>\n'
        f' <xmp:CreateDate>{now}</xmp:CreateDate>\n'
        f' <xmp:ModifyDate>{now}</xmp:ModifyDate>\n'
        f' <pdf:Producer>Hinoter</pdf:Producer>\n'
        '</rdf:Description>\n'
        '</rdf:RDF>\n'
        '</x:xmpmeta>\n'
        '<?xpacket end="w"?>\n'
    ).encode("utf-8")
    xmp_obj = f"<< /Type /Metadata /Subtype /XML /Length {len(xmp)} >>\nstream\n".encode("ascii") + xmp + b"\nendstream"
    objects.append(xmp_obj)
    page_ids: list[int] = []

    # Build one shared subsetted CJK font for every text element.
    all_characters: set[str] = set()
    for page in pages:
        for text_element in page.texts:
            for txt, *_ in text_element.lines:
                all_characters.update(txt)
    pdf_font = subset_cjk_font(all_characters) if all_characters else None
    if all_characters and not pdf_font:
        print(
            "warning: 检测到文本框但无法嵌入 CJK 字体（缺 fonttools 或系统无中文字体），"
            "PDF 文本将被跳过。请运行 `pip install fonttools` 后重试。"
        )
    font_ref = 0
    if pdf_font:
        font_file_id = len(objects) + 1
        objects.append(
            f"<< /Length {len(pdf_font['data'])} /Length1 {len(pdf_font['data'])} >>\nstream\n".encode("ascii")
            + pdf_font["data"]
            + b"\nendstream"
        )
        upem = pdf_font["units_per_em"]
        asc = pdf_font["ascent"] * 1000 / upem
        desc = pdf_font["descent"] * 1000 / upem
        x_min, y_min, x_max, y_max = pdf_font["bbox"]
        font_descriptor_id = len(objects) + 1
        objects.append(
            (
                f"<< /Type /FontDescriptor /FontName /HinoteCJK /Flags 4 "
                f"/FontBBox [{fmt(x_min * 1000 / upem)} {fmt(y_min * 1000 / upem)} "
                f"{fmt(x_max * 1000 / upem)} {fmt(y_max * 1000 / upem)}] "
                f"/ItalicAngle 0 /Ascent {fmt(asc)} /Descent {fmt(desc)} "
                f"/CapHeight {fmt(asc)} /StemV 80 /FontFile2 {font_file_id} 0 R >>"
            ).encode("ascii")
        )
        widths = " ".join(
            f"{gid} [{fmt(width)}]" for gid, width in sorted(pdf_font["gid_to_width"].items())
        )
        cid_font_id = len(objects) + 1
        objects.append(
            (
                "<< /Type /Font /Subtype /CIDFontType2 /BaseFont /HinoteCJK "
                "/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
                f"/FontDescriptor {font_descriptor_id} 0 R /DW 1000 /W [{widths}] /CIDToGIDMap /Identity >>"
            ).encode("ascii")
        )
        to_unicode_id = len(objects) + 1
        gid_to_cp = {gid: cp for cp, gid in pdf_font["cp_to_gid"].items()}
        to_unicode_body = (
            "/CIDInit /ProcSet findresource begin\n"
            "12 dict begin\nbegincmap\n"
            "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
            "/CMapName /Adobe-Identity-UCS def\n/CMapType 2 def\n"
            "1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
        )
        pair_lines = [f"<{gid:04x}> <{cp:04x}>" for gid, cp in sorted(gid_to_cp.items())]
        for start in range(0, len(pair_lines), 100):
            block = pair_lines[start:start + 100]
            to_unicode_body += f"{len(block)} beginbfchar\n" + "\n".join(block) + "\nendbfchar\n"
        to_unicode_body += "endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n"
        objects.append(
            f"<< /Length {len(to_unicode_body)} >>\nstream\n".encode("ascii") + to_unicode_body.encode("ascii") + b"\nendstream"
        )
        font_ref = len(objects) + 1
        objects.append(
            "<< /Type /Font /Subtype /Type0 /BaseFont /HinoteCJK /Encoding /Identity-H "
            f"/DescendantFonts [{cid_font_id} 0 R] /ToUnicode {to_unicode_id} 0 R >>".encode("ascii")
        )
    for page in pages:
        image_ids: dict[int, int] = {}
        opacity_ids: dict[float, int] = {}
        for index, image in enumerate(page.images):
            if image.mime_type == "image/jpeg":
                image_width, image_height = jpeg_size(image.data)
                image_ids[index] = len(objects) + 1
                objects.append(
                    (
                        f"<< /Type /XObject /Subtype /Image /Width {image_width} /Height {image_height} "
                        "/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode "
                        f"/Length {len(image.data)} >>\nstream\n"
                    ).encode("ascii")
                    + image.data
                    + b"\nendstream"
                )
            elif image.mime_type == "image/png":
                image_width, image_height, rgb, alpha = png_to_pdf_image(image.data)
                alpha_id = None
                if alpha is not None:
                    alpha_id = len(objects) + 1
                    compressed_alpha = zlib.compress(alpha)
                    objects.append(
                        (
                            f"<< /Type /XObject /Subtype /Image /Width {image_width} /Height {image_height} "
                            "/ColorSpace /DeviceGray /BitsPerComponent 8 /Filter /FlateDecode "
                            f"/Length {len(compressed_alpha)} >>\nstream\n"
                        ).encode("ascii")
                        + compressed_alpha
                        + b"\nendstream"
                    )
                image_ids[index] = len(objects) + 1
                compressed_rgb = zlib.compress(rgb)
                mask = f" /SMask {alpha_id} 0 R" if alpha_id else ""
                objects.append(
                    (
                        f"<< /Type /XObject /Subtype /Image /Width {image_width} /Height {image_height} "
                        "/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode "
                        f"/Length {len(compressed_rgb)}{mask} >>\nstream\n"
                    ).encode("ascii")
                    + compressed_rgb
                    + b"\nendstream"
                )
        for opacity in sorted({stroke.opacity for stroke in page.strokes}):
            opacity_ids[opacity] = len(objects) + 1
            objects.append(f"<< /Type /ExtGState /CA {fmt(opacity)} /ca {fmt(opacity)} >>".encode("ascii"))
        hl_xobjects: dict[int, str] = {}
        hl_form_ids: dict[str, int] = {}
        if mode == "bezier":
            for s_idx, stroke in enumerate(ordered_strokes(page)):
                if not stroke.layer_visible or not is_highlighter(stroke) or stroke.opacity >= 0.999:
                    continue
                hl_cmds, _ = _pdf_bezier_commands(stroke, page.height)
                if not hl_cmds:
                    continue
                hl_stream = zlib.compress(("\n".join(hl_cmds) + "\n").encode("ascii"), 6)
                xo_name = f"HL{s_idx}"
                hl_form_id = len(objects) + 1
                objects.append(
                    (
                        f"<< /Type /XObject /Subtype /Form /BBox [0 0 {fmt(page.width)} {fmt(page.height)}] "
                        f"/Group << /Type /Group /S /Transparency /I true >> "
                        f"/Filter /FlateDecode /Length {len(hl_stream)} >>\nstream\n"
                    ).encode("ascii")
                    + hl_stream
                    + b"\nendstream"
                )
                hl_xobjects[s_idx] = xo_name
                hl_form_ids[xo_name] = hl_form_id
        patterns, masks = pdf_tape_resources(page, tape, objects)
        stream = pdf_stream(page, pdf_font, mode, hl_xobjects or None, tape)
        if mode == "classic":
            # 旧算法保持原样：内容流不压缩，便于与历史输出逐字节比对。
            content_id = len(objects) + 1
            page_id = content_id + 1
            objects.append(f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"endstream")
        else:
            # 内容流是纯数字文本，Flate 无损压缩还能再小三分之一。实测第 6 级
            # 比第 9 级略小而且快三倍，这里显式写出来。
            compressed = zlib.compress(stream, 6)
            content_id = len(objects) + 1
            page_id = content_id + 1
            objects.append(
                f"<< /Length {len(compressed)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
                + compressed
                + b"\nendstream"
            )
        xobj_parts = [f"/Im{index} {object_id} 0 R" for index, object_id in image_ids.items()]
        xobj_parts.extend(f"/{name} {object_id} 0 R" for name, object_id in hl_form_ids.items())
        xobjects = " ".join(xobj_parts)
        states = " ".join(
            f"/GS{fmt(opacity).replace('.', '_')} {object_id} 0 R"
            for opacity, object_id in opacity_ids.items()
        )
        font_resource = f" /Font << /F1 {font_ref} 0 R >>" if font_ref else ""
        if masks:
            states += " " + masks
        objects.append(
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {fmt(page.width)} {fmt(page.height)}] "
                f"/Contents {content_id} 0 R /Resources << /XObject << {xobjects} >> "
                f"/ExtGState << {states} >>{font_resource}{patterns} >> >>"
            ).encode("ascii")
        )
        page_ids.append(page_id)
    kids = " ".join(f"{page_id} 0 R" for page_id in page_ids)
    objects[1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")

    output = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(output))
        output.extend(f"{index} 0 obj\n".encode("ascii"))
        output.extend(obj)
        output.extend(b"\nendobj\n")
    xref = len(output)
    output.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    output.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii")
    )
    # Write through a temp file then atomically replace, so a PDF viewer
    # holding the destination open doesn't abort the export with EPERM.
    import os
    tmp = destination.with_suffix(destination.suffix + ".tmp")
    tmp.write_bytes(output)
    try:
        os.replace(tmp, destination)
    except PermissionError:
        # Windows: target still locked. Keep the .tmp alongside so the user
        # gets the new output, and report the stale file clearly.
        print(f"warning: {destination} 被占用无法覆盖，新输出保存在 {tmp}（请关闭占用该 PDF 的程序后重试）")


def decode_jhinote(data: bytes) -> dict:
    return json.loads(gzip.decompress(data).decode("utf-8"))


def page_color(value: int) -> tuple[int, int, int]:
    color = value & 0xFFFFFFFF
    return (color >> 16 & 0xFF, color >> 8 & 0xFF, color & 0xFF)


def source_name(path: str) -> str:
    return Path(path.replace("\\", "/")).name


def parse_json_field(value: object, fallback: object) -> object:
    """笔记/页面的 data1..data5 里存的是二次编码的 JSON 字符串。"""
    if isinstance(value, (list, dict)):
        return value
    if not value:
        return fallback
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return fallback


def layer_from_entry(entry: dict) -> Layer | None:
    if entry.get("isDelete"):
        return None
    return Layer(
        id=normalize_layer_id(entry.get("layerId")),
        name=str(entry.get("name") or "").strip() or "未命名图层",
        visible=entry.get("visibleStatus", 1) not in (0, False),
        locked=entry.get("lockStatus", 0) not in (0, False),
    )


def parse_note_layers(note_content: dict) -> tuple[list[Layer], str]:
    """从顶层 ``{noteId}.jhinote`` 读出整本笔记的图层定义与绘制顺序。

    ``layerOrderedInfo`` 的下标 0 即最先绘制（最底层）的图层；样本中该顺序
    为 默认图层 → 图层 1 → 图层 2，与三行手写自上而下的版面一致。
    """
    info = parse_json_field(note_content.get("data1"), {})
    if not isinstance(info, dict):
        return [], DEFAULT_LAYER_ID
    by_id: dict[str, Layer] = {}
    for entry in parse_json_field(info.get("canvasLayerList"), []) or []:
        if not isinstance(entry, dict):
            continue
        layer = layer_from_entry(entry)
        if layer is not None:
            by_id[layer.id] = layer
    ordered: list[Layer] = []
    seen: set[str] = set()
    for raw_id in parse_json_field(info.get("layerOrderedInfo"), []) or []:
        layer_id = normalize_layer_id(raw_id)
        if layer_id in by_id and layer_id not in seen:
            ordered.append(by_id[layer_id])
            seen.add(layer_id)
    for layer_id, layer in by_id.items():
        if layer_id not in seen:
            ordered.append(layer)
    raw_active = info.get("activeLayerId")
    active = normalize_layer_id(raw_active) if raw_active else DEFAULT_LAYER_ID
    return ordered, active


def resolve_page_layers(
    page_data: dict, note_layers: list[Layer],
) -> list[Layer]:
    """页面级 ``bindLayerIds`` / ``bindLayerInfos`` 优先，缺失时回落到笔记级定义。"""
    info = parse_json_field(page_data.get("data1"), {})
    if not isinstance(info, dict):
        info = {}
    by_id = {layer.id: layer for layer in note_layers}
    for entry in parse_json_field(info.get("bindLayerInfos"), []) or []:
        if not isinstance(entry, dict):
            continue
        layer = layer_from_entry(entry)
        if layer is not None:
            by_id[layer.id] = layer
    bind_ids = [
        normalize_layer_id(value)
        for value in (parse_json_field(info.get("bindLayerIds"), []) or [])
    ]
    source = bind_ids or [layer.id for layer in note_layers]
    ordered: list[Layer] = []
    seen: set[str] = set()
    for layer_id in source:
        if layer_id in seen:
            continue
        ordered.append(by_id.get(layer_id) or Layer(layer_id, f"图层 {len(ordered) + 1}"))
        seen.add(layer_id)
    return ordered


def attach_layers(
    strokes: list[Stroke], layers: list[Layer], selector=None,
) -> list[Layer]:
    """标注每笔所属图层及其绘制次序，并把 ``selector`` 的取舍写回图层可见性。

    笔迹里出现但元数据没声明的图层会被补到最上层，绝不静默丢笔画。被排除的
    图层仍保留在 ``layers`` 里（``exported=False``），只是渲染时跳过，这样统计
    和报告依然准确。
    """
    if not layers:
        layers.append(Layer(DEFAULT_LAYER_ID, "默认图层"))
    if selector is None:
        # 未显式指定时沿用笔记自身的 visibleStatus。
        selector = make_layer_selector()
    for layer in layers:
        layer.exported = bool(selector(layer))
    index_by_id = {layer.id: index for index, layer in enumerate(layers)}
    for stroke in strokes:
        if stroke.layer not in index_by_id:
            index_by_id[stroke.layer] = len(layers)
            layer = Layer(stroke.layer, f"图层 {len(layers) + 1}")
            layer.exported = bool(selector(layer))
            layers.append(layer)
        stroke.layer_index = index_by_id[stroke.layer]
        stroke.layer_visible = layers[stroke.layer_index].exported
    return layers


def layer_matches(layer: Layer, values: set[str]) -> bool:
    return layer.id in values or layer.name.strip().lower() in values


def make_layer_selector(
    hide_layers: tuple[str, ...] = (),
    only_layers: tuple[str, ...] = (),
    include_hidden: bool = False,
):
    """构造图层筛选器：``--only-layer`` 取交集、``--hide-layer`` 排除。

    名称不分大小写，也可以用图层 id（32 位十六进制或内置的 "0"）。
    """
    hide = {value.strip().lower() for value in hide_layers if value.strip()}
    only = {value.strip().lower() for value in only_layers if value.strip()}

    def selector(layer: Layer) -> bool:
        if only and not layer_matches(layer, only):
            return False
        if hide and layer_matches(layer, hide):
            return False
        if not include_hidden and not layer.visible:
            return False
        return True

    return selector


def safe_filename(value: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", value).strip(" .")
    return cleaned or "layer"


def build_page(
    page_data: dict,
    files: dict[str, bytes],
    bkg_map: dict[str, str] | None = None,
    note_layers: list[Layer] | None = None,
    note_active: str = DEFAULT_LAYER_ID,
    layer_selector=None,
) -> Page:
    ratio = page_data.get("pageRatio") or 0.706
    # 笔迹坐标系的水平宽度恒为 1000；纵向时 height=1000/ratio（高>宽），
    # 横向时 height=1000*ratio（宽>高，长边在水平方向）。
    # 横向页若把 width 取 1000/ratio 会导致笔迹 x[0..1000] 只占 70%≈2/3。
    width = 1000.0
    if page_data.get("pageOrientation") == 1:
        height = 1000.0 * ratio   # 横向：长边=水平 1000，短边=垂直
    else:
        height = 1000.0 / ratio   # 纵向：长边=垂直 1414，短边=水平 1000
    images: list[ImageElement] = []

    # 背景：PDF 导入页（bkgAttachmentId 指向 *_pdf）或图像导入页（指向 *_image）。
    # 解析为满页 JPEG，作为最底层 ImageElement 插入 images 首位（先绘制=底层）。
    bkg_id = page_data.get("bkgAttachmentId") or ""
    if bkg_id and bkg_map and bkg_id in bkg_map:
        bkg_name = bkg_map[bkg_id]
        bkg_data = files.get(bkg_name)
        if bkg_data:
            bkg_bytes = None
            bkg_mime = None
            if bkg_name.endswith("_pdf"):
                # PDF 背景：用 PyMuPDF 等比例渲染指定页面为 JPEG，居中放置
                idx = page_data.get("bkgAttachmentIndex", 0) or 0
                result = render_pdf_page(bkg_data, idx, width, height)
                if result is not None:
                    bkg_bytes, bkg_x, bkg_y, bkg_w, bkg_h = result
                    bkg_mime = "image/jpeg"
                    images.append(ImageElement(
                        data=bkg_bytes, mime_type=bkg_mime,
                        x=bkg_x, y=bkg_y, width=bkg_w, height=bkg_h, angle=0.0,
                    ))
                    bkg_bytes = None  # 防止下方 if bkg_bytes 重复添加
            elif bkg_name.endswith("_image"):
                if bkg_data.startswith(b"\xff\xd8\xff"):
                    bkg_bytes = bkg_data
                    bkg_mime = "image/jpeg"
                elif bkg_data.startswith(b"\x89PNG\r\n\x1a\n"):
                    bkg_bytes = bkg_data
                    bkg_mime = "image/png"
            if bkg_bytes:
                images.append(ImageElement(
                    data=bkg_bytes, mime_type=bkg_mime,
                    x=0.0, y=0.0, width=width, height=height, angle=0.0,
                ))
    texts: list[TextElement] = []
    for element in sorted(page_data.get("pageElement", []), key=lambda item: item.get("positionZ", 0)):
        if element.get("elementType") == 1:
            data = files.get(source_name(element.get("filePath", "")))
            if not data:
                continue
            if data.startswith(b"\xff\xd8\xff"):
                mime_type = "image/jpeg"
            elif data.startswith(b"\x89PNG\r\n\x1a\n"):
                mime_type = "image/png"
            else:
                continue
            element_width = element.get("width", 1) * width
            element_height = element.get("height", 1) * height
            images.append(ImageElement(
                data=data, mime_type=mime_type,
                x=element.get("positionX", 0) * width,
                y=element.get("positionY", 0) * height,
                width=element_width, height=element_height,
                angle=element.get("angle", 0),
            ))
        elif element.get("elementType") == 0:
            html = element.get("html", "")
            scale = element.get("scale", 1.0)
            metadata = parse_json_field(element.get("data1"), {})
            dpi = metadata.get("sourceDpi") if isinstance(metadata, dict) else None
            try:
                src_dpi = int(dpi)
            except (TypeError, ValueError, OverflowError):
                src_dpi = 400
            if src_dpi <= 0:
                src_dpi = 400
            lines = []
            import html as html_mod
            for line_html in html.split("<br>"):
                m = re.search(r'<font color\s*=\s*"#([0-9a-fA-F]+)">.*?<hw_font size\s*=\s*"([^"]+)">(.*?)</hw_font>', line_html, re.DOTALL)
                if not m:
                    continue
                color_hex_val = m.group(1)
                font_size = float(m.group(2))
                text = html_mod.unescape(re.sub(r'<[^>]+>', '', m.group(3)))
                a_val = int(color_hex_val[:2], 16) if len(color_hex_val) >= 8 else 255
                r_val = int(color_hex_val[2:4], 16) if len(color_hex_val) >= 6 else 0
                g_val = int(color_hex_val[4:6], 16) if len(color_hex_val) >= 6 else 0
                b_val = int(color_hex_val[6:8], 16) if len(color_hex_val) >= 6 else 0
                if a_val < 128:
                    continue
                font_px = font_size * scale * src_dpi / 24
                lines.append((text, r_val, g_val, b_val, font_px))
            if lines:
                ex = max(0, element.get("positionX", 0) * width)
                ey = max(0, element.get("positionY", 0) * height)
                texts.append(TextElement(
                    lines=lines,
                    x=ex,
                    y=ey,
                    width=element.get("width", 1) * width,
                    height=element.get("height", 1) * height,
                ))
    strokes: list[Stroke] = []
    for attachment in page_data.get("attachment", []):
        data = files.get(source_name(attachment.get("filePath", "")))
        if data and data.startswith(PENCIL_ENGINE):
            strokes.extend(parse_pencilengine(data))
    layers = resolve_page_layers(page_data, note_layers or [])
    layers = attach_layers(strokes, layers, layer_selector)
    return Page(
        name=f"page-{page_data.get('pageNumber', 0)}",
        width=width,
        height=height,
        background=page_color(page_data.get("pageColor", -1)),
        strokes=strokes,
        images=images,
        texts=texts,
        background_template=page_data.get("background", ""),
        layers=layers,
        active_layer=note_active,
    )


def cairo_border_png(page: Page, outline: str, w: int, h: int, svg2png, destination: Path) -> None:
    # CairoSVG treats luminance masks as alpha masks. Render each border as
    # grayscale instead, then composite it over the unmodified ink using Pillow
    # (already a dependency of CairoSVG). Crop masks to the tape bounds.
    from io import BytesIO
    from PIL import Image

    def raster(svg: str, width: int, height: int):
        data = svg2png(bytestring=svg.encode("utf-8"), output_width=width, output_height=height)
        return Image.open(BytesIO(data))

    image = raster(svg_document(page.name, page, outline, "hide"), w, h).convert("RGB")
    scale = min(w / page.width, h / page.height)
    dx, dy = (w - page.width * scale) / 2, (h - page.height * scale) / 2
    for stroke in ordered_strokes(page):
        if not isinstance(stroke, Tape) or not stroke.layer_visible:
            continue
        x0, y0, x1, y1 = bounds([stroke])
        pad = max(TAPE_BORDER, stroke.base_width) / 2 + 1
        left, top = max(0, math.floor(dx + (x0 - pad) * scale)), max(0, math.floor(dy + (y0 - pad) * scale))
        right, bottom = min(w, math.ceil(dx + (x1 + pad) * scale)), min(h, math.ceil(dy + (y1 + pad) * scale))
        if left >= right or top >= bottom:
            continue
        mw, mh = right - left, bottom - top
        svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{mw}" height="{mh}">'
               f'<rect width="100%" height="100%" fill="black"/>'
               f'<g transform="translate({dx-left} {dy-top}) scale({scale})">'
               f'{svg_tape_mask(stroke)}</g></svg>')
        image.paste(stroke.color, (left, top, right, bottom), raster(svg, mw, mh).convert("L"))
    image.save(destination)


def write_pngs(destination: Path, pages: list[Page], pdf_path: Path, ppi: float,
               paper: str, outline: str, tape: str) -> None:
    pdf = None
    try:
        from cairosvg import svg2png
    except (ImportError, OSError) as exc:
        # On Windows the Python package may be installed but libcairo absent.
        try:
            import fitz
        except ImportError:
            print(f"warning: CairoSVG unavailable ({exc}); install CairoSVG with Cairo or PyMuPDF for PNG export")
            return
        print("  CairoSVG unavailable; rendering PNG from PDF with PyMuPDF")
        pdf = fitz.open(pdf_path)
    try:
        pw, ph = paper_size(paper, ppi)
        scale = min(pw / max(p.width for p in pages), ph / max(p.height for p in pages))
        png_dir = destination / "png"
        png_dir.mkdir(parents=True, exist_ok=True)
        for index, page in enumerate(pages):
            png_path = png_dir / f"{page.name}.png"
            w, h = max(1, round(page.width * scale)), max(1, round(page.height * scale))
            if pdf is not None:
                pdf_page = pdf[index]
                matrix = fitz.Matrix(w / pdf_page.rect.width, h / pdf_page.rect.height)
                pdf_page.get_pixmap(matrix=matrix).save(png_path)
            elif tape == "border" and any(isinstance(s, Tape) and s.layer_visible for s in page.strokes):
                cairo_border_png(page, outline, w, h, svg2png, png_path)
            else:
                svg = (destination / "svg" / f"{page.name}.svg").read_bytes()
                svg2png(bytestring=svg, write_to=str(png_path), output_width=w, output_height=h)
            print(f"    {png_path.name}  {w}x{h}  @{ppi:.0f}ppi")
    finally:
        if pdf is not None:
            pdf.close()


def export_archive(
    archive_path: Path,
    output_root: Path,
    ppi: float = 0,
    paper: str = "a4",
    split_layers: bool = False,
    include_hidden: bool = False,
    hide_layers: tuple[str, ...] = (),
    only_layers: tuple[str, ...] = (),
    outline: str = "compact",
    tape: str = "show",
) -> Path:
    output_root.mkdir(parents=True, exist_ok=True)
    stem = archive_path.stem
    destination = output_root / stem
    suffix = 2
    # Reserve a fresh directory so reruns and same-named inputs never mix files.
    while True:
        try:
            destination.mkdir()
            break
        except FileExistsError:
            destination = output_root / f"{stem}-{suffix}"
            suffix += 1
    raw = destination / "raw"
    svg_dir = destination / "svg"
    raw.mkdir(parents=True, exist_ok=True)
    svg_dir.mkdir(parents=True, exist_ok=True)
    pages: list[Page] = []
    unsupported: list[str] = []
    note_layers: list[Layer] = []
    note_active = DEFAULT_LAYER_ID
    selector = make_layer_selector(hide_layers, only_layers, include_hidden)

    with zipfile.ZipFile(archive_path) as archive:
        files = {Path(info.filename).name: archive.read(info) for info in archive.infolist() if not info.is_dir()}
        page_data: list[dict] = []
        # 笔记级附件映射：bkgAttachmentId -> 背景文件名（*_pdf / *_image）
        bkg_map: dict[str, str] = {}
        for info in archive.infolist():
            if info.is_dir():
                continue
            data = files[Path(info.filename).name]
            name = Path(info.filename).name
            if info.filename.startswith("pages/") and info.filename.endswith(".jhinote"):
                page_data.append(decode_jhinote(data)["customNotePageContent"])
            elif is_penkit_block(data):
                unsupported.append(f"{name}: PENKITINFENG infinite-canvas block (see hinote_infinite.py)")
            elif "/" not in info.filename and name.endswith(".jhinote") and name != "custom_md.jhinote":
                # 顶层 {noteId}.jhinote：解析 attachment[] 建立 id -> filePath 映射，
                # 并读取 hinote_1.0.6 的整本笔记图层定义。
                try:
                    note_obj = decode_jhinote(data)
                    note_content = note_obj.get("customNoteContent", {})
                    for att in note_content.get("attachment", []):
                        fp = att.get("filePath", "")
                        if fp:
                            bkg_map[att.get("id", "")] = source_name(fp)
                    note_layers, note_active = parse_note_layers(note_content)
                except Exception:
                    pass

        for data in sorted(page_data, key=lambda item: item.get("pageNumber", 0)):
            page = build_page(data, files, bkg_map, note_layers, note_active, selector)
            if page.strokes or page.images or page.texts or grid_spec(page.background_template):
                title = f"{archive_path.name}: {page.name}"
                (svg_dir / f"{page.name}.svg").write_text(svg_document(title, page, outline, tape), encoding="utf-8")
                pages.append(page)

    if split_layers and pages:
        layers_dir = svg_dir / "layers"
        layers_dir.mkdir(parents=True, exist_ok=True)
        for page in pages:
            for layer_index, layer in enumerate(page.layers):
                if not layer.exported:
                    continue
                # 按图层导出的 SVG 只含页面背景、网格与该层笔迹；图片/文本框
                # 在格式里没有图层归属，因此不重复出现在每一层里。
                subset = Page(
                    name=page.name,
                    width=page.width,
                    height=page.height,
                    background=page.background,
                    strokes=[s for s in page.strokes if s.layer_index == layer_index],
                    images=[],
                    texts=[],
                    background_template=page.background_template,
                    layers=[layer],
                )
                if not subset.strokes:
                    continue
                filename = f"{page.name}-{safe_filename(layer.name)}.svg"
                title = f"{archive_path.name}: {page.name} / {layer.name}"
                (layers_dir / filename).write_text(svg_document(title, subset, outline, tape), encoding="utf-8")

    if pages:
        pdf_path = destination / f"{archive_path.stem}.pdf"
        write_pdf(pdf_path, pages, outline, tape)
        if ppi > 0:
            write_pngs(destination, pages, pdf_path, ppi, paper, outline, tape)
    land = sum(1 for p in pages if p.width > p.height)
    lines = [f"# {archive_path.name} 矢量导出", "", f"- 已导出完整页面：{len(pages)}"]
    if pages:
        lines.append(f"- PDF：`{archive_path.stem}.pdf`，{len(pages)} 页")
        tape_count = sum(isinstance(s, Tape) for page in pages for s in page.strokes)
        if tape_count:
            lines.append(f"- 原笔记含 {tape_count} 条胶带，导出模式：`{tape}`")
        if land:
            lines.append(f"- 横向（landscape）页面：{land} · 纵向（portrait）页面：{len(pages) - land}")
    layer_report = layer_report_lines(pages, note_active, split_layers)
    if layer_report:
        lines.extend(["", "## 图层", "", *layer_report])
    if unsupported:
        lines.extend(["", "## 未导出笔迹", "", *[f"- {item}" for item in unsupported]])
    (destination / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return destination


def layer_report_lines(pages: list[Page], active_layer: str, split_layers: bool) -> list[str]:
    """汇总每页图层；单图层且无名字信息的旧笔记不产生这一节。"""
    if not pages:
        return []
    aggregate: dict[str, dict] = {}
    order: list[str] = []
    multi = False
    for page in pages:
        if len(page.layers) > 1:
            multi = True
        counts: dict[str, int] = {}
        tapes: dict[str, int] = {}
        for stroke in page.strokes:
            counter = tapes if isinstance(stroke, Tape) else counts
            counter[stroke.layer] = counter.get(stroke.layer, 0) + 1
        for layer in page.layers:
            if layer.id not in aggregate:
                aggregate[layer.id] = {
                    "name": layer.name, "visible": layer.visible, "exported": layer.exported,
                    "strokes": 0, "tapes": 0,
                }
                order.append(layer.id)
            aggregate[layer.id]["strokes"] += counts.get(layer.id, 0)
            aggregate[layer.id]["tapes"] += tapes.get(layer.id, 0)
            aggregate[layer.id]["visible"] = aggregate[layer.id]["visible"] and layer.visible
            aggregate[layer.id]["exported"] = aggregate[layer.id]["exported"] and layer.exported
    if not multi and len(order) <= 1 and order and order[0] == DEFAULT_LAYER_ID:
        return []
    lines = [f"共 {len(order)} 个图层，按「先画底层」的顺序合成：", ""]
    for layer_id in order:
        info = aggregate[layer_id]
        if not info["exported"]:
            state = "未导出"
        elif info["visible"]:
            state = "可见"
        else:
            state = "笔记内隐藏，本次仍导出"
        if layer_id == active_layer:
            state += " · 当前图层"
        extra = f"，{info['tapes']} 条胶带" if info["tapes"] else ""
        lines.append(f"- {info['name']}（`{layer_id}`）：{info['strokes']} 笔{extra} · {state}")
    if split_layers:
        lines.extend(["", "- 按图层导出：`svg/layers/`（每层一张 SVG，含页面背景与网格）"])
    return lines


PAPER_SIZES = {
    "a4": (210, 297),
    "a3": (297, 420),
    "a5": (148, 210),
    "letter": (215.9, 279.4),
    "legal": (215.9, 355.6),
}


def paper_size(name: str, ppi: float) -> tuple[int, int]:
    """Convert a paper size name + PPI to pixel dimensions (width, height)."""
    key = name.lower().replace("-", "").replace("_", "")
    if key in PAPER_SIZES:
        mm_w, mm_h = PAPER_SIZES[key]
        return (round(mm_w * ppi / 25.4), round(mm_h * ppi / 25.4))
    if "x" in name:
        parts = name.split("x")
        return (int(parts[0]), int(parts[1]))
    raise ValueError(f"Unknown paper size: {name}")



def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archives", nargs="+", type=Path)
    parser.add_argument("-o", "--output", type=Path, default=Path("out"))
    parser.add_argument("--ppi", type=float, default=0, help="Export PNG at this PPI (e.g. 300)")
    parser.add_argument(
        "--size", type=str, default="a4",
        help='Paper size: a4/a3/a5/letter/legal or WxH (default a4)',
    )
    parser.add_argument(
        "--split-layers", action="store_true",
        help="Also write one SVG per layer under svg/layers/",
    )
    parser.add_argument(
        "--all-layers", action="store_true",
        help="Include layers the note marked as hidden (default: skip them)",
    )
    parser.add_argument(
        "--hide-layer", action="append", default=[], metavar="NAME|ID",
        help="Skip this layer; repeatable, matches the layer name or its id",
    )
    parser.add_argument(
        "--only-layer", action="append", default=[], metavar="NAME|ID",
        help="Keep only these layers; repeatable, matches the layer name or its id",
    )
    parser.add_argument(
        "--tape", choices=("show", "border", "hide"), default="show",
        help="Tape display: show colors and patterns (default), draw borders only, or hide tape",
    )
    parser.add_argument(
        "--outline", choices=OUTLINE_MODES, default="compact",
        help="Stroke outline algorithm: compact merges collinear capsules (default); "
             "bezier uses Catmull-Rom cubic Beziers with native round-cap strokes and "
             "transparency-group highlighters; classic matches pre-optimisation output",
    )
    args = parser.parse_args()
    for archive in args.archives:
        print(export_archive(
            archive,
            args.output,
            args.ppi,
            args.size,
            split_layers=args.split_layers,
            include_hidden=args.all_layers,
            hide_layers=tuple(args.hide_layer),
            only_layers=tuple(args.only_layer),
            outline=args.outline,
            tape=args.tape,
        ))


if __name__ == "__main__":
    main()
