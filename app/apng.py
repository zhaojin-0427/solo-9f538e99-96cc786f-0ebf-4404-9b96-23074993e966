"""APNG 解析、按混合/处置规则还原播放画面、整幅 RGBA PNG 导出。

设计目标
--------
* 只依赖 Python 标准库（struct / zlib / hashlib / json ...），便于控制内存；
* 流式分块读取：CRC 逐块校验，IDAT/fdAT 的 zlib 数据边读边解压，
  不在内存里保存全部帧，也不保留所有还原结果（每帧还原后立即编码成 PNG
  写入任务目录，帧选择时由 Flask 直接发文件）；
* 严格实现 APNG（https://wiki.mozilla.org/APNG_Specification）的
  fcTL 矩形、dispose_op / blend_op 规则；
* 对四类硬性错误（签名错、帧块 CRC 错、帧矩形越界、截断）以及
  不支持的像素格式/结构错误抛出带中文原因的 :class:`APNGError`，
  由上层整片拒收，且不影响后续上传。

支持的输入画像：非隔行（interlace=0）、8 位、color type 6（RGBA）。
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# ---- 错误码（API 与自测按 code 断言） ---------------------------------------
BAD_SIGNATURE = "BAD_SIGNATURE"              # PNG 签名错误
CRC_MISMATCH = "CRC_MISMATCH"               # 块 CRC 校验失败（含帧块）
RECT_OUT_OF_BOUNDS = "RECT_OUT_OF_BOUNDS"    # fcTL 帧矩形超出画布 / 非法
TRUNCATED = "TRUNCATED"                     # 文件或帧数据截断
UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"     # 位深/颜色类型/隔行等不支持
STRUCTURE = "STRUCTURE"                      # 块顺序/数量/序列号等结构问题
DECODE_ERROR = "DECODE_ERROR"                # zlib 解压或 PNG 反滤波失败

DISPOSE_NAMES = {
    0: "NONE（保留画面）",
    1: "BACKGROUND（清空帧矩形）",
    2: "PREVIOUS（还原到本帧之前）",
}
BLEND_NAMES = {
    0: "SOURCE（直接替换）",
    1: "OVER（Alpha 合成）",
}

# 保护内存与磁盘：画布边长上限（本任务样片为 2048，留足余量）
MAX_DIMENSION = 4096
# 单块长度上限的 sanity（PNG 块长度字段 4 字节，实际文件远小于此）
MAX_CHUNK_LENGTH = 512 * 1024 * 1024
THUMB_SIZE = 320


class APNGError(Exception):
    """可向导播展示的拒收原因。"""

    def __init__(self, code: str, message: str, *, chunk: str | None = None,
                 offset: int | None = None, detail: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.chunk = chunk
        self.offset = offset
        self.detail = detail or {}

    def to_dict(self) -> dict:
        d = {"code": self.code, "message": self.message}
        if self.chunk is not None:
            d["chunk"] = self.chunk
        if self.offset is not None:
            d["offset"] = self.offset
        if self.detail:
            d["detail"] = self.detail
        return d


# ---------------------------------------------------------------------------
# PNG 编码（导出整幅 PNG；每行用 filter 0，zlib 流式压缩分块写盘）
# ---------------------------------------------------------------------------

# 单个 IDAT 块承载的压缩字节上限：达到即 flush 成一个 IDAT，
# 使 4096² 出图时进程内也只保留约 1 MiB 的压缩缓冲，而非整幅 ~64 MiB。
IDAT_FLUSH_TARGET = 1 << 20


def png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    """构造一个带 CRC 的 PNG 块。"""
    return (
        struct.pack(">I", len(data))
        + chunk_type
        + data
        + struct.pack(">I", zlib.crc32(chunk_type + data) & 0xFFFFFFFF)
    )


def write_rgba_png(path: Path, width: int, height: int,
                   pixels: bytes | bytearray, compress_level: int = 6) -> int:
    """逐行流式把 RGBA 画布写成 PNG，返回写入的总字节数。

    内存占用与画布边长无关地保持在“单行像素 + 约 1 MiB IDAT 缓冲”量级：
    每行只构造 ``filter(0) + 该行像素``（4096 宽时约 16 KiB）交给
    ``zlib.compressobj``，压缩输出攒到 :data:`IDAT_FLUSH_TARGET` 就落成一个
    IDAT 块；多个 IDAT 块是合法 PNG，解析端按序拼接即可。
    """
    stride = width * 4
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    comp = zlib.compressobj(compress_level)
    idat = bytearray()
    written = 0

    def flush_idat(fh) -> None:
        nonlocal idat, written
        if idat:
            chunk = png_chunk(b"IDAT", bytes(idat))
            fh.write(chunk)
            written += len(chunk)
            idat = bytearray()

    with path.open("wb") as fh:
        sig_ihdr = PNG_SIGNATURE + png_chunk(b"IHDR", ihdr)
        fh.write(sig_ihdr)
        written += len(sig_ihdr)
        for y in range(height):
            line = b"\x00" + bytes(pixels[y * stride:(y + 1) * stride])
            data = comp.compress(line)
            if data:
                idat += data
                if len(idat) >= IDAT_FLUSH_TARGET:
                    flush_idat(fh)
        tail = comp.flush()
        if tail:
            idat += tail
        flush_idat(fh)
        iend = png_chunk(b"IEND", b"")
        fh.write(iend)
        written += len(iend)
    return written


class ScratchTracker:
    """统计任务目录内“额外暂存文件”的瞬时/峰值字节数。

    计入：原始上传文件、manifest 写入用的 ``.tmp`` 等纯临时文件。
    不计入：最终保留的帧 PNG、缩略图与 ``manifest.json``（它们是交付物而非暂存）。
    每次登记/移除都按文件当前大小重算，峰值单调保留。
    """

    def __init__(self, *paths: "str | os.PathLike"):
        self._files: dict[Path, int] = {}
        self.current = 0
        self.peak = 0
        for p in paths:
            self.note(p)

    def note(self, path: "str | os.PathLike") -> None:
        self._files[Path(path)] = 0
        self._recompute()

    def remove(self, path: "str | os.PathLike") -> None:
        self._files.pop(Path(path), None)
        self._recompute()

    def _recompute(self) -> None:
        total = 0
        for p in list(self._files):
            try:
                total += p.stat().st_size
            except OSError:
                self._files.pop(p, None)  # 已不存在（如 os.replace 后的 .tmp）
        self.current = total
        if total > self.peak:
            self.peak = total


def nearest_thumbnail(canvas: bytearray, width: int, height: int,
                      max_side: int = THUMB_SIZE) -> tuple[bytes, int, int]:
    """最近邻缩放到 max_side 以内（样片为正方形，即 max_side×max_side）。"""
    scale = min(max_side / width, max_side / height)
    tw = max(1, int(round(width * scale)))
    th = max(1, int(round(height * scale)))
    src_x = [min(width - 1, (tx * width) // tw) for tx in range(tw)]
    src_y = [min(height - 1, (ty * height) // th) for ty in range(th)]
    thumb = bytearray(tw * th * 4)
    tp = 0
    for sy in src_y:
        row_base = sy * width * 4
        for sx in src_x:
            si = row_base + sx * 4
            thumb[tp:tp + 4] = canvas[si:si + 4]
            tp += 4
    return bytes(thumb), tw, th


# ---------------------------------------------------------------------------
# PNG 反滤波（支持 None/Sub/Up/Average/Paeth，8 位 RGBA，bpp=4）
# ---------------------------------------------------------------------------

def unfilter_row_major(raw: bytearray, width: int, height: int, bpp: int = 4) -> None:
    """就地反滤波。raw 布局为每行 ``1 字节 filter + width*bpp 像素字节``。

    关键规则（PNG 规范）：每个帧矩形都是**独立的 PNG 图像**，其首行的
    “上一行（prior row）”必须按全 0 处理。因此 ``r == 0`` 时绝不访问
    ``raw`` 中任何前置字节——那可能是本矩形之外的残留或上一帧的像素
    （上沿串色 bug 的根因）。Sub 只用本行左侧字节，天然安全；
    Up/Average/Paeth 在首行把 up / up-left 一律当 0。
    """
    stride = width * bpp + 1
    row_len = width * bpp
    for r in range(height):
        row_off = r * stride
        filter_type = raw[row_off]
        data_off = row_off + 1
        first_row = r == 0

        if filter_type == 0:  # None
            continue

        if filter_type == 1:  # Sub: Reconstructed(x) = Filt(x) + Reconstructed(x-bpp)
            for i in range(row_len):
                v = raw[data_off + i]
                if i >= bpp:
                    v = (v + raw[data_off + i - bpp]) & 0xFF
                raw[data_off + i] = v
            continue

        if first_row:
            # 首行不存在 prior row：up / up-left 全为 0，只可能用到左邻。
            if filter_type == 2:  # Up: Reconstructed(x) = Filt(x) + 0
                continue  # 滤波字节本身即重建值，无需改写
            if filter_type == 3:  # Average: ((left + 0) >> 1)
                for i in range(row_len):
                    cur = raw[data_off + i]
                    left = raw[data_off + i - bpp] if i >= bpp else 0
                    raw[data_off + i] = (cur + (left >> 1)) & 0xFF
                continue
            if filter_type == 4:  # Paeth: up=up_left=0 → 预测值恒为 left
                for i in range(row_len):
                    cur = raw[data_off + i]
                    left = raw[data_off + i - bpp] if i >= bpp else 0
                    raw[data_off + i] = (cur + left) & 0xFF
                continue
            raise APNGError(
                DECODE_ERROR,
                f"PNG 行滤波器类型非法：第 1 行使用了 filter={filter_type}（只支持 0–4），"
                "帧数据可能已损坏。",
            )

        # 非首行：prior row 即本矩形内上一行（r-1），不会跨帧/跨矩形。
        prev_data = (r - 1) * stride + 1
        if filter_type == 2:  # Up
            for i in range(row_len):
                raw[data_off + i] = (raw[data_off + i] + raw[prev_data + i]) & 0xFF
            continue

        if filter_type == 3:  # Average
            for i in range(row_len):
                left = raw[data_off + i - bpp] if i >= bpp else 0
                up = raw[prev_data + i]
                raw[data_off + i] = (raw[data_off + i] + ((left + up) >> 1)) & 0xFF
            continue

        if filter_type == 4:  # Paeth
            for i in range(row_len):
                cur = raw[data_off + i]
                left = raw[data_off + i - bpp] if i >= bpp else 0
                up = raw[prev_data + i]
                up_left = raw[prev_data + i - bpp] if i >= bpp else 0
                p = left + up - up_left
                pa = abs(p - left)
                pb = abs(p - up)
                pc = abs(p - up_left)
                if pa <= pb and pa <= pc:
                    predictor = left
                elif pb <= pc:
                    predictor = up
                else:
                    predictor = up_left
                raw[data_off + i] = (cur + predictor) & 0xFF
            continue

        raise APNGError(
            DECODE_ERROR,
            f"PNG 行滤波器类型非法：第 {r + 1} 行使用了 filter={filter_type}（只支持 0–4），"
            "帧数据可能已损坏。",
        )


def unfilter_row_typed(filt_row: bytearray, filter_type: int,
                       prev_row: bytearray | None, bpp: int = 4) -> bytearray:
    """按 ``filter_type`` 反滤波单行；首行（prev_row=None）的 up/up-left 取 0。"""
    n = len(filt_row)
    first = prev_row is None

    if filter_type == 0:  # None
        return filt_row
    if filter_type == 1:  # Sub
        for i in range(n):
            if i >= bpp:
                filt_row[i] = (filt_row[i] + filt_row[i - bpp]) & 0xFF
        return filt_row
    if first:
        if filter_type == 2:  # Up：首行 +0
            return filt_row
        if filter_type == 3:  # Average：up=0
            for i in range(n):
                left = filt_row[i - bpp] if i >= bpp else 0
                filt_row[i] = (filt_row[i] + (left >> 1)) & 0xFF
            return filt_row
        if filter_type == 4:  # Paeth：up=up_left=0 → 预测恒为 left
            for i in range(n):
                left = filt_row[i - bpp] if i >= bpp else 0
                filt_row[i] = (filt_row[i] + left) & 0xFF
            return filt_row
        raise APNGError(
            DECODE_ERROR,
            f"PNG 行滤波器类型非法：首行 filter={filter_type}（只支持 0–4），帧数据可能已损坏。",
        )

    # 非首行：prior 即本矩形内上一重建行
    if filter_type == 2:  # Up
        for i in range(n):
            filt_row[i] = (filt_row[i] + prev_row[i]) & 0xFF
        return filt_row
    if filter_type == 3:  # Average
        for i in range(n):
            left = filt_row[i - bpp] if i >= bpp else 0
            filt_row[i] = (filt_row[i] + ((left + prev_row[i]) >> 1)) & 0xFF
        return filt_row
    if filter_type == 4:  # Paeth
        for i in range(n):
            cur = filt_row[i]
            left = filt_row[i - bpp] if i >= bpp else 0
            up = prev_row[i]
            up_left = prev_row[i - bpp] if i >= bpp else 0
            p = left + up - up_left
            pa, pb, pc = abs(p - left), abs(p - up), abs(p - up_left)
            if pa <= pb and pa <= pc:
                pred = left
            elif pb <= pc:
                pred = up
            else:
                pred = up_left
            filt_row[i] = (cur + pred) & 0xFF
        return filt_row
    raise APNGError(
        DECODE_ERROR,
        f"PNG 行滤波器类型非法：filter={filter_type}（只支持 0–4），帧数据可能已损坏。",
    )


# ---------------------------------------------------------------------------
# 画布合成（APNG blend / dispose 规则）
# ---------------------------------------------------------------------------

def spill_region_to_file(canvas: bytearray, canvas_w: int, x: int, y: int,
                         w: int, h: int, path: Path) -> int:
    """DISPOSE_PREVIOUS 底图按行落盘（不占大块内存），返回写入字节数。"""
    src_stride = canvas_w * 4
    total = 0
    with path.open("wb") as fh:
        for ry in range(h):
            s = (y + ry) * src_stride + x * 4
            total += fh.write(canvas[s:s + w * 4])
    return total


def restore_region_from_file(canvas: bytearray, canvas_w: int, x: int, y: int,
                             w: int, h: int, path: Path) -> None:
    """按行从底图暂存文件还原矩形；读完即删，内存只保留单行。"""
    src_stride = canvas_w * 4
    row_bytes = w * 4
    with path.open("rb") as fh:
        for ry in range(h):
            d = (y + ry) * src_stride + x * 4
            chunk = fh.read(row_bytes)
            if len(chunk) != row_bytes:
                raise APNGError(
                    DECODE_ERROR,
                    "DISPOSE_PREVIOUS 底图暂存文件读取不完整，无法还原矩形。",
                )
            canvas[d:d + row_bytes] = chunk
    path.unlink(missing_ok=True)


def clear_region(canvas: bytearray, canvas_w: int, x: int, y: int,
                 w: int, h: int) -> None:
    """DISPOSE_OP_BACKGROUND：把帧矩形清为透明黑（无 bKGD 时的 APNG 约定）。"""
    src_stride = canvas_w * 4
    row = b"\x00" * (w * 4)
    for ry in range(h):
        s = (y + ry) * src_stride + x * 4
        canvas[s:s + w * 4] = row


def composite_source_row(canvas: bytearray, canvas_w: int, row: bytearray,
                         w: int, x: int, canvas_y: int) -> None:
    """BLEND_OP_SOURCE 的单行版本：用一重建行替换画布第 canvas_y 行的矩形段。"""
    dst = canvas_y * canvas_w * 4 + x * 4
    canvas[dst:dst + w * 4] = row


def composite_over_row(canvas: bytearray, canvas_w: int, row: bytearray,
                       w: int, x: int, canvas_y: int) -> None:
    """BLEND_OP_OVER 的单行版本：把一重建行 source-over 到画布对应行段。"""
    base = canvas_y * canvas_w * 4 + x * 4
    for rx in range(w):
        si = rx * 4
        sr, sg, sb, sa = row[si], row[si + 1], row[si + 2], row[si + 3]
        if sa == 0:
            continue
        di = base + si
        if sa == 255:
            canvas[di:di + 4] = row[si:si + 4]
            continue
        da = canvas[di + 3]
        if da == 0:
            canvas[di], canvas[di + 1], canvas[di + 2], canvas[di + 3] = sr, sg, sb, sa
            continue
        inv_sa = 255 - sa
        if da == 255:
            canvas[di] = (sr * sa + canvas[di] * inv_sa) // 255
            canvas[di + 1] = (sg * sa + canvas[di + 1] * inv_sa) // 255
            canvas[di + 2] = (sb * sa + canvas[di + 2] * inv_sa) // 255
            canvas[di + 3] = 255
            continue
        out_a = sa + (da * inv_sa) // 255
        if out_a == 0:
            canvas[di:di + 4] = b"\x00\x00\x00\x00"
            continue
        canvas[di] = (sr * sa + canvas[di] * da * inv_sa // 255) // out_a
        canvas[di + 1] = (sg * sa + canvas[di + 1] * da * inv_sa // 255) // out_a
        canvas[di + 2] = (sb * sa + canvas[di + 2] * da * inv_sa // 255) // out_a
        canvas[di + 3] = out_a


# ---------------------------------------------------------------------------
# 解析状态
# ---------------------------------------------------------------------------

@dataclass
class FrameState:
    index: int
    seq: int
    width: int
    height: int
    x: int
    y: int
    delay_num: int
    delay_den: int
    dispose_op: int
    blend_op: int
    decompressor: zlib.Decompress = field(default_factory=lambda: zlib.decompressobj())
    # 流式路径：
    #   in_compressed —— 已收到但还没喂给 zlib 的压缩字节（fdAT 跨块累积）
    #   pending       —— 已解压但尚未凑成一整行的字节（恒 < 一行）
    # 整帧像素从不在内存驻留：解压用 max_length=row_stride 限到“每次至多一行”。
    in_compressed: bytearray = field(default_factory=bytearray)
    pending: bytearray = field(default_factory=bytearray)
    row_stride: int = 0              # 每行字节数（含行首 filter 字节）
    rows_seen: int = 0
    prev_recon: bytearray | None = None  # 上一重建行（首行为 None）
    saved_path: Path | None = None       # DISPOSE_PREVIOUS 底图落盘路径（避免整幅驻留内存）
    data_chunks: int = 0
    decompressed_total: int = 0     # 已解压字节总数，用于截断/超长校验

    def __post_init__(self) -> None:
        self.row_stride = self.width * 4 + 1

    @property
    def expected_raw_len(self) -> int:
        return self.height * (self.width * 4 + 1)

    @property
    def delay_ms(self) -> int:
        den = self.delay_den or 100  # APNG 约定 den=0 按 100 处理
        return int(round(self.delay_num / den * 1000))


def _read_exact(f, n: int, what: str, chunk_no: int | None = None) -> bytes:
    data = f.read(n)
    if len(data) != n:
        where = f"（第 {chunk_no} 块）" if chunk_no is not None else ""
        raise APNGError(
            TRUNCATED,
            f"文件截断{where}：读取{what}时需要 {n} 字节，实际只读到 {len(data)} 字节；"
            "上传文件不完整或被截断，整片 APNG 拒收。",
        )
    return data


def _verify_crc(ctype: bytes, crc_value: int, stored: int,
                chunk_no: int, offset: int) -> None:
    if crc_value != stored:
        raise APNGError(
            CRC_MISMATCH,
            f"第 {chunk_no} 个 PNG 块（类型 {ctype.decode('latin1', 'replace')}，"
            f"起始偏移 {offset}）的 CRC 校验失败：块内记录 CRC=0x{stored:08X}，"
            f"按实际数据计算 CRC=0x{crc_value:08X}。帧控制/帧数据已损坏或被篡改，"
            "为保证还原画面正确，整片 APNG 拒收；请重新上传或重新生成样片。",
            chunk=ctype.decode("latin1", "replace"), offset=offset,
            detail={"expected_crc": f"0x{crc_value:08X}",
                    "stored_crc": f"0x{stored:08X}", "chunk_no": chunk_no},
        )


def _drain_chunk(f, length: int, ctype: bytes, chunk_no: int, offset: int,
                 sink: Callable[[bytes], None] | None = None) -> None:
    """读完 length 字节块数据（可选流式 sink）并校验 CRC。"""
    if length > MAX_CHUNK_LENGTH:
        raise APNGError(
            STRUCTURE,
            f"第 {chunk_no} 块（{ctype.decode('latin1', 'replace')}）声明长度 "
            f"{length} 超过上限 {MAX_CHUNK_LENGTH}，文件结构异常，整片拒收。",
            chunk=ctype.decode("latin1", "replace"), offset=offset,
        )
    crc = zlib.crc32(ctype) & 0xFFFFFFFF
    remaining = length
    while remaining > 0:
        block = f.read(min(remaining, 1 << 20))
        if not block:
            raise APNGError(
                TRUNCATED,
                f"第 {chunk_no} 块（{ctype.decode('latin1', 'replace')}，偏移 {offset}）"
                f"的数据被截断：还缺 {remaining} 字节文件就结束了，整片 APNG 拒收。",
                chunk=ctype.decode("latin1", "replace"), offset=offset,
            )
        crc = zlib.crc32(block, crc) & 0xFFFFFFFF
        if sink is not None:
            sink(block)
        remaining -= len(block)
    crc_bytes = _read_exact(f, 4, "块 CRC", chunk_no)
    stored_crc = struct.unpack(">I", crc_bytes)[0]
    _verify_crc(ctype, crc, stored_crc, chunk_no, offset)


def _read_small_chunk(f, length: int, ctype: bytes, chunk_no: int, offset: int) -> bytes:
    data = _read_exact(f, length, f"{ctype.decode('latin1', 'replace')} 块数据", chunk_no)
    crc_bytes = _read_exact(f, 4, "块 CRC", chunk_no)
    stored_crc = struct.unpack(">I", crc_bytes)[0]
    calc_crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
    _verify_crc(ctype, calc_crc, stored_crc, chunk_no, offset)
    return data


# 私有 ancillary 标记块：cvMn = cover manifest（本项目样片用来声明
# “独立封面不计入动画帧号”的编号约定；标准 APNG 解析器会忽略未知块）。
COVER_MARKER_TYPE = b"cvMn"


def process_apng(src_path: str | os.PathLike, job_dir: str | os.PathLike,
                 *, original_filename: str = "upload.apng",
                 thumb_size: int = THUMB_SIZE,
                 progress: Callable[[str, int, int], None] | None = None) -> dict:
    """解析并还原 ``src_path``，把每帧整幅 PNG/缩略图写入 ``job_dir``。

    成功返回 manifest dict（同时写入 ``job_dir/manifest.json``）。
    任何不可恢复问题抛出 :class:`APNGError`。
    """
    src_path = Path(src_path)
    job_dir = Path(job_dir)
    frames_dir = job_dir / "frames"
    thumbs_dir = job_dir / "thumbs"
    scratch_dir = job_dir / "scratch"
    frames_dir.mkdir(parents=True, exist_ok=True)
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    scratch_dir.mkdir(parents=True, exist_ok=True)

    source_size = src_path.stat().st_size
    started_at = time.monotonic()
    # 额外暂存峰值：原始上传 + DISPOSE_PREVIOUS 底图落盘 + manifest 的 .tmp；
    # 帧 PNG/缩略图/manifest.json 是交付物，不计入（见 ScratchTracker）。
    scratch = ScratchTracker(src_path)
    frame_timings: list[float] = []
    scratch_paths: list[Path] = []  # 已登记的底图暂存文件，收尾统一清理

    # ---- 签名 ----------------------------------------------------------------
    with src_path.open("rb") as f:
        sig = f.read(8)
        if sig != PNG_SIGNATURE:
            shown = sig.hex(" ") if sig else "(空文件)"
            raise APNGError(
                BAD_SIGNATURE,
                f"PNG/APNG 签名错误：文件头 8 字节应为 "
                f"89 50 4E 47 0D 0A 1A 0A（即 ‰PNG\\r\\n\\x1a\\n），"
                f"实际读到 {shown}。该文件不是合法 PNG/APNG，整片拒收；"
                "请确认上传的是未被改后缀/未损坏的 APNG 片头。",
                offset=0, detail={"actual_signature_hex": sig.hex()},
            )

        chunk_no = 0
        ihdr: tuple[int, int, int, int, int, int, int] | None = None
        ac_num_frames: int | None = None
        ac_num_plays = 0
        cover_marker: dict | None = None
        saw_acTL = False
        saw_iend = False
        last_seq: int | None = None
        cur: FrameState | None = None
        entries: list[dict] = []
        canvas: bytearray | None = None
        canvas_w = canvas_h = 0

        def check_seq(seq: int, where: str, chunk_no_at: int) -> None:
            nonlocal last_seq
            if last_seq is not None and seq <= last_seq:
                raise APNGError(
                    STRUCTURE,
                    f"APNG 序列号乱序：{where} 的 sequence_number={seq} 没有严格递增"
                    f"（上一个为 {last_seq}，第 {chunk_no_at} 块）；"
                    "块顺序不符合 APNG 规范，整片拒收。",
                )
            last_seq = seq

        def feed_frame(block: bytes) -> None:
            """喂入一帧的压缩字节：限流解压 → 凑行 → 逐行反滤波/合成（流式）。

            任意时刻只保留单行像素与不足一行的残字节，整帧 raw 从不在内存驻留：
            ``decompress(..., max_length=row_stride)`` 让每次解压至多产出一行，
            未喂完的压缩字节留在 ``in_compressed``（由 zlib ``unconsumed_tail``
            回传），下一个数据块或收尾时继续。
            """
            assert cur is not None
            cur.data_chunks += 1
            cur.in_compressed.extend(block)
            _drain_decompressor(cur)

        def _drain_decompressor(state: FrameState) -> None:
            """把 in_compressed 尽量喂给 zlib（每次最多解压一行），边解压边合成。"""
            dec = state.decompressor
            stride = state.row_stride
            while state.in_compressed:
                try:
                    out = dec.decompress(bytes(state.in_compressed), stride)
                except zlib.error as exc:
                    raise APNGError(
                        DECODE_ERROR,
                        f"帧（第 {state.index + 1} 帧，矩形 {state.width}×{state.height}）"
                        f"的 zlib 帧数据解压失败：{exc}。帧数据损坏或被截断，整片拒收。",
                    ) from exc
                # 未被消费的压缩字节回灌，等待下次继续
                tail = dec.unconsumed_tail
                if tail:
                    del state.in_compressed[:len(state.in_compressed) - len(tail)]
                else:
                    state.in_compressed.clear()
                if out:
                    state.decompressed_total += len(out)
                    if state.decompressed_total > state.expected_raw_len:
                        raise APNGError(
                            DECODE_ERROR,
                            f"第 {state.index + 1} 帧解压出 {state.decompressed_total} 字节，"
                            f"超过其帧矩形应有的 {state.expected_raw_len} 字节"
                            f"（{state.height}×({state.width}×4+1)）；帧数据与 fcTL 矩形不符，"
                            "可能矩形声明错误或数据损坏，整片拒收。",
                        )
                    state.pending.extend(out)
                    _pump_rows(state)
                else:
                    break  # 现有输入暂时产不出更多输出，等后续数据块

        def _pump_rows(state: FrameState) -> None:
            """把 pending 中所有完整行取出，逐行反滤波并合成到画布。"""
            assert canvas is not None
            stride = state.row_stride
            while len(state.pending) >= stride:
                if state.rows_seen >= state.height:
                    raise APNGError(
                        DECODE_ERROR,
                        f"第 {state.index + 1} 帧的行数超过 fcTL 声明高度 {state.height}，"
                        "帧数据与矩形不符，整片拒收。",
                    )
                line = bytes(state.pending[:stride])
                del state.pending[:stride]
                filter_type = line[0]
                recon = bytearray(line[1:])  # 当前行滤波字节（width*4，无 filter 字节）
                # 首行 prev_recon=None：unfilter 内部按 prior 全 0 处理，不读矩形外字节
                unfilter_row_typed(recon, filter_type, state.prev_recon, bpp=4)
                canvas_y = state.y + state.rows_seen
                if state.blend_op == 0:
                    composite_source_row(canvas, canvas_w, recon,
                                         state.width, state.x, canvas_y)
                else:
                    composite_over_row(canvas, canvas_w, recon,
                                       state.width, state.x, canvas_y)
                state.prev_recon = recon
                state.rows_seen += 1

        def finalize_frame(state: FrameState) -> dict:
            """完成一帧：解压收尾 → 抽干剩余行 → 校验行数 → 导出 PNG → 应用处置。"""
            # 先把剩余压缩输入按“每次一行”抽干，再取 zlib 收尾字节
            try:
                _drain_decompressor(state)
                tail = state.decompressor.flush()
            except zlib.error as exc:
                raise APNGError(
                    TRUNCATED,
                    f"第 {state.index + 1} 帧的 zlib 流结束时校验失败：{exc}；"
                    "通常意味着帧数据被截断或 CRC 之外的内容损坏，整片拒收。",
                ) from exc
            if tail:
                state.decompressed_total += len(tail)
                if state.decompressed_total > state.expected_raw_len:
                    raise APNGError(
                        DECODE_ERROR,
                        f"第 {state.index + 1} 帧解压字节数 {state.decompressed_total} "
                        f"超过应有 {state.expected_raw_len}，帧数据与矩形不符，整片拒收。",
                    )
                state.pending.extend(tail)
                _pump_rows(state)
            if state.in_compressed:
                raise APNGError(
                    DECODE_ERROR,
                    f"第 {state.index + 1} 帧 zlib 流结束后仍有 {len(state.in_compressed)} "
                    "字节压缩数据未被消费，帧数据与 fcTL 矩形不符，整片拒收。",
                )

            expected = state.expected_raw_len
            if state.decompressed_total != expected or state.pending:
                raise APNGError(
                    TRUNCATED,
                    f"第 {state.index + 1} 帧像素数据长度不符：反压缩后为 "
                    f"{state.decompressed_total} 字节（残留 {len(state.pending)} 字节），"
                    f"按 fcTL 矩形 {state.width}×{state.height}、8 位 RGBA 加每行 1 字节"
                    f"滤波标记应为 {expected} 字节；文件在帧数据中途截断或帧块缺失，整片拒收。",
                    detail={"actual": state.decompressed_total, "expected": expected},
                )
            if state.rows_seen != state.height:
                raise APNGError(
                    TRUNCATED,
                    f"第 {state.index + 1} 帧只还原出 {state.rows_seen} 行，"
                    f"fcTL 声明高度为 {state.height} 行；帧数据被截断，整片拒收。",
                    detail={"rows": state.rows_seen, "expected_rows": state.height},
                )

            assert canvas is not None
            # 逐行反滤波/合成已在 feed/_pump_rows 中完成；
            # DISPOSE_PREVIOUS 的底图已在该帧 fcTL 到达时（渲染前）落盘暂存。

            raw_sha = hashlib.sha256(canvas).hexdigest()
            frame_name = f"frame_{state.index:04d}.png"
            thumb_name = f"thumb_{state.index:04d}.png"
            frame_path = frames_dir / frame_name
            thumb_path = thumbs_dir / thumb_name
            # 出图耗时：整幅还原帧 PNG + 缩略图 PNG 的流式编码/写盘时间
            out_t0 = time.monotonic()
            png_bytes = write_rgba_png(frame_path, canvas_w, canvas_h, canvas,
                                       compress_level=6)
            thumb_rgba, tw, th = nearest_thumbnail(canvas, canvas_w, canvas_h, thumb_size)
            thumb_bytes = write_rgba_png(thumb_path, tw, th, thumb_rgba,
                                         compress_level=6)
            output_ms = round((time.monotonic() - out_t0) * 1000.0, 3)
            frame_timings.append(output_ms)

            entry = {
                "index": state.index,
                "sequence": state.seq,
                "rect": {
                    "x": state.x, "y": state.y,
                    "width": state.width, "height": state.height,
                },
                "canvas": {"width": canvas_w, "height": canvas_h},
                "delay_num": state.delay_num,
                "delay_den": state.delay_den,
                "delay_ms": state.delay_ms,
                "dispose_op": state.dispose_op,
                "dispose": DISPOSE_NAMES[state.dispose_op],
                "blend_op": state.blend_op,
                "blend": BLEND_NAMES[state.blend_op],
                "png": f"frames/{frame_name}",
                "thumb": f"thumbs/{thumb_name}",
                "png_bytes": png_bytes,
                "thumb_width": tw,
                "thumb_height": th,
                "thumb_bytes": thumb_bytes,
                "raw_sha256": raw_sha,
                "output_ms": output_ms,
            }

            # 渲染并导出的是“本帧显示画面”；随后按本帧 dispose_op 处置画布，
            # 供下一帧合成使用。
            if state.dispose_op == 1:
                clear_region(canvas, canvas_w, state.x, state.y,
                             state.width, state.height)
            elif state.dispose_op == 2 and state.saved_path is not None:
                # 从底图暂存按行还原（内存只过单行），读完即删并移出暂存统计
                restore_region_from_file(
                    canvas, canvas_w, state.x, state.y,
                    state.width, state.height, state.saved_path,
                )
                scratch.remove(state.saved_path)
                state.saved_path = None
            return entry

        # ---- 块循环 ----------------------------------------------------------
        while True:
            chunk_offset = f.tell()
            header = f.read(8)
            if len(header) == 0:
                break  # 正常应先遇到 IEND；若没有 IEND，后面统一报截断
            if len(header) < 8:
                raise APNGError(
                    TRUNCATED,
                    f"文件截断：读取第 {chunk_no + 1} 个块的长度/类型头时只读到 "
                    f"{len(header)} 字节（块头应为 8 字节），整片拒收。",
                    offset=chunk_offset,
                )
            length = struct.unpack(">I", header[:4])[0]
            ctype = header[4:8]
            chunk_no += 1
            type_name = ctype.decode("latin1", "replace")

            if length > MAX_CHUNK_LENGTH:
                raise APNGError(
                    STRUCTURE,
                    f"第 {chunk_no} 块（{type_name}）声明长度 {length} 超过上限，"
                    "文件结构异常，整片拒收。", chunk=type_name, offset=chunk_offset,
                )

            if ctype == b"IHDR":
                if chunk_no != 1:
                    raise APNGError(
                        STRUCTURE,
                        "IHDR 必须是 PNG 签名后的第一个块，实际它出现在第 "
                        f"{chunk_no} 块，结构非法，整片拒收。",
                        chunk="IHDR", offset=chunk_offset,
                    )
                data = _read_small_chunk(f, length, ctype, chunk_no, chunk_offset)
                if len(data) != 13:
                    raise APNGError(
                        STRUCTURE,
                        f"IHDR 数据长度应为 13 字节，实际 {len(data)} 字节，整片拒收。",
                        chunk="IHDR", offset=chunk_offset,
                    )
                width, height, bit_depth, color_type, compression, filter_method, interlace = \
                    struct.unpack(">IIBBBBB", data)
                ihdr = (width, height, bit_depth, color_type, compression,
                        filter_method, interlace)

                if width <= 0 or height <= 0:
                    raise APNGError(
                        STRUCTURE,
                        f"IHDR 画布尺寸非法：{width}×{height}，宽高必须为正整数。",
                        chunk="IHDR", offset=chunk_offset,
                    )
                if width > MAX_DIMENSION or height > MAX_DIMENSION:
                    raise APNGError(
                        UNSUPPORTED_FORMAT,
                        f"画布 {width}×{height} 超过本服务支持的最大边长 "
                        f"{MAX_DIMENSION}；为控制内存请使用 ≤{MAX_DIMENSION} 的样片。",
                        chunk="IHDR", offset=chunk_offset,
                    )
                if compression != 0 or filter_method != 0:
                    raise APNGError(
                        UNSUPPORTED_FORMAT,
                        f"IHDR 压缩方法={compression}、滤波方法={filter_method} 不受支持"
                        "（PNG 仅定义 compression=0/filter=0），整片拒收。",
                        chunk="IHDR", offset=chunk_offset,
                    )
                if interlace != 0:
                    raise APNGError(
                        UNSUPPORTED_FORMAT,
                        f"该 PNG/APNG 是隔行（Adam7 interlace={interlace}）图像；"
                        "本选帧服务仅支持非隔行（interlace=0）8 位 RGBA，"
                        "请用非隔行方式重新导出后再上传，整片拒收。",
                        chunk="IHDR", offset=chunk_offset,
                        detail={"interlace": interlace},
                    )
                if bit_depth != 8 or color_type != 6:
                    raise APNGError(
                        UNSUPPORTED_FORMAT,
                        "本服务仅支持非隔行 8 位 RGBA（bit_depth=8、color_type=6）；"
                        f"当前文件为 bit_depth={bit_depth}、color_type={color_type}"
                        "（2=RGB, 3=索引色, 4=灰度+Alpha, 0=灰度）。"
                        "请转换为 8 位 RGBA 后重新上传，整片拒收。",
                        chunk="IHDR", offset=chunk_offset,
                        detail={"bit_depth": bit_depth, "color_type": color_type},
                    )

                canvas_w, canvas_h = width, height
                canvas = bytearray(width * height * 4)
                continue

            if ihdr is None:
                raise APNGError(
                    STRUCTURE,
                    "IHDR 缺失或未先出现，无法确定画布格式，整片拒收。",
                    chunk=type_name, offset=chunk_offset,
                )

            if ctype == b"acTL":
                data = _read_small_chunk(f, length, ctype, chunk_no, chunk_offset)
                if len(data) != 8:
                    raise APNGError(
                        STRUCTURE,
                        f"acTL 数据长度应为 8 字节，实际 {len(data)}，整片拒收。",
                        chunk="acTL", offset=chunk_offset,
                    )
                ac_num_frames, ac_num_plays = struct.unpack(">II", data)
                saw_acTL = True
                if ac_num_frames < 1:
                    raise APNGError(
                        STRUCTURE,
                        "acTL 的 num_frames 必须 ≥ 1（动画至少有一帧），整片拒收。",
                        chunk="acTL", offset=chunk_offset,
                    )
                continue

            if ctype == COVER_MARKER_TYPE:
                data = _read_small_chunk(f, length, ctype, chunk_no, chunk_offset)
                try:
                    cover_marker = json.loads(data.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise APNGError(
                        STRUCTURE,
                        f"封面标记块 {COVER_MARKER_TYPE.decode()} 不是合法 JSON：{exc}。",
                        chunk=COVER_MARKER_TYPE.decode(), offset=chunk_offset,
                    ) from exc
                continue

            if ctype == b"fcTL":
                # 上一帧的数据块已结束（遇到下一个 fcTL），先还原并落盘上一帧
                if cur is not None:
                    entries.append(finalize_frame(cur))
                    cur = None
                if length != 26:
                    # CRC 仍需校验，避免把损坏误报成结构问题
                    _read_small_chunk(f, length, ctype, chunk_no, chunk_offset)
                    raise APNGError(
                        STRUCTURE,
                        f"fcTL 帧控制块长度应为 26 字节，实际 {length} 字节，整片拒收。",
                        chunk="fcTL", offset=chunk_offset,
                    )
                data = _read_small_chunk(f, length, ctype, chunk_no, chunk_offset)
                (seq, fw, fh, fx, fy, dn, dd, dispose_op, blend_op) = \
                    struct.unpack(">IIIIIHHBB", data)

                check_seq(seq, "fcTL 帧控制块", chunk_no)

                if dispose_op not in (0, 1, 2):
                    raise APNGError(
                        STRUCTURE,
                        f"fcTL（第 {len(entries) + 1} 帧）dispose_op={dispose_op} 非法"
                        "（只允许 0=NONE/1=BACKGROUND/2=PREVIOUS），整片拒收。",
                        chunk="fcTL", offset=chunk_offset,
                    )
                if blend_op not in (0, 1):
                    raise APNGError(
                        STRUCTURE,
                        f"fcTL（第 {len(entries) + 1} 帧）blend_op={blend_op} 非法"
                        "（只允许 0=SOURCE/1=OVER），整片拒收。",
                        chunk="fcTL", offset=chunk_offset,
                    )
                if fw == 0 or fh == 0:
                    raise APNGError(
                        RECT_OUT_OF_BOUNDS,
                        f"第 {len(entries) + 1} 个帧矩形宽/高为 0"
                        f"（width={fw}, height={fh}）；帧矩形必须为正，整片拒收。",
                        chunk="fcTL", offset=chunk_offset,
                        detail={"rect": {"x": fx, "y": fy, "width": fw, "height": fh}},
                    )
                if fx > canvas_w or fy > canvas_h or fx + fw > canvas_w or fy + fh > canvas_h:
                    raise APNGError(
                        RECT_OUT_OF_BOUNDS,
                        f"第 {len(entries) + 1} 帧的帧矩形越界：矩形 "
                        f"x={fx}, y={fy}, width={fw}, height={fh}"
                        f"（右边界 {fx + fw}、下边界 {fy + fh}），"
                        f"而画布只有 {canvas_w}×{canvas_h}"
                        f"（右/下极限 {canvas_w}/{canvas_h}）。"
                        "fcTL 声明的局部帧超出了 IHDR 画布，无法还原，整片拒收。",
                        chunk="fcTL", offset=chunk_offset,
                        detail={
                            "rect": {"x": fx, "y": fy, "width": fw, "height": fh,
                                     "right": fx + fw, "bottom": fy + fh},
                            "canvas": {"width": canvas_w, "height": canvas_h},
                        },
                    )

                cur = FrameState(
                    index=len(entries), seq=seq, width=fw, height=fh,
                    x=fx, y=fy, delay_num=dn, delay_den=dd,
                    dispose_op=dispose_op, blend_op=blend_op,
                )
                # DISPOSE_PREVIOUS：在本帧任何像素到达之前，先把矩形当前底图
                # 按行落盘暂存（不占大块内存），出图后再按行还原。
                if dispose_op == 2:
                    spill = scratch_dir / f"prev_{cur.index:04d}.bin"
                    spill_region_to_file(canvas, canvas_w, fx, fy, fw, fh, spill)
                    cur.saved_path = spill
                    scratch.note(spill)
                    scratch_paths.append(spill)
                if progress:
                    progress("decode", len(entries) + 1, ac_num_frames or 0)
                continue

            if ctype == b"IDAT":
                if saw_acTL and ac_num_frames is not None and ac_num_frames == 0:
                    pass  # 已在 acTL 处拒绝
                if cur is None:
                    if not saw_acTL:
                        # 普通静态 PNG（没有 acTL/fcTL）：IDAT 就是整幅画布
                        cur = FrameState(
                            index=0, seq=-1, width=canvas_w, height=canvas_h,
                            x=0, y=0, delay_num=0, delay_den=100,
                            dispose_op=0, blend_op=0,
                        )
                    else:
                        raise APNGError(
                            STRUCTURE,
                            "遇到 IDAT 图像数据，但前面没有对应的 fcTL 帧控制块"
                            "（APNG 第一帧必须先有 fcTL 再跟 IDAT），结构非法，整片拒收。",
                            chunk="IDAT", offset=chunk_offset,
                        )
                _drain_chunk(f, length, ctype, chunk_no, chunk_offset, sink=feed_frame)
                continue

            if ctype == b"fdAT":
                if cur is None:
                    raise APNGError(
                        STRUCTURE,
                        "遇到 fdAT 帧数据，但前面没有对应的 fcTL 帧控制块，"
                        "结构非法，整片拒收。", chunk="fdAT", offset=chunk_offset,
                    )
                seq_buf = bytearray()
                fd_seq: int | None = None

                def fd_sink(block: bytes) -> None:
                    nonlocal fd_seq
                    if fd_seq is None:
                        need = 4 - len(seq_buf)
                        seq_buf.extend(block[:need])
                        block = block[need:]
                        if len(seq_buf) == 4:
                            fd_seq = struct.unpack(">I", bytes(seq_buf))[0]
                            check_seq(fd_seq, "fdAT 帧数据块", chunk_no)
                    if block:
                        feed_frame(block)

                _drain_chunk(f, length, ctype, chunk_no, chunk_offset, sink=fd_sink)
                if fd_seq is None:
                    raise APNGError(
                        TRUNCATED,
                        f"第 {chunk_no} 个 fdAT 块不足 4 字节序列号，文件截断，整片拒收。",
                        chunk="fdAT", offset=chunk_offset,
                    )
                continue

            if ctype == b"IEND":
                # IEND 数据长度应为 0；仍走统一 CRC 校验
                _drain_chunk(f, length, ctype, chunk_no, chunk_offset)
                saw_iend = True
                break

            # 其它辅助块（tEXt / bKGD / gAMA ...）：跳过但同样校验 CRC
            _drain_chunk(f, length, ctype, chunk_no, chunk_offset)

        if not saw_iend:
            raise APNGError(
                TRUNCATED,
                "文件在 IEND 结束块之前中断（没有读到 PNG 结束标记）；"
                "上传文件被截断或传输不完整，整片拒收。",
            )

        if cur is not None:
            entries.append(finalize_frame(cur))
            cur = None

        if not entries:
            raise APNGError(
                STRUCTURE,
                "文件中没有任何可还原的图像帧（既无 IDAT 也无 fdAT 数据），整片拒收。",
            )

        if saw_acTL and ac_num_frames is not None and ac_num_frames != len(entries):
            raise APNGError(
                STRUCTURE,
                f"acTL 声明 num_frames={ac_num_frames}，但实际解析到 "
                f"{len(entries)} 个 fcTL 帧；帧数不一致，文件可能被截断或篡改，整片拒收。",
                chunk="acTL",
                detail={"declared": ac_num_frames, "actual": len(entries)},
            )

    # ---- 组织封面 / 动画帧编号 ---------------------------------------------
    cover_entry = entries[0]
    cover_entry["role"] = "cover"
    cover_excluded = bool(
        cover_marker and cover_marker.get("cover_excluded_from_numbering") is True
    )
    if cover_excluded and len(entries) >= 2:
        picker = entries[1:]
        for no, entry in enumerate(picker, start=1):
            entry["frame_no"] = no
        cover_entry["frame_no"] = 0
    else:
        # 标准 APNG / 普通 PNG：所有帧都进入选帧列表，首帧即 IDAT 默认封面
        picker = entries
        for no, entry in enumerate(picker, start=1):
            entry["frame_no"] = no
        cover_excluded = False

    job_id = job_dir.name
    # 正常收尾：所有 DISPOSE_PREVIOUS 底图都应已在出图后还原并删除；
    # 兜底清掉任何残留暂存文件，再移除空的 scratch 目录（坏片则由上层整目录删除）。
    for sp in scratch_paths:
        try:
            if sp.exists():
                sp.unlink()
                scratch.remove(sp)
        except OSError:
            pass
    try:
        scratch_dir.rmdir()
    except OSError:
        pass

    elapsed_ms = round((time.monotonic() - started_at) * 1000.0, 3)
    metrics = {
        # 好片整段处理（解析+逐帧还原+逐帧出图）墙钟耗时
        "processing_ms": elapsed_ms,
        # 逐帧出图（整幅 PNG + 缩略图编码写盘）耗时，单位 ms
        "frame_output_ms": frame_timings,
        "frame_output_ms_max": max(frame_timings) if frame_timings else 0.0,
        "frame_output_ms_avg": (
            round(sum(frame_timings) / len(frame_timings), 3) if frame_timings else 0.0
        ),
        # 额外暂存峰值（原始上传、.tmp 等临时文件，不含交付用帧/缩略图 PNG）
        "scratch_peak_bytes": scratch.peak,
        "scratch_peak_mib": round(scratch.peak / (1024 * 1024), 3),
        "rss_budget_mib": 160,
    }
    manifest = {
        "schema": "apng-frame-picker/1",
        "job_id": job_id,
        "filename": original_filename,
        "source_bytes": source_size,
        "processed_at": datetime.now(timezone.utc).isoformat(),
        "metrics": metrics,
        "canvas": {
            "width": canvas_w,
            "height": canvas_h,
            "bit_depth": 8,
            "color_type": 6,
            "color_model": "RGBA",
            "interlace": 0,
        },
        "apng": {
            "is_apng": bool(saw_acTL),
            "num_frames_declared": ac_num_frames,
            "num_plays": ac_num_plays,
            "cover_marker": cover_marker,
        },
        "cover_excluded_from_numbering": cover_excluded,
        "cover": cover_entry,
        "picker_frames": picker,
        "all_frames": entries,
        "animation_frame_count": len(picker),
    }

    manifest_path = job_dir / "manifest.json"
    tmp = manifest_path.with_suffix(".json.tmp")
    scratch.note(tmp)  # 原子写清单用的临时文件计入额外暂存
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    scratch.note(tmp)  # 写完按实际大小刷新峰值
    os.replace(tmp, manifest_path)
    scratch.remove(tmp)  # 临时文件已改名成交付物，退出暂存统计
    return manifest


def load_manifest(job_dir: str | os.PathLike) -> dict:
    path = Path(job_dir) / "manifest.json"
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)
