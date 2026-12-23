"""原版风格轻量 ANSI 终端排版工具（继承并优化原始项目 src/ui.py 与三行矩阵风格）。

零第三方依赖（仅用 Python 标准库）：
- 中文东亚双宽字符精确对齐（pad / table / clip / wrap_text）
- 保留终端滚动历史的刷屏（scroll_off，往上滚仍能回看上一屏配方与编号；按 c 才真清屏）
- 统一金额与盈亏着色（高于总成本标绿、缺价显示 —、比例进度条 ████░░░░）
- 原版标志性的「选项 / 按钮 / 状态」三行自适应分块矩阵（render_matrix）
"""

from __future__ import annotations

import os
import shutil
import sys
import unicodedata
from typing import Any, Sequence


def _enable_windows_vt() -> bool:
    if os.name != "nt":
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        return bool(kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7))
    except Exception:
        return False


_TTY = sys.stdout.isatty()
_ANSI_OK = _enable_windows_vt() if _TTY else False
_COLOR = (
    _TTY
    and _ANSI_OK
    and os.environ.get("TERM") != "dumb"
    and not os.environ.get("NO_COLOR")
    and not os.environ.get("BUFF_NO_COLOR")
)
_CLEAR = True


def set_clear(enabled: bool) -> None:
    global _CLEAR
    _CLEAR = bool(enabled)


def set_color(enabled: bool | None) -> None:
    global _COLOR
    if enabled is False:
        _COLOR = False
    elif enabled is True:
        _COLOR = True


def clear() -> None:
    """真清屏（连同滚动历史一起抹除，仅在按 c 时触发）。"""
    if not (_TTY and _ANSI_OK and _CLEAR):
        return
    sys.stdout.write("\033[3J\033[2J\033[H")
    sys.stdout.flush()


def terminal_rows() -> int:
    return shutil.get_terminal_size((112, 28)).lines


def term_width(default: int = 112) -> int:
    """读取终端列宽；管道或窄回退默认 112 列，避免像旧版回退 80 列误把『名称』列挤掉。"""
    try:
        cols = shutil.get_terminal_size(fallback=(default, 28)).columns
        return cols if cols >= 60 else default
    except OSError:
        return default


def scroll_off(lines: int) -> None:
    """把上一屏顶入终端滚动缓冲并回到左上角（往上滚仍能回看旧内容）。"""
    if not (_TTY and _ANSI_OK and _CLEAR) or os.environ.get("TERM") == "dumb":
        return
    n = max(0, int(lines))
    if n:
        sys.stdout.write("\n" * n)
    sys.stdout.write("\033[H")
    sys.stdout.flush()


