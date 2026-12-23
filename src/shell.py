#!/usr/bin/env python3
"""兼容原始项目习惯的终端启动垫片：`python src/shell.py` 与 `python src/shell.py --inventory`。"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

_SRC = Path(__file__).resolve().parent
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from cs2_tradeup.tui.classic_shell import run_classic_shell  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="CS2 Trade-Up Forge 终端工作台（原版风格优化版）")
    ap.add_argument("--no-clear", action="store_true", help="每次刷新不顶屏，保留完整平铺输出")
    ap.add_argument("--no-color", action="store_true", help="关闭 ANSI 颜色")
    ap.add_argument("--inventory", action="store_true", help="直接进入只读库存核对面板")
    ap.add_argument("--db", default="forge.db", help="SQLite 业务库文件路径（默认 forge.db）")
    args = ap.parse_args()
    return run_classic_shell(
        db_path=args.db,
        inventory_only=args.inventory,
        no_clear=args.no_clear,
        no_color=args.no_color,
    )


if __name__ == "__main__":
    sys.exit(main())
