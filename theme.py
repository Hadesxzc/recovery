"""Visual building blocks for the terminal UI: gradient logo, badges, step tracker,
key chips, drive cards and option cards. Only box-drawing / block glyphs that render in
both Windows Terminal and the classic PowerShell console are used."""
import shutil

from rich import box
from rich.align import Align
from rich.columns import Columns
from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

CYAN = (0, 212, 255)
VIOLET = (178, 102, 255)
PINK = (255, 92, 168)
ACCENT = "#00d4ff"
ACCENT2 = "#b266ff"
OK = "#3ddc84"
WARN = "#ffb020"
BAD = "#ff5c7a"
MUTED = "#7a8394"
CARD = "#2a3040"

_FONT = {
    "R": ["██████╗ ", "██╔══██╗", "██████╔╝", "██╔══██╗", "██║  ██║", "╚═╝  ╚═╝"],
    "E": ["███████╗", "██╔════╝", "█████╗  ", "██╔══╝  ", "███████╗", "╚══════╝"],
    "C": [" ██████╗", "██╔════╝", "██║     ", "██║     ", "╚██████╗", " ╚═════╝"],
    "O": [" ██████╗ ", "██╔═══██╗", "██║   ██║", "██║   ██║", "╚██████╔╝", " ╚═════╝ "],
    "V": ["██╗   ██╗", "██║   ██║", "██║   ██║", "╚██╗ ██╔╝", " ╚████╔╝ ", "  ╚═══╝  "],
    "Y": ["██╗   ██╗", "╚██╗ ██╔╝", " ╚████╔╝ ", "  ╚██╔╝  ", "   ██║   ", "   ╚═╝   "],
}


def term_width(cap=118):
    """Usable width: one column less than the window so lines never wrap or scroll sideways."""
    return max(40, min(shutil.get_terminal_size((100, 30)).columns - 1, cap))


def _lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def gradient(text, start=CYAN, mid=VIOLET, end=PINK, bold=True):
    """Text coloured left-to-right through three colours."""
    out = Text()
    n = max(len(text) - 1, 1)
    for i, ch in enumerate(text):
        t = i / n
        c = _lerp(start, mid, t * 2) if t < 0.5 else _lerp(mid, end, (t - 0.5) * 2)
        out.append(ch, style=f"{'bold ' if bold else ''}rgb({c[0]},{c[1]},{c[2]})")
    return out


def logo(width):
    word = "RECOVERY"
    rows = ["".join(_FONT[ch][r] for ch in word) for r in range(6)]
    if width < len(rows[0]) + 6:
        return Align.center(gradient("━━  R E C O V E R Y  ━━"))
    lines = Text()
    for r, row in enumerate(rows):
        lines.append_text(gradient(row))
        if r < 5:
            lines.append("\n")
    return Align.center(lines)


def badge(label, fg="#0b0f17", bg=ACCENT):
    return Text(f" {label} ", style=f"bold {fg} on {bg}")


def badges(items):
    t = Text()
    for i, (label, bg) in enumerate(items):
        if i:
            t.append("  ")
        t.append_text(badge(label, bg=bg))
    return Align.center(t)


STEPS = ["Source", "Scan type", "Save to", "Recover"]


def stepper(current):
    """● Source ── ● Scan type ── ○ Save to ── ○ Recover  (current step highlighted)."""
    t = Text()
    for i, name in enumerate(STEPS, 1):
        if i > 1:
            t.append("  ───  ", style=OK if i <= current else MUTED)
        if i < current:
            t.append("● ", style=OK)
            t.append(name, style=OK)
        elif i == current:
            t.append("● ", style=f"bold {ACCENT}")
            t.append(name, style=f"bold {ACCENT} underline")
        else:
            t.append("○ ", style=MUTED)
            t.append(name, style=MUTED)
    return Align.center(t)


def chip(key, label):
    t = Text()
    t.append(f" {key} ", style=f"bold #0b0f17 on {ACCENT}")
    t.append(f" {label}", style="bold white")
    return t


def chip_row(items):
    t = Text()
    for i, (k, label) in enumerate(items):
        if i:
            t.append("     ")
        t.append_text(chip(k, label))
    return t


def section(title, hint=""):
    t = Text()
    t.append("▌ ", style=f"bold {ACCENT2}")
    t.append(title, style="bold white")
    if hint:
        t.append(f"   {hint}", style=MUTED)
    return t


