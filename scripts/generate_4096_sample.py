#!/usr/bin/env python3
"""生成 4096×4096、三帧、非隔行 8 位 RGBA 的 APNG 验收样片（仅用 Python 标准库）。

为什么需要这个样片
--------------------
1. 复现并钉死“上沿串色”：第一帧首行滤波器显式用 **Up(2)**。按 PNG 规则，
   帧矩形首行的 prior row 是全 0，反滤波后首行必须仍为源色；旧实现会把
   矩形外/上一帧的字节当 prior，首行因此串色。首行与末行特意用不同纯色，
   逐像素核对即可暴露问题。
2. 覆盖 4096² 内存预算：三帧里有两帧整幅 4096²（每帧紧凑 RGBA 64 MiB），
   验收服务在解析/出图期间的峰值 RSS 必须 ≤ 160 MiB。
3. 覆盖处置/混合：第二帧整幅覆盖并标记 **DISPOSE_PREVIOUS**（照常出图，
   且下一帧必须在“还原后的底图”上合成）；第三帧只画一个局部矩形并做
   source-over 半透明合成。

产出（默认写入独立空目录 ``samples_4k/``，与下载文件隔离）
-----------------------------------------------------------
* ``intro_4096_3frame.apng``        三帧好片
* ``intro_4096_3frame.truncated.apng`` 末帧 fdAT 数据块中途截断的坏片
* ``reference_manifest.json``       三帧逐像素参考（整帧 SHA-256 + 特征行/点 RGBA）
* ``reference_frame_*.png``         三帧参考整幅 PNG（filter 0，便于目检/交叉比对）

用法：
    python3 scripts/generate_4096_sample.py --output samples_4k
"""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
import zlib
from pathlib import Path

SIG = b"\x89PNG\r\n\x1a\n"
SIZE = 4096
BPP = 4

# 三帧的“语义颜色”，全部不透明（第三帧矩形另给半透明 alpha）
TOP_COLOR = (200, 32, 40, 255)      # 第一帧首行：红（Up 行，最易串色）
BOTTOM_COLOR = (24, 64, 210, 255)   # 第一帧末行：蓝
MID_COLOR = (28, 176, 92, 255)      # 第一帧中间行：绿，做纵向三段
FRAME2_COLOR = (240, 176, 24, 255)  # 第二帧整幅：琥珀色
FRAME3_RECT = (512, 384, 1280, 960)  # 第三帧局部矩形 (x, y, w, h)
FRAME3_COLOR = (160, 48, 220, 180)  # 第三帧局部：紫色半透明（OVER）


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def chunk(ctype: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + ctype + data
            + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF))


def paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def filter_line(src_row: bytes, prev_row: bytes | None, ftype: int) -> bytes:
    """对一行紧凑 RGBA 做指定 PNG 行滤波；prev_row=None 表示首行（prior 全 0）。"""
    n = len(src_row)
    out = bytearray(n)
    for i in range(n):
        x = src_row[i]
        left = src_row[i - BPP] if i >= BPP else 0
        up = prev_row[i] if prev_row is not None else 0
        up_left = prev_row[i - BPP] if (prev_row is not None and i >= BPP) else 0
        if ftype == 0:
            v = x
        elif ftype == 1:
            v = (x - left) & 0xFF
        elif ftype == 2:
            v = (x - up) & 0xFF
        elif ftype == 3:
            v = (x - ((left + up) >> 1)) & 0xFF
        else:
            v = (x - paeth(left, up, up_left)) & 0xFF
        out[i] = v
    return bytes(out)


def solid_row(color: tuple[int, int, int, int], width: int) -> bytes:
    return bytes(color) * width


# ---------------------------------------------------------------------------
# 三帧矩形：按需生成单行 RGBA 的 provider（避免整幅 64 MiB 实体缓冲）
# ---------------------------------------------------------------------------
def frame1_row(y: int, width: int, height: int) -> bytes:
    third = height // 3
    if y < third:
        color = TOP_COLOR
    elif y < 2 * third:
        color = MID_COLOR
    else:
        color = BOTTOM_COLOR
    return solid_row(color, width)