def c(text: Any, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOR else str(text)


def dim(t: Any) -> str:
    return c(t, "2")


def bold(t: Any) -> str:
    return c(t, "1")


def green(t: Any) -> str:
    return c(t, "32")


def yellow(t: Any) -> str:
    return c(t, "33")


def red(t: Any) -> str:
    return c(t, "31")


def cyan(t: Any) -> str:
    return c(t, "36")


def magenta(t: Any) -> str:
    return c(t, "35")


def money(x: Any) -> str:
    if x is None or x == "" or x == "PENDING":
        return dim("—")
    try:
        return f"¥{float(x):.2f}"
    except (TypeError, ValueError):
        return dim("—")


def price(x: Any, over: Any = None) -> str:
    """产物价格统一渲染：有价写金额，净值/售价高于成本标绿，缺价写『—』。"""
    if x is None or x == "":
        return dim("—")
    try:
        v = float(x)
    except (TypeError, ValueError):
        return dim("—")
    if v <= 0:
        return dim("—")
    s = money(v)
    if over is not None:
        try:
            if v >= float(over):
                return green(s)
        except (TypeError, ValueError):
            pass
    return s


def bar(
    x: Any,
    width: int = 10,
    good: float = 0.6,
    ok: float = 0.4,
    colorize: bool = True,
) -> str:
    try:
        v = max(0.0, min(1.0, float(x)))
    except (TypeError, ValueError):
        return dim("░" * width)
    filled = int(round(v * width))
    block = "█" * filled + "░" * (width - filled)
    if not colorize:
        return block
    if v >= good:
        return green(block)
    if v >= ok:
        return yellow(block)
    return red(block)


def strip_ansi(s: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(s):
        if s[i] == "\033":
            j = s.find("m", i)
            i = len(s) if j < 0 else j + 1
            continue
        out.append(s[i])
        i += 1
    return "".join(out)


def dwidth(s: Any) -> int:
    txt = strip_ansi("" if s is None else str(s))
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in txt)


def pad(s: Any, width: int, align: str = "<") -> str:
    txt = "" if s is None else str(s)
    gap = max(0, width - dwidth(txt))
    if align == ">":
        return " " * gap + txt
    if align == "^":
        left = gap // 2
        return " " * left + txt + " " * (gap - left)
    return txt + " " * gap


def split_ansi(s: str) -> tuple[str, str, str]:
    i = 0
    while i < len(s) and s[i] == "\033":
        j = s.find("m", i)
        if j < 0:
            break
        i = j + 1
    k = len(s)
    while True:
        j = s.rfind("\033", i, k)
        if j < 0:
            break
        t, ok = j, True
        while t < k:
            if s[t] != "\033":
                ok = False
                break
            e = s.find("m", t)
            if e < 0 or e >= k:
                ok = False
                break
            t = e + 1
        if not ok:
            break
        k = j
    return s[:i], s[i:k], s[k:]


def clip(s: Any, width: int, mark: str = "…") -> str:
    txt = "" if s is None else str(s)
    if width <= 0 or dwidth(txt) <= width:
        return txt
    prefix, body, suffix = split_ansi(txt)
    out, w = "", 0
    limit = width - dwidth(mark)
    for ch in body:
        cw = 2 if unicodedata.east_asian_width(ch) in "WF" else 1
        if w + cw > limit:
            break
        out += ch
        w += cw
    return f"{prefix}{out}{mark}{suffix}"


def wrap_text(s: Any, width: int, seps: str = " ｜/，、；") -> list[str]:
    txt = "" if s is None else str(s)
    if width <= 0 or dwidth(txt) <= width:
        return [txt]
    prefix, body, suffix = split_ansi(txt)
    out: list[str] = []
    line, line_w, brk = "", 0, -1
    for ch in body:
        cw = 2 if unicodedata.east_asian_width(ch) in "WF" else 1
        if line and line_w + cw > width:
            if 0 < brk < len(line):
                out.append(line[:brk].rstrip())
                line = line[brk:].lstrip()
            else:
                out.append(line)
                line = ""
            line_w = dwidth(line)
            brk = -1
        line += ch
        line_w += cw
        if ch in seps:
            brk = len(line)
    if line:
        out.append(line)
    return [f"{prefix}{x}{suffix}" for x in out]


def para(s: str, width: int | None = None, indent: str = "  ") -> str:
    w = width or max(30, term_width() - dwidth(indent))
    parts = wrap_text(s, w, seps=" ，、；：/｜")
    return "\n".join([parts[0]] + [indent + p for p in parts[1:]])


def table(
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    aligns: Sequence[str] | None = None,
    gap: str = "  ",
    max_width: int | None = None,
    optional: Sequence[int] | None = None,
) -> str:
    """原版风格无竖框对齐表（── 分隔线，窄屏优先折叠次要列，绝不误丢主名称列）。"""
    align_list = list(aligns) if aligns is not None else ["<"] * len(headers)
    n = len(headers)
    str_rows = [["" if cell is None else str(cell) for cell in r] for r in rows]
    widths = [dwidth(h) for h in headers]
    for row in str_rows:
        for i, cell in enumerate(row[:n]):
            widths[i] = max(widths[i], dwidth(cell))

    limit = max_width or max(60, term_width() - 1)
    cols = list(range(n))
    total = sum(widths) + dwidth(gap) * max(0, n - 1)
    for i in optional or ():
        if total <= limit or i not in cols:
            continue
        cols.remove(i)
        total -= widths[i] + dwidth(gap)

    floors = {
        i: max(10, min(dwidth(headers[i]), 16))
        for i in cols
        if align_list[i] == "<"
    }
    while total > limit:
        cands = [i for i in floors if widths[i] > floors[i]]
        if not cands:
            break
        widest = max(cands, key=lambda idx: (widths[idx], idx))
        widths[widest] -= 1
        total -= 1

    lines = [gap.join(pad(bold(headers[i]), widths[i], align_list[i]) for i in cols)]
    lines.append(gap.join(dim("─" * widths[i]) for i in cols))
    for row in str_rows:
        cells = [
            wrap_text(row[i] if i < len(row) else "", widths[i]) for i in cols
        ]
        height = max(len(cell_lines) for cell_lines in cells) if cells else 1
        for k in range(height):
            lines.append(
                gap.join(
                    pad(
                        cells[j][k] if k < len(cells[j]) else "",
                        widths[i],
                        align_list[i],
                    )
                    for j, i in enumerate(cols)
                ).rstrip()
            )
    return "\n".join(lines)


def render_matrix(columns: Sequence[dict[str, str]], *, title: str, max_cell: int = 24) -> str:
    """渲染原版标志性的『选项 / 按钮 / 状态』三行矩阵（宽屏并排、窄屏自动折块）。"""
    chunks: list[list[dict[str, str]]] = []
    cur: list[dict[str, str]] = []
    limit = max(60, term_width() - 1)
    used = 4

    def _c(txt: str) -> str:
        return clip(txt, max_cell) if dwidth(txt) > max_cell else txt

    for col in columns:
        w = max(
            dwidth(_c(col["name"])),
            dwidth(_c(col["key"])),
            dwidth(_c(col["value"])),
        )
        need = w + 2
        if cur and used + need > limit:
            chunks.append(cur)
            cur, used = [], 4
        cur.append(col)
        used += need
    if cur:
        chunks.append(cur)

    out_lines = [bold(title)]
    for chunk in chunks:
        headers = ["选项"] + [_c(col["name"]) for col in chunk]
        buttons = ["按钮"] + [_c(col["key"]) for col in chunk]
        states = ["状态"] + [_c(col["value"]) for col in chunk]
        out_lines.append(table(headers, [buttons, states], ["<"] * (1 + len(chunk))))
    return "\n".join(out_lines)