def usage_bar(used, total, width=22):
    if not total:
        return Text("─" * width, style=MUTED)
    frac = max(0.0, min(1.0, used / total))
    n = round(frac * width)
    color = OK if frac < 0.7 else WARN if frac < 0.9 else BAD
    t = Text("━" * n, style=color)
    t.append("━" * (width - n), style="#3a4357")
    t.append(f" {frac * 100:3.0f}%", style=MUTED)
    return t


def drive_card(index, d, fmt_bytes, quick_ok, is_system):
    kind = d["kind"]
    removable = kind == "Removable"
    border = ACCENT2 if removable else (MUTED if is_system else "#4c5a73")
    fs = d["fs"]
    raw = fs.upper().startswith("RAW")
    body = Table.grid(padding=(0, 1))
    body.add_column()
    name = d["label"] or ("USB drive" if removable else "Local disk")
    body.add_row(Text(name, style="bold white"))
    line = Text()
    line.append(("RAW · damaged?" if raw else fs), style=BAD if raw else ACCENT)
    line.append("  ·  ", style=MUTED)
    line.append(fmt_bytes(d["size"]) if d["size"] else "?", style="white")
    body.add_row(line)
    body.add_row(usage_bar(d["size"] - d.get("free", 0), d["size"]))
    tag = Text()
    if raw:
        tag.append("● needs recovery", style=BAD)
    elif quick_ok:
        tag.append("● names + folders", style=OK)
    else:
        tag.append("● deep scan only", style=WARN)
    body.add_row(tag)
    title = Text()
    title.append(f" {index} ", style=f"bold #0b0f17 on {ACCENT if not is_system else MUTED}")
    title.append(f"  {d['letter']}  ", style="bold white")
    sub = Text(f" {'USB / SD' if removable else 'System disk' if is_system else kind} ", style=f"bold {border}")
    return Panel(body, title=title, title_align="left", subtitle=sub, subtitle_align="right",
                 border_style=border, box=box.ROUNDED, width=card_width(), padding=(0, 1))


_CARD_W = [34]


def card_width():
    return _CARD_W[0]


def set_card_width(total):
    """Fit 3 cards per row on a normal window, 2 or 1 on narrow ones."""
    for per_row in (3, 2, 1):
        w = (total - 2 - (per_row - 1)) // per_row
        if w >= 30:
            _CARD_W[0] = min(w, 40)
            return
    _CARD_W[0] = max(total - 2, 24)


def option_menu(options, recommended):
    """Aligned menu: number chip, bold name, muted description; recommended row highlighted."""
    t = Table(box=box.ROUNDED, show_header=False, show_lines=True, border_style="#3a4357",
              expand=True, padding=(0, 1))
    t.add_column(width=5, justify="center", vertical="middle")
    t.add_column(ratio=1)
    for i, (name, desc) in enumerate(options, 1):
        rec = str(i) == str(recommended)
        num = Text(f" {i} ", style=f"bold #0b0f17 on {ACCENT if rec else '#5b6478'}")
        txt = Text()
        txt.append(name, style=f"bold {ACCENT if rec else 'white'}")
        if rec:
            txt.append("   ")
            txt.append(" RECOMMENDED ", style=f"bold #0b0f17 on {OK}")
        txt.append("\n")
        txt.append(desc, style="#aab3c2")
        t.add_row(num, txt)
    return t


def option_card(index, name, desc, recommended=False, width=54):
    title = Text()
    title.append(f" {index} ", style=f"bold #0b0f17 on {ACCENT if recommended else '#5b6478'}")
    title.append(f"  {name}", style="bold white")
    body = Text(desc, style="#c5cbd6")
    sub = Text(" RECOMMENDED ", style=f"bold #0b0f17 on {OK}") if recommended else None
    return Panel(body, title=title, title_align="left", subtitle=sub, subtitle_align="right",
                 border_style=ACCENT if recommended else "#3a4357", box=box.ROUNDED,
                 width=width, padding=(0, 1))


def card_grid(cards, width):
    return Columns(cards, padding=(0, 1), expand=False, align="left") if cards else Text("")


def kv_table(rows):
    t = Table.grid(padding=(0, 3))
    t.add_column(style=f"bold {ACCENT}", justify="right")
    t.add_column()
    for k, v in rows:
        t.add_row(k, v)
    return t


def big_number(n, label, color=OK):
    t = Text()
    t.append(f"{n}", style=f"bold {color}")
    t.append(f"  {label}", style="white")
    return t


def frame(*parts):
    return Group(*parts)
