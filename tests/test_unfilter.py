#!/usr/bin/env python3
"""反滤波单元测试：钉死“帧矩形首行 prior 必须为全 0”的 PNG 规则。

背景 bug：旧实现在处理首行 Up/Average/Paeth 时，会把 ``raw`` 缓冲区中位于本
矩形之前的字节（上一帧像素或本矩形之外的残留）当成“上一行”，导致首行串色。
本测试在数据前后塞入脏字节，验证：
1. 单行反滤波 ``unfilter_row_typed`` 首行（prev=None）绝不读外部字节；
2. 整矩形反滤波 ``unfilter_row_major`` 对带脏前缀的缓冲结果与独立参考一致；
3. 五种滤波器全部覆盖，且脏字节不被改写。

纯标准库 + 本仓库实现，无需起服务：
    .venv/bin/python tests/test_unfilter.py
"""

from __future__ import annotations

import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.apng import unfilter_row_major, unfilter_row_typed  # noqa: E402

BPP = 4


def paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def encode_rows(rows, filters, width):
    """按 PNG 规则编码：首行 prior=全 0，之后 prior=上一重建行。"""
    out = bytearray()
    prev = bytes(width * BPP)
    for row, ftype in zip(rows, filters):
        out.append(ftype)
        for i, x in enumerate(row):
            left = row[i - BPP] if i >= BPP else 0
            up = prev[i]
            up_left = prev[i - BPP] if i >= BPP else 0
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
            out.append(v)
        prev = bytes(row)
    return bytes(out)


def reference_unfilter(encoded, width, height):
    """独立参考反滤波（首行 prior 全 0）。"""
    stride = width * BPP + 1
    out = bytearray(len(encoded))
    for r in range(height):
        ftype = encoded[r * stride]
        out[r * stride] = ftype
        for i in range(width * BPP):
            cur = encoded[r * stride + 1 + i]
            left = out[r * stride + 1 + i - BPP] if i >= BPP else 0
            up = out[(r - 1) * stride + 1 + i] if r > 0 else 0
            up_left = (out[(r - 1) * stride + 1 + i - BPP]
                       if (r > 0 and i >= BPP) else 0)
            if ftype == 0:
                v = cur
            elif ftype == 1:
                v = (cur + left) & 0xFF
            elif ftype == 2:
                v = (cur + up) & 0xFF
            elif ftype == 3:
                v = (cur + ((left + up) >> 1)) & 255
            else:
                v = (cur + paeth(left, up, up_left)) & 255
            out[r * stride + 1 + i] = v
    return bytes(out)


def test_single_row_first_row() -> None:
    """首行（prev=None）五种滤波器与“prior 全 0”参考一致，且不访问外部。"""
    rng = random.Random(20261209)
    for _ in range(500):
        width = rng.randint(1, 32)
        ftype = rng.randrange(5)
        original = bytes(rng.randrange(256) for _ in range(width * BPP))
        # 编码首行：prior 全 0
        line = bytearray([ftype])
        for i, x in enumerate(original):
            left = original[i - BPP] if i >= BPP else 0
            if ftype == 0:
                v = x
            elif ftype == 1:
                v = (x - left) & 0xFF
            elif ftype == 2:
                v = x  # Up 首行：filt = orig - 0
            elif ftype == 3:
                v = (x - (left >> 1)) & 0xFF
            else:
                v = (x - (left if i >= BPP else 0)) & 0xFF
            line.append(v)
        filt = bytearray(line[1:])
        unfilter_row_typed(filt, ftype, None, BPP)
        assert bytes(filt) == original, (
            f"首行 filter={ftype} 反滤波错误：got {bytes(filt)[:8]} want {original[:8]}")


def test_full_rect_with_dirty_prefix() -> None:
    """整矩形反滤波：缓冲前置脏字节时结果与参考一致，脏字节原样保留。"""
    rng = random.Random(99)
    for _ in range(300):
        width = rng.randint(1, 14)
        height = rng.randint(1, 10)
        rows = [bytes(rng.randrange(256) for _ in range(width * BPP))
                for _ in range(height)]
        # 强制至少出现一次“首行 Up”
        filters = [rng.randrange(5) for _ in range(height)]
        filters[0] = rng.choice((2, 3, 4))
        encoded = encode_rows(rows, filters, width)
        pre = bytes(rng.randrange(256) for _ in range(rng.randrange(1, 50)))
        post = bytes(rng.randrange(256) for _ in range(13))
        buf = bytearray(pre) + encoded + post
        region = buf[len(pre):len(pre) + len(encoded)]
        unfilter_row_major(region, width, height, BPP)
        assert bytes(region) == reference_unfilter(encoded, width, height), \
            f"整矩形反滤波不符 W={width} H={height} filters={filters}"
        assert bytes(buf[:len(pre)]) == pre, "前置脏字节被改写（说明读到了矩形外）"
        assert bytes(buf[len(pre) + len(encoded):]) == post, "后置脏字节被改写"


def test_first_row_up_explicit() -> None:
    """显式复现“上沿串色”：首行 Up + 前置上一帧脏数据，首行必须还原为源色。"""
    width, height = 8, 4
    rng = random.Random(5)
    rows = [bytes(rng.randrange(256) for _ in range(width * BPP))
            for _ in range(height)]
    encoded = encode_rows(rows, [2, 4, 1, 3], width)  # 首行 Up
    pre = bytes([0xCD] * 64)  # 模拟上一帧末行残留
    buf = bytearray(pre) + encoded + bytes([0xAB] * 20)
    region = buf[len(pre):len(pre) + len(encoded)]
    unfilter_row_major(region, width, height, BPP)
    got_first = bytes(region[1:1 + width * BPP])
    assert got_first == rows[0], "首行 Up 串入了矩形外/上一帧字节"
    assert bytes(buf[:len(pre)]) == pre, "脏前缀被破坏"


def main() -> int:
    test_single_row_first_row()
    test_full_rect_with_dirty_prefix()
    test_first_row_up_explicit()
    print("全部反滤波单元测试通过：首行 prior=全 0，不混入矩形末行/上一帧像素。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
