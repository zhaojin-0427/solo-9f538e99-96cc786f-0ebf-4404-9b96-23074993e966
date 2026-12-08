#!/usr/bin/env python3
"""仓库根目录便捷入口：等价于 ``python3 scripts/generate_samples.py``。

评测/自测若在仓库根目录直接运行 ``python generate_samples.py`` 也能生成
好坏样片；脚本仅使用 Python 标准库，无需安装依赖。
"""
import runpy
import sys
from pathlib import Path

if __name__ == "__main__":
    target = Path(__file__).resolve().parent / "scripts" / "generate_samples.py"
    sys.argv[0] = str(target)
    runpy.run_path(str(target), run_name="__main__")