def frame2_row(y: int, width: int, height: int) -> bytes:
    return solid_row(FRAME2_COLOR, width)


def frame3_row(y: int, width: int, height: int) -> bytes:
    return solid_row(FRAME3_COLOR, width)


def frame_specs(width: int, height: int) -> list[dict]:
    rx, ry, rw, rh = FRAME3_RECT
    return [
        {"rect": (0, 0, width, height), "row_fn": frame1_row,
         "filters": [2] + [0] * (height - 1),          # 首行 Up，其余 None
         "dispose": 0, "blend": 0, "delay": (1, 10)},
        {"rect": (0, 0, width, height), "row_fn": frame2_row,
         "filters": [2, 1] + [3] * (height - 2),        # Up/Sub/Average
         "dispose": 2, "blend": 0, "delay": (1, 10)},   # PREVIOUS
        {"rect": (rx, ry, rw, rh), "row_fn": frame3_row,
         "filters": [2, 4] + [0] * (rh - 2),            # Up/Paeth/None
         "dispose": 0, "blend": 1, "delay": (1, 10)},   # 局部 OVER
    ]


def encode_frame_stream(row_fn, w: int, h: int, filters: list[int]) -> bytes:
    """逐行取像素→滤波→流式压缩，返回 zlib 流（全程只有单行像素在内存）。"""
    comp = zlib.compressobj(6)
    parts: list[bytes] = []
    prev: bytes | None = None
    for y in range(h):
        row = row_fn(y, w, h)
        ftype = filters[y]
        line = bytes([ftype]) + filter_line(row, prev, ftype)
        data = comp.compress(line)
        if data:
            parts.append(data)
        prev = row
    parts.append(comp.flush())
    return b"".join(parts)


