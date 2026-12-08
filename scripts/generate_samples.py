#!/usr/bin/env python3
"""生成 APNG 选帧服务的好/坏样片（仅用 Python 标准库）。

产出（默认写入仓库下 ``samples/``）：

好样片
------
* ``good_intro.apng`` —— 任务要求的主样片：画布 2048×2048、非隔行 8 位 RGBA；
  第 0 帧（IDAT 默认图）是**独立封面**，用私有 ancillary 块 ``cvMn`` 声明
  “封面不计入动画帧号”；其后是 **120 个动画帧**（fcTL+fdAT，帧号 1..120），
  包含大量局部矩形帧（移动徽章、宽幅字幕条、贴边帧）、4 个整幅关键帧，
  并覆盖 dispose=NONE/BACKGROUND/PREVIOUS 与 blend=SOURCE/OVER 全部组合。
* ``good_standard_120.apng`` —— 严格标准 APNG：acTL.num_frames=120、120 个 fcTL，
  不带封面标记，用于验证普通 APNG 的帧号/帧数。
* ``plain_cover.png`` —— 独立静态封面 PNG（验证普通 PNG 上传路径）。
* ``expected/`` —— 若干参考还原帧 PNG（可直接用看图工具/ImageMagick 目检）。
* ``manifest.json`` —— 每个参考还原帧的 raw RGBA SHA-256、矩形、处置/混合参数，
  供 ``tests/selftest.py`` 逐帧像素级比对。

坏样片（每个都应被服务整片拒收并返回中文原因）
----------------------------------------------
* ``bad_signature.apng``        签名错误
* ``bad_crc_fctl.apng``         fcTL 帧控制块 CRC 错
* ``bad_crc_fdat.apng``         fdAT 帧数据块 CRC 错
* ``bad_rect.apng``             fcTL 帧矩形越界（CRC 已重算，排除 CRC 干扰）
* ``bad_truncated.apng``        整文件中途截断
* ``bad_truncated_frame.apng``  截断在 fcTL 之后、帧数据之前
* ``bad_truncated_data.apng``   截断在 fdAT 帧数据中间
* ``bad_interlaced.apng``       IHDR 声明隔行（CRC 已重算）

用法：
    python3 scripts/generate_samples.py [--output samples] [--frames 120] [--size 2048]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import shutil
import struct
import zlib
from pathlib import Path

SIG = b"\x89PNG\r\n\x1a\n"

# ---------------------------------------------------------------------------
# 5x7 点阵字体（仅包含样片用到的字符）
# ---------------------------------------------------------------------------
FONT: dict[str, list[str]] = {
    " ": ["....."] * 7,
    "-": [".....", ".....", ".....", "#####", ".....", ".....", "....."],
    ".": [".....", ".....", ".....", ".....", ".....", ".##..", ".##.."],
    "0": [".###.", "#...#", "#..##", "#.#.#", "##..#", "#...#", ".###."],
    "1": ["..#..", ".##..", "..#..", "..#..", "..#..", "..#..", ".###."],
    "2": [".###.", "#...#", "....#", "...#.", "..#..", ".#...", "#####"],
    "3": ["####.", "....#", "....#", ".###.", "....#", "....#", "####."],
    "4": ["...#.", "..##.", ".#.#.", "#..#.", "#####", "...#.", "...#."],
    "5": ["#####", "#....", "####.", "....#", "....#", "#...#", ".###."],
    "6": ["..##.", ".#...", "#....", "####.", "#...#", "#...#", ".###."],
    "7": ["#####", "....#", "...#.", "..#..", ".#...", ".#...", ".#..."],
    "8": [".###.", "#...#", "#...#", ".###.", "#...#", "#...#", ".###."],
    "9": [".###.", "#...#", "#...#", ".####", "....#", "...#.", ".##.."],
    "A": [".###.", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"],
    "B": ["####.", "#...#", "#...#", "####.", "#...#", "#...#", "####."],
    "C": [".####", "#....", "#....", "#....", "#....", "#....", ".####"],
    "D": ["####.", "#...#", "#...#", "#...#", "#...#", "#...#", "####."],
    "E": ["#####", "#....", "#....", "####.", "#....", "#....", "#####"],
    "F": ["#####", "#....", "#....", "####.", "#....", "#....", "#...."],
    "G": [".####", "#....", "#....", "#.###", "#...#", "#...#", ".####"],
    "H": ["#...#", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"],
    "I": ["#####", "..#..", "..#..", "..#..", "..#..", "..#..", "#####"],
    "K": ["#...#", "#..#.", "#.#..", "##...", "#.#..", "#..#.", "#...#"],
    "L": ["#....", "#....", "#....", "#....", "#....", "#....", "#####"],
    "M": ["#...#", "##.##", "#.#.#", "#.#.#", "#...#", "#...#", "#...#"],
    "N": ["#...#", "##..#", "#.#.#", "#..##", "#...#", "#...#", "#...#"],
    "O": [".###.", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."],
    "P": ["####.", "#...#", "#...#", "####.", "#....", "#....", "#...."],
    "R": ["####.", "#...#", "#...#", "####.", "#.#..", "#..#.", "#...#"],
    "S": [".####", "#....", "#....", ".###.", "....#", "....#", "####."],
    "T": ["#####", "..#..", "..#..", "..#..", "..#..", "..#..", "..#.."],
    "U": ["#...#", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."],
    "V": ["#...#", "#...#", "#...#", "#...#", ".#.#.", ".#.#.", "..#.."],
    "W": ["#...#", "#...#", "#...#", "#.#.#", "#.#.#", "##.##", "#...#"],
    "X": ["#...#", "#...#", ".#.#.", "..#..", ".#.#.", "#...#", "#...#"],
    "Y": ["#...#", "#...#", ".#.#.", "..#..", "..#..", "..#..", "..#.."],
    "Z": ["#####", "....#", "...#.", "..#..", ".#...", "#....", "#####"],
    "J": ["..###", "...#.", "...#.", "...#.", "#..#.", "#..#.", ".##.."],
    "Q": [".###.", "#...#", "#...#", "#...#", "#.#.#", "#..#.", ".##.#"],
}


# ---------------------------------------------------------------------------
# 小绘图库（在紧耦合 RGBA bytearray 上作画）
# ---------------------------------------------------------------------------
RGBA = tuple[int, int, int, int]


def new_buf(w: int, h: int) -> bytearray:
    return bytearray(w * h * 4)


def blend_px(buf: bytearray, w: int, h: int, x: int, y: int,
             color: RGBA) -> None:
    if x < 0 or y < 0 or x >= w or y >= h:
        return
    r, g, b, a = color
    i = (y * w + x) * 4
    if a == 255:
        buf[i:i + 4] = bytes((r, g, b, 255))
    elif a > 0:
        da = buf[i + 3]
        if da == 0:
            buf[i:i + 4] = bytes((r, g, b, a))
            return
        inv = 255 - a
        oa = a + (da * inv) // 255
        if oa == 0:
            buf[i:i + 4] = b"\x00\x00\x00\x00"
            return
        buf[i] = (r * a + buf[i] * da * inv // 255) // oa
        buf[i + 1] = (g * a + buf[i + 1] * da * inv // 255) // oa
        buf[i + 2] = (b * a + buf[i + 2] * da * inv // 255) // oa
        buf[i + 3] = oa


def fill_rect(buf: bytearray, w: int, h: int, x0: int, y0: int,
              x1: int, y1: int, color: RGBA) -> None:
    """填充闭区间矩形；alpha=255 时走整行切片（快）。"""
    x0 = max(0, x0); y0 = max(0, y0)
    x1 = min(w - 1, x1); y1 = min(h - 1, y1)
    if x0 > x1 or y0 > y1:
        return
    r, g, b, a = color
    if a == 255:
        row = bytes((r, g, b, 255)) * (x1 - x0 + 1)
        for y in range(y0, y1 + 1):
            off = (y * w + x0) * 4
            buf[off:off + len(row)] = row
    else:
        for y in range(y0, y1 + 1):
            for x in range(x0, x1 + 1):
                blend_px(buf, w, h, x, y, color)


def v_gradient(buf: bytearray, w: int, h: int, top: RGBA, bottom: RGBA) -> None:
    for y in range(h):
        t = y / max(1, h - 1)
        r = int(top[0] + (bottom[0] - top[0]) * t)
        g = int(top[1] + (bottom[1] - top[1]) * t)
        b = int(top[2] + (bottom[2] - top[2]) * t)
        row = bytes((r, g, b, 255)) * w
        off = y * w * 4
        buf[off:off + w * 4] = row


def fill_circle(buf: bytearray, w: int, h: int, cx: int, cy: int,
                rad: int, color: RGBA) -> None:
    """实心圆（按行跨度切片，opaque 很快）。"""
    r, g, b, a = color
    for dy in range(-rad, rad + 1):
        span = int(math.sqrt(max(0, rad * rad - dy * dy)))
        y = cy + dy
        if y < 0 or y >= h:
            continue
        x0 = max(0, cx - span)
        x1 = min(w - 1, cx + span)
        if x0 > x1:
            continue
        if a == 255:
            row = bytes((r, g, b, 255)) * (x1 - x0 + 1)
            off = (y * w + x0) * 4
            buf[off:off + len(row)] = row
        else:
            for x in range(x0, x1 + 1):
                blend_px(buf, w, h, x, y, color)


def draw_ring(buf: bytearray, w: int, h: int, cx: int, cy: int,
              rad: int, thickness: int, color: RGBA, step_deg: int = 3) -> None:
    for deg in range(0, 360, step_deg):
        a = math.radians(deg)
        x = int(round(cx + rad * math.cos(a)))
        y = int(round(cy + rad * math.sin(a)))
        t = thickness // 2
        fill_rect(buf, w, h, x - t, y - t, x + t, y + t, color)


def draw_text(buf: bytearray, w: int, h: int, text: str, x: int, y: int,
             scale: int, color: RGBA) -> int:
    """绘制 5x7 点阵文本，返回文本总宽度。"""
    cx = x
    for ch in text.upper():
        glyph = FONT.get(ch, FONT[" "])
        for row in range(7):
            line = glyph[row]
            for col in range(5):
                if line[col] == "#":
                    px = cx + col * scale
                    py = y + row * scale
                    fill_rect(buf, w, h, px, py,
                              px + scale - 1, py + scale - 1, color)
        cx += 6 * scale  # 5 像素字形 + 1 像素间距
    return cx - x - scale


def text_width(text: str, scale: int) -> int:
    return len(text) * 6 * scale - scale


def hsv(h: float, s: float, v: float) -> RGBA:
    h = (h % 360) / 360.0
    i = int(h * 6)
    f = h * 6 - i
    p = v * (1 - s)
    q = v * (1 - f * s)
    t = v * (1 - (1 - f) * s)
    r_, g_, b_ = [
        (v, t, p), (q, v, p), (p, v, t),
        (p, q, v), (t, p, v), (v, p, q),
    ][i % 6]
    return (int(r_ * 255), int(g_ * 255), int(b_ * 255), 255)


# ---------------------------------------------------------------------------
# 场景构造：每个函数返回该帧【矩形】的紧凑 RGBA 缓冲 + 矩形参数
# ---------------------------------------------------------------------------
PALETTES = [
    ((11, 16, 53), (59, 29, 110), (14, 90, 107)),     # 深蓝紫青（封面）
    ((20, 8, 48), (96, 24, 110), (12, 120, 130)),     # 紫红
    ((6, 32, 58), (16, 84, 120), (24, 160, 140)),     # 蓝绿
    ((48, 12, 24), (120, 40, 30), (200, 120, 40)),    # 暖橙
    ((10, 10, 30), (30, 40, 90), (10, 160, 200)),     # 终场青蓝
]


def build_cover(W: int, H: int, rng: random.Random) -> tuple[bytearray, int, int]:
    """独立封面：整幅 2048² 海报。"""
    buf = new_buf(W, H)
    top, mid, bot = PALETTES[0]
    # 三段式纵向渐变
    for y in range(H):
        t = y / (H - 1)
        if t < 0.55:
            u = t / 0.55
            c0, c1 = top, mid
        else:
            u = (t - 0.55) / 0.45
            c0, c1 = mid, bot
        r = int(c0[0] + (c1[0] - c0[0]) * u)
        g = int(c0[1] + (c1[1] - c0[1]) * u)
        b = int(c0[2] + (c1[2] - c0[2]) * u)
        row = bytes((r, g, b, 255)) * W
        off = y * W * 4
        buf[off:off + W * 4] = row

    # 星点
    for _ in range(260):
        sx = rng.randrange(W)
        sy = rng.randrange(H)
        ss = rng.choice((2, 2, 3, 4))
        a = rng.randrange(60, 220)
        fill_rect(buf, W, H, sx, sy, sx + ss - 1, sy + ss - 1,
                  (255, 255, 255, a))

    # 同心环装饰
    draw_ring(buf, W, H, W // 2, 820, 720, 10, (120, 220, 255, 70))
    draw_ring(buf, W, H, W // 2, 820, 560, 8, (255, 120, 220, 90))
    draw_ring(buf, W, H, W // 2, 820, 420, 6, (255, 255, 255, 120))
    fill_circle(buf, W, H, W // 2, 820, 250, (255, 255, 255, 18))
    fill_circle(buf, W, H, W // 2, 820, 180, (120, 220, 255, 40))

    # 中央卡片
    cx0, cy0, cx1, cy1 = 284, 560, W - 284, 1240
    fill_rect(buf, W, H, cx0, cy0, cx1, cy1, (8, 10, 34, 150))
    fill_rect(buf, W, H, cx0, cy0, cx1, cy0 + 6, (90, 200, 255, 255))
    fill_rect(buf, W, H, cx0, cy1 - 6, cx1, cy1, (255, 90, 200, 255))
    fill_rect(buf, W, H, cx0, cy0, cx0 + 6, cy1, (90, 200, 255, 255))
    fill_rect(buf, W, H, cx1 - 6, cy0, cx1, cy1, (255, 90, 200, 255))

    title = "APNG INTRO"
    ts = 26
    tw = text_width(title, ts)
    draw_text(buf, W, H, title, (W - tw) // 2, 700, ts, (255, 255, 255, 255))

    sub = "FRAME PICKER 2048"
    ss = 8
    sw = text_width(sub, ss)
    draw_text(buf, W, H, sub, (W - sw) // 2, 940, ss, (150, 225, 255, 255))

    tag = "STANDBY PNG EXPORT"
    gs = 6
    gw = text_width(tag, gs)
    draw_text(buf, W, H, tag, (W - gw) // 2, 1100, gs, (255, 210, 140, 255))

    foot = "COVER - NOT COUNTED AS ANIMATION FRAME"
    fs = 4
    fw_ = text_width(foot, fs)
    draw_text(buf, W, H, foot, (W - fw_) // 2, 1760, fs, (200, 200, 230, 230))
    return buf, 0, 0


def build_badge(k: int, W: int, H: int, *, edge: tuple[int, int, int] | None = None,
                size: int | None = None) -> tuple[bytearray, int, int, int, int]:
    """移动数字徽章（局部帧）。返回 (buf, x, y, w, h)。"""
    if edge is not None:
        x, y, s = edge
    else:
        s = size or (280 + (k % 5) * 40)
        cx = W // 2 + int(640 * math.sin(k * 0.21))
        cy = H // 2 + int(520 * math.cos(k * 0.17))
        x = max(0, min(W - s, cx - s // 2))
        y = max(0, min(H - s, cy - s // 2))
    buf = new_buf(s, s)

    even = (k % 2 == 0)  # 偶数帧用 OVER + 半透明；奇数帧用 SOURCE + 不透明圆角
    base = hsv((k * 47) % 360, 0.62, 0.92)
    if even:
        fill_rect(buf, s, s, 0, 0, s - 1, s - 1, (base[0], base[1], base[2], 205))
    else:
        # 圆角方块：四角清透明，由 SOURCE 替换画布时会真正“挖空”
        rad = s // 8
        base_rgba = (base[0], base[1], base[2], 255)
        # 右半主体 + 中部横带，覆盖圆角矩形的大部分区域
        fill_rect(buf, s, s, rad, 0, s - 1, s - 1, base_rgba)
        fill_rect(buf, s, s, 0, rad, s - 1, s - 1 - rad, base_rgba)
        # 四个圆角补圆
        fill_circle(buf, s, s, rad, rad, rad, base_rgba)
        fill_circle(buf, s, s, s - 1 - rad, rad, rad, base_rgba)
        fill_circle(buf, s, s, rad, s - 1 - rad, rad, base_rgba)
        fill_circle(buf, s, s, s - 1 - rad, s - 1 - rad, rad, base_rgba)

    # 内圆与环
    fill_circle(buf, s, s, s // 2, s // 2 - s // 22, int(s * 0.34),
                (255, 255, 255, 60 if even else 46))
    draw_ring(buf, s, s, s // 2, s // 2 - s // 22, int(s * 0.34),
              max(4, s // 60), (255, 255, 255, 230), step_deg=6)

    # 大号帧号
    num = str(k)
    scale = max(3, min(s // 22, 18))
    nw = text_width(num, scale)
    draw_text(buf, s, s, num, (s - nw) // 2, s // 2 - int(7 * scale / 2) - s // 12,
              scale, (255, 255, 255, 255))

    # 顶部小标签
    lab = "FRAME"
    ls = max(2, s // 95)
    lw = text_width(lab, ls)
    draw_text(buf, s, s, lab, (s - lw) // 2, max(6, s // 28), ls,
              (255, 255, 255, 220))
    return buf, x, y, s, s


def build_bar(k: int, W: int, H: int) -> tuple[bytearray, int, int, int, int]:
    """宽幅字幕条局部帧。"""
    w, h = 1792, 180
    x = 128
    y = 1480 + (k * 53) % 260
    buf = new_buf(w, h)
    fill_rect(buf, w, h, 0, 0, w - 1, h - 1, (6, 10, 28, 205))
    fill_rect(buf, w, h, 0, 0, 22, h - 1, (90, 200, 255, 255))
    fill_rect(buf, w, h, w - 22, 0, w - 1, h - 1, (255, 90, 200, 255))
    text = f"STANDBY READY FRAME {k:03d}"
    scale = 12
    tw_ = text_width(text, scale)
    draw_text(buf, w, h, text, (w - tw_) // 2, (h - 7 * scale) // 2, scale,
              (235, 245, 255, 255))
    return buf, x, y, w, h


def build_keyframe(k: int, W: int, H: int, scene: int) -> tuple[bytearray, int, int, int, int]:
    """整幅关键帧（场景切换，SOURCE 不透明）。"""
    buf = new_buf(W, H)
    top, mid, bot = PALETTES[scene % len(PALETTES)]
    v_gradient(buf, W, H, top + (255,), mid + (255,))
    # 大几何构图
    fill_circle(buf, W, H, W // 2, 900, 620, (255, 255, 255, 14))
    draw_ring(buf, W, H, W // 2, 900, 620, 12, (255, 255, 255, 150))
    draw_ring(buf, W, H, W // 2, 900, 480, 10, (120, 220, 255, 180))
    for i in range(12):
        ang = i * math.tau / 12
        cx = W // 2 + int(760 * math.cos(ang))
        cy = 900 + int(560 * math.sin(ang))
        fill_circle(buf, W, H, cx, cy, 26, hsv(i * 30 + scene * 40, 0.7, 0.95))
    titles = {1: "SCENE 01", 2: "SCENE 02", 3: "SCENE 03", 4: "FINALE 120"}
    title = titles.get(scene, f"SCENE {scene}")
    ts = 30 if len(title) <= 9 else 24
    tw_ = text_width(title, ts)
    # 文字底卡
    card_w = tw_ + 160
    fill_rect(buf, W, H, (W - card_w) // 2, 760, (W + card_w) // 2, 1080,
              (0, 0, 0, 120))
    draw_text(buf, W, H, title, (W - tw_) // 2, 830, ts, (255, 255, 255, 255))
    sub = f"APNG RESTORE DEMO - FRAME {k}"
    ss = 8
    sw_ = text_width(sub, ss)
    draw_text(buf, W, H, sub, (W - sw_) // 2, 1180, ss, (180, 230, 255, 255))
    return buf, 0, 0, W, H


# ---------------------------------------------------------------------------
# 帧计划
# ---------------------------------------------------------------------------
def make_anim_frame(k: int, W: int, H: int) -> dict:
    """k 为动画帧号 1..N。返回 APNG 帧描述（含矩形缓冲与处置/混合）。"""
    if k in (30, 60, 90, 120):
        scene = {30: 1, 60: 2, 90: 3, 120: 4}[k]
        rgba, x, y, w, h = build_keyframe(k, W, H, scene)
        dispose, blend = 0, 0  # 关键帧硬切：NONE + SOURCE
    elif k == 1:
        rgba, x, y, w, h = build_badge(k, W, H, edge=(0, 0, 256))
        dispose, blend = 2, 0  # 贴边 + PREVIOUS
    elif k == 119:
        rgba, x, y, w, h = build_badge(k, W, H, edge=(W - 300, H - 300, 300))
        dispose, blend = 2, 0  # 贴右下角 + PREVIOUS
    elif k % 17 == 0:
        rgba, x, y, w, h = build_bar(k, W, H)
        # 字幕条也走统一处置周期
        dispose = {0: 1, 1: 2, 2: 0, 3: 2, 4: 0}[k % 5]
        blend = 1 if k % 2 == 0 else 0
    else:
        rgba, x, y, w, h = build_badge(k, W, H)
        dispose = {0: 1, 1: 2, 2: 0, 3: 2, 4: 0}[k % 5]
        blend = 1 if k % 2 == 0 else 0

    return {
        "rect": (x, y, w, h),
        "rgba": bytes(rgba),
        "delay_num": 1,
        "delay_den": 100,  # 100 ms
        "dispose": dispose,
        "blend": blend,
        "label": f"anim-{k:03d}",
    }


# ---------------------------------------------------------------------------
# PNG / APNG 写出
# ---------------------------------------------------------------------------
def chunk(ctype: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + ctype + data
            + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF))


def write_png_tight(path: Path, W: int, H: int, rgba: bytes, level: int = 6) -> None:
    raw = bytearray()
    for y in range(H):
        raw.append(0)
        raw += rgba[y * W * 4:(y + 1) * W * 4]
    comp = zlib.compress(bytes(raw), level)
    path.write_bytes(
        SIG + chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", comp) + chunk(b"IEND", b"")
    )


def write_apng(path: Path, W: int, H: int, frames: list[dict],
               num_plays: int = 0, marker: dict | None = None,
               split_large_fdat: bool = True) -> None:
    out = bytearray(SIG)
    out += chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 6, 0, 0, 0))
    out += chunk(b"acTL", struct.pack(">II", len(frames), num_plays))
    if marker is not None:
        out += chunk(b"cvMn", json.dumps(marker, ensure_ascii=False).encode("utf-8"))

    seq = 0
    for i, fr in enumerate(frames):
        x, y, w, h = fr["rect"]
        dn, dd = fr.get("delay_num", 1), fr.get("delay_den", 100)
        out += chunk(b"fcTL", struct.pack(
            ">IIIIIHHBB", seq, w, h, x, y, dn, dd, fr["dispose"], fr["blend"]))
        seq += 1

        raw = bytearray()
        rgba = fr["rgba"]
        for ry in range(h):
            raw.append(0)
            raw += rgba[ry * w * 4:(ry + 1) * w * 4]
        comp = zlib.compress(bytes(raw), 6)

        if i == 0:
            out += chunk(b"IDAT", comp)
        else:
            # 关键帧的大压缩流拆成两个 fdAT 块（各自带序列号），
            # 顺便覆盖“同一帧多个 fdAT”的解析路径。
            if split_large_fdat and len(comp) > 200000:
                mid = len(comp) // 2
                parts = [comp[:mid], comp[mid:]]
            else:
                parts = [comp]
            for part in parts:
                out += chunk(b"fdAT", struct.pack(">I", seq) + part)
                seq += 1
    out += chunk(b"IEND", b"")
    path.write_bytes(bytes(out))


# ---------------------------------------------------------------------------
# 独立参考合成器（与服务端实现分开写，用于像素级交叉核对）
# ---------------------------------------------------------------------------
def iter_composed(W: int, H: int, frames: list[dict]):
    """逐帧产出 (index, canvas)；canvas 是“本帧显示时刻”的活画布，
    调用方必须在迭代进入下一帧之前完成哈希/编码。处置在 yield 之后应用。"""
    canvas = bytearray(W * H * 4)
    for i, fr in enumerate(frames):
        x, y, w, h = fr["rect"]
        src = fr["rgba"]
        saved = None
        if fr["dispose"] == 2:
            saved = bytearray(w * h * 4)
            for ry in range(h):
                s = ((y + ry) * W + x) * 4
                d = ry * w * 4
                saved[d:d + w * 4] = canvas[s:s + w * 4]

        if fr["blend"] == 0:
            for ry in range(h):
                s = ry * w * 4
                d = ((y + ry) * W + x) * 4
                canvas[d:d + w * 4] = src[s:s + w * 4]
        else:
            for ry in range(h):
                for rx in range(w):
                    si = (ry * w + rx) * 4
                    sr, sg, sb, sa = src[si:si + 4]
                    if sa == 0:
                        continue
                    di = ((y + ry) * W + (x + rx)) * 4
                    if sa == 255:
                        canvas[di:di + 4] = src[si:si + 4]
                        continue
                    da = canvas[di + 3]
                    if da == 0:
                        canvas[di:di + 4] = bytes((sr, sg, sb, sa))
                        continue
                    inv = 255 - sa
                    oa = sa + (da * inv) // 255
                    canvas[di] = (sr * sa + canvas[di] * da * inv // 255) // oa
                    canvas[di + 1] = (sg * sa + canvas[di + 1] * da * inv // 255) // oa
                    canvas[di + 2] = (sb * sa + canvas[di + 2] * da * inv // 255) // oa
                    canvas[di + 3] = oa

        yield i, canvas

        if fr["dispose"] == 1:
            row = b"\x00" * (w * 4)
            for ry in range(h):
                d = ((y + ry) * W + x) * 4
                canvas[d:d + w * 4] = row
        elif fr["dispose"] == 2 and saved is not None:
            for ry in range(h):
                s = ry * w * 4
                d = ((y + ry) * W + x) * 4
                canvas[d:d + w * 4] = saved[s:s + w * 4]


def reference_hashes_and_pngs(W: int, H: int, frames: list[dict],
                             png_dir: Path | None, png_indices: set[int]) -> list[str]:
    """流式参考合成：返回每帧 raw RGBA SHA-256；选中帧另存参考 PNG。"""
    hashes: list[str] = []
    for i, canvas in iter_composed(W, H, frames):
        hashes.append(hashlib.sha256(canvas).hexdigest())
        if png_dir is not None and i in png_indices:
            write_png_tight(png_dir / f"frame_{i:04d}.png", W, H, canvas, level=6)
    return hashes


def sha256_raw(buf: bytes) -> str:
    return hashlib.sha256(buf).hexdigest()


# ---------------------------------------------------------------------------
# 坏样片：基于好文件的块级手术
# ---------------------------------------------------------------------------
def parse_chunks(data: bytes) -> list[dict]:
    if data[:8] != SIG:
        raise ValueError("bad signature in source")
    off = 8
    chunks: list[dict] = []
    while off + 8 <= len(data):
        ln = struct.unpack(">I", data[off:off + 4])[0]
        typ = data[off + 4:off + 8]
        body_start = off + 8
        body = data[body_start:body_start + ln]
        crc = data[body_start + ln:body_start + ln + 4]
        chunks.append({"type": typ, "data": bytearray(body), "crc": crc,
                       "start": off, "end": body_start + ln + 4})
        off = body_start + ln + 4
        if typ == b"IEND":
            break
    return chunks


def rebuild(chunks: list[dict], *, recompute_crc: bool = True) -> bytes:
    out = bytearray(SIG)
    for c in chunks:
        body = bytes(c["data"])
        if recompute_crc:
            crc = zlib.crc32(c["type"] + body) & 0xFFFFFFFF
        else:
            crc = struct.unpack(">I", c["crc"])[0]
        out += struct.pack(">I", len(body)) + c["type"] + body + struct.pack(">I", crc)
    return bytes(out)


def write_bad_samples(out_dir: Path, good_path: Path) -> dict:
    good = good_path.read_bytes()
    chunks = parse_chunks(good)
    produced: dict[str, str] = {}

    def write(name: str, data: bytes) -> None:
        p = out_dir / name
        p.write_bytes(data)
        produced[name] = f"{len(data)} bytes"

    # 1) 签名错
    bad_sig = b"NOTPNG!!" + good[8:]
    write("bad_signature.apng", bad_sig)

    # 2a) fcTL CRC 错：破坏第 3 个 fcTL（动画第 2 帧的控制块）的 CRC
    ch = [dict(c, data=bytearray(c["data"]), crc=bytearray(c["crc"])) for c in chunks]
    fctls = [c for c in ch if c["type"] == b"fcTL"]
    target = fctls[2]
    target["crc"][-1] ^= 0xFF
    write("bad_crc_fctl.apng", rebuild(ch, recompute_crc=False))

    # 2b) fdAT CRC 错：破坏第一个 fdAT 的 CRC
    ch = [dict(c, data=bytearray(c["data"]), crc=bytearray(c["crc"])) for c in chunks]
    fdats = [c for c in ch if c["type"] == b"fdAT"]
    target = fdats[0]
    target["crc"][0] ^= 0xFF
    write("bad_crc_fdat.apng", rebuild(ch, recompute_crc=False))

    # 3) 帧矩形越界：把第 2 个 fcTL（动画第 1 帧）的 width 改成 2049，并重算 CRC
    ch = [dict(c, data=bytearray(c["data"]), crc=bytearray(c["crc"])) for c in chunks]
    target = [c for c in ch if c["type"] == b"fcTL"][1]
    struct.pack_into(">I", target["data"], 4, 2049)  # width 字段偏移 4
    write("bad_rect.apng", rebuild(ch, recompute_crc=True))

    # 4a) 整文件截断到一半
    write("bad_truncated.apng", good[: len(good) // 2])

    # 4b) 精确截断在第 3 个 fcTL 的 CRC 之后（下一帧数据缺失）
    cut = fctls[2]["end"]
    write("bad_truncated_frame.apng", good[:cut])

    # 4c) 截断在第一个 fdAT 数据块中间
    first_fdat = fdats[0]
    cut_data = first_fdat["start"] + 8 + 4 + (len(first_fdat["data"]) - 4) // 2
    write("bad_truncated_data.apng", good[:cut_data])

    # 5) 隔行：IHDR interlace 字节置 1，重算 CRC
    ch = [dict(c, data=bytearray(c["data"]), crc=bytearray(c["crc"])) for c in chunks]
    ihdr = next(c for c in ch if c["type"] == b"IHDR")
    ihdr["data"][12] = 1
    write("bad_interlaced.apng", rebuild(ch, recompute_crc=True))

    return produced


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="生成 APNG 选帧服务的好/坏样片")
    ap.add_argument("--output", default=str(Path(__file__).resolve().parents[1] / "samples"),
                   help="输出目录（默认仓库 samples/）")
    ap.add_argument("--frames", type=int, default=120, help="动画帧数量（默认 120，封面另计）")
    ap.add_argument("--size", type=int, default=2048, help="画布边长（默认 2048）")
    args = ap.parse_args()

    out_dir = Path(args.output)
    exp_dir = out_dir / "expected"
    out_dir.mkdir(parents=True, exist_ok=True)
    exp_dir.mkdir(parents=True, exist_ok=True)

    W = H = args.size
    n_anim = args.frames
    rng = random.Random(20261208)

    # ---- 主样片：独立封面 + N 个动画帧（cvMn 标记封面不计入帧号） ----------
    cover_buf, _, _ = build_cover(W, H, rng)
    cover_frame = {
        "rect": (0, 0, W, H), "rgba": bytes(cover_buf),
        "delay_num": 100, "delay_den": 100, "dispose": 0, "blend": 0,
        "label": "cover",
    }
    anim_frames = [make_anim_frame(k, W, H) for k in range(1, n_anim + 1)]
    headline_frames = [cover_frame] + anim_frames
    marker = {
        "v": 1,
        "kind": "independent_cover",
        "cover_index": 0,
        "cover_excluded_from_numbering": True,
        "animation_count": n_anim,
        "canvas": [W, H],
        "note": "第 0 帧 IDAT 默认图为独立封面，动画帧号 1..N 对应 fcTL 索引 1..N",
    }
    good_path = out_dir / "good_intro.apng"
    write_apng(good_path, W, H, headline_frames, num_plays=0, marker=marker)

    # 流式参考合成：只保留哈希，选中帧落参考 PNG，避免把上百张 16MiB 画布堆在内存
    expected_idx = {0, 1, 2, 5, 24, 30, 48, 60, 90, 119, 120}
    head_hashes = reference_hashes_and_pngs(
        W, H, headline_frames, exp_dir, expected_idx)
    # 独立静态封面就是第 0 帧的参考还原 PNG
    shutil.copyfile(exp_dir / "frame_0000.png", out_dir / "plain_cover.png")

    headline_manifest = {
        "file": good_path.name,
        "canvas": [W, H],
        "pixel_format": "8-bit RGBA non-interlaced",
        "apng_fctl_frames": len(headline_frames),
        "cover": {
            "index": 0, "frame_no": 0, "sha256_raw_rgba": head_hashes[0],
            "rect": [0, 0, W, H],
        },
        "animation_count": n_anim,
        "frames": [],
    }
    for k in range(1, n_anim + 1):
        fr = headline_frames[k]
        x, y, w, h = fr["rect"]
        headline_manifest["frames"].append({
            "frame_no": k,
            "apng_index": k,
            "rect": {"x": x, "y": y, "width": w, "height": h},
            "dispose_op": fr["dispose"],
            "blend_op": fr["blend"],
            "delay_ms": int(round(fr["delay_num"] / fr["delay_den"] * 1000)),
            "sha256_raw_rgba": head_hashes[k],
        })

    # ---- 标准 120 帧 APNG（无封面标记，全部帧进入选帧列表） -----------------
    std_frames = [make_anim_frame(n0 + 1, W, H) for n0 in range(n_anim)]
    std_path = out_dir / "good_standard_120.apng"
    write_apng(std_path, W, H, std_frames, num_plays=0, marker=None)
    std_hashes = reference_hashes_and_pngs(W, H, std_frames, None, set())
    standard_manifest = {
        "file": std_path.name,
        "canvas": [W, H],
        "apng_fctl_frames": len(std_frames),
        "frames": [
            {
                "frame_no": n0 + 1,
                "apng_index": n0,
                "rect": dict(zip(("x", "y", "width", "height"), std_frames[n0]["rect"])),
                "dispose_op": std_frames[n0]["dispose"],
                "blend_op": std_frames[n0]["blend"],
                "sha256_raw_rgba": std_hashes[n0],
            }
            for n0 in range(n_anim)
        ],
    }

    # ---- 坏样片 -------------------------------------------------------------
    bad_files = write_bad_samples(out_dir, good_path)

    manifest = {
        "generator": "scripts/generate_samples.py",
        "generated_with": "python3 stdlib only",
        "canvas": [W, H],
        "frames_per_headline_animation": n_anim,
        "headline": headline_manifest,
        "standard_120": standard_manifest,
        "good_files": {
            good_path.name: good_path.stat().st_size,
            std_path.name: std_path.stat().st_size,
            "plain_cover.png": (out_dir / "plain_cover.png").stat().st_size,
        },
        "bad_files": bad_files,
        "expected_png_dir": "expected/",
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---- 控制台摘要 ----------------------------------------------------------
    print(f"[ok] 输出目录: {out_dir}")
    print(f"[ok] 主样片 {good_path.name}: {good_path.stat().st_size/1024/1024:.2f} MiB "
          f"（封面 1 + 动画 {n_anim} = {len(headline_frames)} 个 fcTL，{W}x{H} RGBA）")
    print(f"[ok] 标准样片 {std_path.name}: {std_path.stat().st_size/1024/1024:.2f} MiB "
          f"（{len(std_frames)} 个 fcTL）")
    print(f"[ok] 静态封面 plain_cover.png: "
          f"{(out_dir/'plain_cover.png').stat().st_size/1024:.1f} KiB")
    print(f"[ok] 参考帧 PNG: {exp_dir}")
    print("[ok] 坏样片:")
    for name, size in bad_files.items():
        print(f"      - {name}: {size}")
    print(f"[ok] 参考清单: {out_dir / 'manifest.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