# ---------------------------------------------------------------------------
# 独立参考合成器（与服务端实现分开写，直接在画布状态上演算）
# ---------------------------------------------------------------------------
def over_pixel(dst: tuple[int, int, int, int],
               src: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    sr, sg, sb, sa = src
    dr, dg, db, da = dst
    if sa == 255:
        return sr, sg, sb, 255
    if sa == 0:
        return dst
    inv = 255 - sa
    if da == 0:
        return sr, sg, sb, sa
    out_a = sa + (da * inv) // 255
    out_r = (sr * sa + dr * da * inv // 255) // out_a
    out_g = (sg * sa + dg * da * inv // 255) // out_a
    out_b = (sb * sa + db * da * inv // 255) // out_a
    return out_r, out_g, out_b, out_a


def write_png_filter0(path: Path, width: int, height: int,
                      get_row) -> None:
    """流式写 filter-0 PNG；get_row(y) 返回第 y 行紧凑 RGBA，避免整幅滤波缓冲。"""
    comp = zlib.compressobj(6)
    idat = bytearray()
    parts: list[bytes] = []

    def emit_idat():
        if idat:
            parts.append(chunk(b"IDAT", bytes(idat)))
            idat.clear()

    ihdr = chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
    for y in range(height):
        line = b"\x00" + bytes(get_row(y))
        data = comp.compress(line)
        if data:
            idat += data
            if len(idat) >= (1 << 20):
                emit_idat()
    tail = comp.flush()
    if tail:
        idat += tail
    emit_idat()
    with path.open("wb") as fh:
        fh.write(SIG)
        fh.write(ihdr)
        for p in parts:
            fh.write(p)
        fh.write(chunk(b"IEND", b""))


def reference_compose_and_emit(width: int, height: int,
                               out_dir: Path) -> list[dict]:
    """在单张活画布上按 APNG 规则合成三帧，逐帧直接落参考 PNG 并算 SHA-256。

    源帧像素通过 row provider 逐行取用（不实体化整幅源缓冲）；只保留一张
    活画布与 PREVIOUS 所需的一份底图。处置在该帧参考产物写出之后应用。
    """
    specs = frame_specs(width, height)
    canvas = bytearray(width * height * 4)
    results: list[dict] = []

    def paint_spec(spec: dict, blend: int):
        x, y, w, h = spec["rect"]
        row_fn = spec["row_fn"]
        for ry in range(h):
            src_row = row_fn(ry, w, h)
            if blend == 0:  # SOURCE：整行替换
                di = ((y + ry) * width + x) * 4
                canvas[di:di + w * 4] = src_row
            else:           # OVER：逐像素 source-over
                for rx in range(w):
                    si = rx * 4
                    di = ((y + ry) * width + (x + rx)) * 4
                    src = tuple(src_row[si:si + 4])
                    dst = tuple(canvas[di:di + 4])
                    canvas[di:di + 4] = bytes(over_pixel(dst, src))

    def px(x: int, y: int) -> list[int]:
        o = (y * width + x) * 4
        return list(canvas[o:o + 4])

    def emit(index: int, spec: dict) -> dict:
        sha = hashlib.sha256(canvas).hexdigest()
        ref_png = out_dir / f"reference_frame_{index}.png"
        stride = width * 4
        write_png_filter0(ref_png, width, height,
                          lambda yy, s=stride: canvas[yy * s:(yy + 1) * s])
        return {
            "index": index,
            "sha256_raw_rgba": sha,
            "reference_png": ref_png.name,
            "rect": dict(zip(("x", "y", "width", "height"), spec["rect"])),
            "dispose_op": spec["dispose"],
            "blend_op": spec["blend"],
            "sample_pixels": {
                "top_left_0_0": px(0, 0),
                "top_right": px(width - 1, 0),
                "center": px(width // 2, height // 2),
                "bottom_left": px(0, height - 1),
                "bottom_right": px(width - 1, height - 1),
            },
        }

    # 帧 1：整幅 SOURCE，dispose NONE
    paint_spec(specs[0], 0)
    results.append(emit(0, specs[0]))

    # 帧 2：整幅 SOURCE，dispose PREVIOUS —— 照常出图，之后还原帧 1 底图
    saved = bytes(canvas)  # PREVIOUS 底图（帧 1 画面），仅这一份额外整幅
    paint_spec(specs[1], 0)
    results.append(emit(1, specs[1]))
    canvas[:] = saved     # 出图后还原为帧 1 底图，供第三帧在其上合成
    del saved

    # 帧 3：局部 OVER，dispose NONE —— 必须合成在“还原后的帧 1 底图”上
    rx, ry, rw, rh = FRAME3_RECT
    paint_spec(specs[2], 1)
    e2 = emit(2, specs[2])
    e2["frame3_checks"] = {
        "inside_rect_top_left": px(rx, ry),
        "inside_rect_center": px(rx + rw // 2, ry + rh // 2),
        "outside_rect_matches_frame1_top": px(0, 0),
        "outside_rect_matches_frame1_bottom": px(width - 1, height - 1),
    }
    results.append(e2)
    return results


def build_apng(width: int, height: int, out_path: Path):
    """构造三帧 APNG 并**流式写盘**，返回帧元信息（不实体化整帧/整文件）。"""
    frames = frame_specs(width, height)
    with out_path.open("wb") as fh:
        fh.write(SIG)
        fh.write(chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)))
        fh.write(chunk(b"acTL", struct.pack(">II", len(frames), 0)))  # 3 帧，无限播放

        seq = 0
        for i, fr in enumerate(frames):
            x, y, w, h = fr["rect"]
            dn, dd = fr["delay"]
            fh.write(chunk(b"fcTL", struct.pack(
                ">IIIIIHHBB", seq, w, h, x, y, dn, dd, fr["dispose"], fr["blend"])))
            seq += 1
            comp = encode_frame_stream(fr["row_fn"], w, h, fr["filters"])
            if i == 0:
                fh.write(chunk(b"IDAT", comp))
            else:
                fh.write(chunk(b"fdAT", struct.pack(">I", seq) + comp))
                seq += 1
        fh.write(chunk(b"IEND", b""))

    # 返回给调用方的元信息不含像素（row_fn 可重新逐行生成）
    return [{k: v for k, v in fr.items() if k != "row_fn"} for fr in frames]


def truncate_last_fdat_file(good_path: Path, out_path: Path) -> int:
    """读好片定位最后一个 fdAT，在其数据中段截断写出，返回截断后字节数。"""
    data = good_path.read_bytes()
    off = 8
    last_fdat_start = None
    last_fdat_len = None
    while off + 8 <= len(data):
        ln = struct.unpack(">I", data[off:off + 4])[0]
        ctype = data[off + 4:off + 8]
        body_start = off + 8
        if ctype == b"fdAT":
            last_fdat_start = off
            last_fdat_len = ln
        off = body_start + ln + 4
        if ctype == b"IEND":
            break
    if last_fdat_start is None:
        raise RuntimeError("未找到 fdAT，无法构造截断样片")
    # 截到该 fdAT 数据体约 40% 处（保留 4 字节序列号 + 部分压缩数据），
    # 越过序列号、停在数据块 CRC 之前，服务应判定 TRUNCATED 而非 CRC 错。
    cut = last_fdat_start + 8 + 4 + max(16, (last_fdat_len - 4) * 2 // 5)
    out_path.write_bytes(data[:cut])
    return cut


def main() -> int:
    ap = argparse.ArgumentParser(description="生成 4096² 三帧 APNG 验收样片")
    ap.add_argument("--output", default=str(Path(__file__).resolve().parents[1] / "samples_4k"),
                    help="输出目录（默认仓库 samples_4k/，独立空目录）")
    args = ap.parse_args()

    out_dir = Path(args.output)
    # 交付约定：下载/生成数据放进独立新目录，不与脚本混放
    out_dir.mkdir(parents=True, exist_ok=True)

    good_path = out_dir / "intro_4096_3frame.apng"
    build_apng(SIZE, SIZE, good_path)
    good_size = good_path.stat().st_size

    trunc_path = out_dir / "intro_4096_3frame.truncated.apng"
    trunc_size = truncate_last_fdat_file(good_path, trunc_path)

    # 参考合成：逐帧落参考 PNG 并产出 SHA-256/特征点（低峰值内存路径）
    ref_results = reference_compose_and_emit(SIZE, SIZE, out_dir)

    ref_manifest = {
        "generator": "scripts/generate_4096_sample.py",
        "canvas": [SIZE, SIZE],
        "pixel_format": "8-bit RGBA non-interlaced",
        "frame_count": 3,
        "filters": {
            "frame1": "row0=Up(2), others=None(0); top/mid/bottom = red/green/blue",
            "frame2": "row0=Up(2), row1=Sub(1), others=Average(3); full amber",
            "frame3": "row0=Up(2), row1=Paeth(4), others=None(0); local translucent OVER",
        },
        "frame3_rect": dict(zip(("x", "y", "width", "height"), FRAME3_RECT)),
        "frames": ref_results,
    }
    (out_dir / "reference_manifest.json").write_text(
        json.dumps(ref_manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"[ok] 输出目录: {out_dir}")
    print(f"[ok] 好片 {good_path.name}: {good_size/1024/1024:.2f} MiB（3 帧, {SIZE}² RGBA）")
    print(f"[ok] 截断坏片 {trunc_path.name}: {trunc_size/1024/1024:.2f} MiB"
          f"（原 {good_size/1024/1024:.2f} MiB，截在末帧 fdAT 中段）")
    for idx, e in enumerate(ref_manifest["frames"]):
        print(f"[ok] 参考帧 {idx} sha256={e['sha256_raw_rgba'][:16]}… "
              f"0,0={e['sample_pixels']['top_left_0_0']} "
              f"底={e['sample_pixels']['bottom_left']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
