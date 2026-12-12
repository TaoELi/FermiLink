"""Interactive arrow-key TUI selectors and scientific cartoon animations for FermiLink."""

from __future__ import annotations

import asyncio
import builtins
import contextlib
from dataclasses import dataclass
import os
import shutil
import sys
import time
from typing import Any, Generic, TypeVar

T = TypeVar("T")


def is_real_tty() -> bool:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    if getattr(builtins.input, "__module__", "builtins") != "builtins":
        return False
    return os.getenv("TERM", "").lower() != "dumb"


def use_ansi_colors() -> bool:
    if os.getenv("NO_COLOR"):
        return False
    if os.getenv("TERM", "").lower() == "dumb":
        return False
    return bool(sys.stdout.isatty())


def terminal_width(default: int = 96) -> int:
    try:
        return max(60, shutil.get_terminal_size((default, 24)).columns)
    except OSError:
        return default


# ---------------------------------------------------------------------------
# 1. Interactive Arrow-Key & Live-Filter TUI Selector (Pure Python stdlib)
# ---------------------------------------------------------------------------


class HarnessQuitRequested(Exception):
    """Raised when the user presses Ctrl+Z to quit the FermiLink harness immediately."""


@dataclass
class ChoiceItem(Generic[T]):
    """Single option in an interactive single-select or multi-select menu."""

    value: T
    label: str
    detail: str = ""
    badge: str = ""
    current: bool = False


@contextlib.contextmanager
def _raw_terminal_mode():
    """Hold raw non-canonical input mode (keeping output `\\n`->`\\r\\n` intact) across a selector."""
    if os.name == "nt":  # pragma: no cover
        yield
        return
    import termios

    fd = sys.stdin.fileno()
    old_attrs = termios.tcgetattr(fd)
    new_attrs = termios.tcgetattr(fd)
    # Input flags: disable CR->NL translation & XON/XOFF flow control
    new_attrs[0] &= ~(termios.ICRNL | termios.IXON)
    # Local flags: disable canonical buffering, echo, and ISIG (so Ctrl+C/Ctrl+Z arrive as bytes)
    new_attrs[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG | termios.IEXTEN)
    new_attrs[6][termios.VMIN] = 1
    new_attrs[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSADRAIN, new_attrs)
    try:
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)


def _read_raw_keypress() -> str:
    """Read a single logical keypress (including ANSI arrow escape sequences) from raw stdin."""
    if os.name == "nt":  # pragma: no cover
        import msvcrt

        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            ch2 = msvcrt.getwch()
            return {"H": "UP", "P": "DOWN", "K": "LEFT", "M": "RIGHT"}.get(ch2, "")
        if ch == "\r":
            return "ENTER"
        if ch == "\x1b":
            return "ESC"
        if ch == "\x03":
            return "CTRL_C"
        if ch == "\x1a":
            return "CTRL_Z"
        if ch in ("\x08", "\x7f"):
            return "BACKSPACE"
        return ch

    import select

    fd = sys.stdin.fileno()
    b1 = os.read(fd, 1)
    if not b1:
        return "ESC"
    c1 = b1.decode("utf-8", errors="ignore")
    if c1 == "\x1b":
        ready, _, _ = select.select([fd], [], [], 0.035)
        if not ready:
            return "ESC"
        b2 = os.read(fd, 1).decode("utf-8", errors="ignore")
        if b2 in ("[", "O"):
            ready2, _, _ = select.select([fd], [], [], 0.035)
            if ready2:
                b3 = os.read(fd, 1).decode("utf-8", errors="ignore")
                return {
                    "A": "UP",
                    "B": "DOWN",
                    "C": "RIGHT",
                    "D": "LEFT",
                }.get(b3, "ESC")
        return "ESC"
    if c1 in ("\r", "\n"):
        return "ENTER"
    if c1 == "\x03":
        return "CTRL_C"
    if c1 == "\x1a":  # Ctrl+Z
        return "CTRL_Z"
    if c1 == "\x04":
        return "ESC"
    if c1 == "\x10":  # Ctrl+P
        return "UP"
    if c1 == "\x0e":  # Ctrl+N
        return "DOWN"
    if c1 == "\t":
        return "TAB"
    if c1 in ("\x7f", "\x08"):
        return "BACKSPACE"
    return c1


def _erase_rendered_lines(out: Any, count: int) -> None:
    if count <= 0:
        return
    # Move up `count` lines and clear to end of screen
    out.write(f"\033[{count}A\r\033[J")
    out.flush()


def interactive_select(
    title: str,
    items: list[ChoiceItem[T]],
    *,
    subtitle: str = "",
    allow_back: bool = False,
    back_sentinel: Any = None,
    max_visible: int = 10,
) -> T | Any | None:
    """Render an inline Pi-style arrow-key + live-search picker.

    Returns the selected item's `value`, `back_sentinel` if `allow_back` and user pressed
    Left/Backspace on empty query, or `None` if cancelled with Esc/Ctrl+C.
    """
    if not items:
        return None

    # Non-TTY / unit-test fallback using numbered prompt via builtins.input
    if not is_real_tty():
        print(f"\n{title}")
        if subtitle:
            print(f"  {subtitle}")
        for idx, it in enumerate(items, start=1):
            cur = " *" if it.current else ""
            det = f" — {it.detail}" if it.detail else ""
            print(f"  [{idx}] {it.label}{cur}{det}")
        hint = (
            "Select number (blank to cancel"
            + (", 'b' for back" if allow_back else "")
            + "): "
        )
        try:
            ans = builtins.input(hint).strip()
        except (EOFError, KeyboardInterrupt):
            return None
        if not ans:
            return None
        if allow_back and ans.lower() in {"b", "back"}:
            return back_sentinel
        if ans.isdigit():
            i = int(ans) - 1
            if 0 <= i < len(items):
                return items[i].value
        for it in items:
            if it.label.lower() == ans.lower():
                return it.value
        return None

    out = sys.stdout
    query = ""
    cursor = next((i for i, it in enumerate(items) if it.current), 0)
    rendered_lines = 0

    cyan = "\033[1;36m"
    green = "\033[1;32m"
    yellow = "\033[33m"
    dim = "\033[2m"
    rev = "\033[7m"
    bold = "\033[1m"
    rst = "\033[0m"

    raw_ctx = _raw_terminal_mode()
    raw_ctx.__enter__()
    try:
        out.write("\033[?25l")  # Hide cursor while navigating menu
        out.flush()
        while True:
            q_low = query.lower().strip()
            filtered = (
                [
                    it
                    for it in items
                    if q_low in it.label.lower()
                    or q_low in it.detail.lower()
                    or q_low in it.badge.lower()
                ]
                if q_low
                else items
            )
            if filtered:
                cursor = max(0, min(cursor, len(filtered) - 1))
            else:
                cursor = 0

            width = min(88, max(52, terminal_width() - 6))
            inner_w = width - 4

            lines: list[str] = []
            top_title = f" {title} "[: inner_w - 2]
            bar_len = max(2, width - len(top_title) - 4)
            lines.append(f"{cyan}╭──{bold}{top_title}{rst}{cyan}{'─' * bar_len}╮{rst}")
            if subtitle:
                sub_trunc = subtitle[:inner_w]
                lines.append(
                    f"{cyan}│{rst} {dim}{sub_trunc:<{inner_w}}{rst} {cyan}│{rst}"
                )

            q_disp = query if query else "type to filter..."
            q_style = bold if query else dim
            search_txt = f"/ {q_disp}"[:inner_w]
            lines.append(
                f"{cyan}│{rst} {yellow}{q_style}{search_txt:<{inner_w}}{rst} {cyan}│{rst}"
            )
            lines.append(f"{cyan}├{'─' * (width - 2)}┤{rst}")

            if not filtered:
                empty_msg = "(no matching options — press Backspace)"[:inner_w]
                lines.append(
                    f"{cyan}│{rst} {dim}{empty_msg:<{inner_w}}{rst} {cyan}│{rst}"
                )
            else:
                half = max_visible // 2
                start = max(0, min(cursor - half, max(0, len(filtered) - max_visible)))
                end = min(len(filtered), start + max_visible)
                if start > 0:
                    up_more = f"  ↑ {start} more above"
                    lines.append(
                        f"{cyan}│{rst} {dim}{up_more:<{inner_w}}{rst} {cyan}│{rst}"
                    )
                for idx in range(start, end):
                    it = filtered[idx]
                    is_sel = idx == cursor
                    prefix = "❯ " if is_sel else "  "
                    cur_mark = " ●" if it.current else ""
                    badge_str = f" [{it.badge}]" if it.badge else ""
                    left_col = f"{prefix}{it.label}{cur_mark}{badge_str}"
                    rem = inner_w - len(left_col)
                    if it.detail and rem > 6:
                        det_trunc = it.detail[: rem - 3]
                        row_plain = f"{left_col} — {det_trunc}"
                    else:
                        row_plain = left_col[:inner_w]
                    padded = f"{row_plain:<{inner_w}}"
                    if is_sel:
                        lines.append(
                            f"{cyan}│{rst} {green}{rev}{padded}{rst} {cyan}│{rst}"
                        )
                    elif it.current:
                        lines.append(f"{cyan}│{rst} {green}{padded}{rst} {cyan}│{rst}")
                    else:
                        lines.append(f"{cyan}│{rst} {padded} {cyan}│{rst}")
                if end < len(filtered):
                    dn_more = f"  ↓ {len(filtered) - end} more below"
                    lines.append(
                        f"{cyan}│{rst} {dim}{dn_more:<{inner_w}}{rst} {cyan}│{rst}"
                    )

            back_hint = " • ←/Bksp back" if allow_back else ""
            footer_hint = f"↑/↓ move • Enter select{back_hint} • Esc cancel"[:inner_w]
            lines.append(f"{cyan}├{'─' * (width - 2)}┤{rst}")
            lines.append(
                f"{cyan}│{rst} {dim}{footer_hint:<{inner_w}}{rst} {cyan}│{rst}"
            )
            lines.append(f"{cyan}╰{'─' * (width - 2)}╯{rst}")

            _erase_rendered_lines(out, rendered_lines)
            out.write("\n".join(lines) + "\n")
            out.flush()
            rendered_lines = len(lines)

            key = _read_raw_keypress()
            if key == "CTRL_Z":
                _erase_rendered_lines(out, rendered_lines)
                raise HarnessQuitRequested()
            if key in ("ESC", "CTRL_C"):
                _erase_rendered_lines(out, rendered_lines)
                return None
            if key == "UP":
                if filtered:
                    cursor = (cursor - 1) % len(filtered)
            elif key == "DOWN":
                if filtered:
                    cursor = (cursor + 1) % len(filtered)
            elif key == "LEFT" and allow_back and not query:
                _erase_rendered_lines(out, rendered_lines)
                return back_sentinel
            elif key == "BACKSPACE":
                if query:
                    query = query[:-1]
                    cursor = 0
                elif allow_back:
                    _erase_rendered_lines(out, rendered_lines)
                    return back_sentinel
            elif key == "ENTER":
                if filtered:
                    chosen = filtered[cursor].value
                    _erase_rendered_lines(out, rendered_lines)
                    return chosen
            elif len(key) == 1 and key.isprintable():
                query += key
                cursor = 0
    finally:
        raw_ctx.__exit__(None, None, None)
        out.write("\033[?25h")
        out.flush()


def interactive_multi_select(
    title: str,
    items: list[ChoiceItem[str]],
    *,
    subtitle: str = "",
    max_visible: int = 10,
) -> list[str] | None:
    """Interactive checkbox multi-selector (`Space` toggles `[✓]`, `Enter` confirms)."""
    if not items:
        return []

    selected: set[str] = {it.value for it in items if it.current}
    initially_empty = len(selected) == 0
    toggled_any = False

    if not is_real_tty():
        print(f"\n{title}")
        for idx, it in enumerate(items, start=1):
            mark = "x" if it.value in selected else " "
            print(f"  [{idx}] [{mark}] {it.label} {it.detail}")
        try:
            ans = builtins.input(
                "Enter comma-separated numbers (or 'clear', blank to cancel): "
            ).strip()
        except (EOFError, KeyboardInterrupt):
            return None
        if not ans:
            return None
        if ans.lower() == "clear":
            return []
        picked: list[str] = []
        for part in ans.split(","):
            tok = part.strip()
            if tok.isdigit():
                i = int(tok) - 1
                if 0 <= i < len(items):
                    picked.append(items[i].value)
        return picked

    out = sys.stdout
    query = ""
    cursor = 0
    rendered_lines = 0

    cyan = "\033[1;36m"
    green = "\033[1;32m"
    yellow = "\033[33m"
    dim = "\033[2m"
    rev = "\033[7m"
    bold = "\033[1m"
    rst = "\033[0m"

    raw_ctx = _raw_terminal_mode()
    raw_ctx.__enter__()
    try:
        out.write("\033[?25l")
        out.flush()
        while True:
            q_low = query.lower().strip()
            filtered = (
                [
                    it
                    for it in items
                    if q_low in it.label.lower() or q_low in it.detail.lower()
                ]
                if q_low
                else items
            )
            if filtered:
                cursor = max(0, min(cursor, len(filtered) - 1))
            else:
                cursor = 0

            width = min(88, max(52, terminal_width() - 6))
            inner_w = width - 4
            lines: list[str] = []
            top_title = f" {title} ({len(selected)} selected) "[: inner_w - 2]
            bar_len = max(2, width - len(top_title) - 4)
            lines.append(f"{cyan}╭──{bold}{top_title}{rst}{cyan}{'─' * bar_len}╮{rst}")
            if subtitle:
                lines.append(
                    f"{cyan}│{rst} {dim}{subtitle[:inner_w]:<{inner_w}}{rst} {cyan}│{rst}"
                )
            q_disp = query if query else "type to filter..."
            q_style = bold if query else dim
            search_txt = f"/ {q_disp}"[:inner_w]
            lines.append(
                f"{cyan}│{rst} {yellow}{q_style}{search_txt:<{inner_w}}{rst} {cyan}│{rst}"
            )
            lines.append(f"{cyan}├{'─' * (width - 2)}┤{rst}")

            if not filtered:
                lines.append(
                    f"{cyan}│{rst} {dim}{'(no matches)':<{inner_w}}{rst} {cyan}│{rst}"
                )
            else:
                half = max_visible // 2
                start = max(0, min(cursor - half, max(0, len(filtered) - max_visible)))
                end = min(len(filtered), start + max_visible)
                for idx in range(start, end):
                    it = filtered[idx]
                    is_sel = idx == cursor
                    checked = it.value in selected
                    box = "[✓]" if checked else "[ ]"
                    prefix = "❯" if is_sel else " "
                    left = f"{prefix} {box} {it.label}"
                    rem = inner_w - len(left)
                    if it.detail and rem > 6:
                        row = f"{left} — {it.detail[: rem - 3]}"
                    else:
                        row = left[:inner_w]
                    padded = f"{row:<{inner_w}}"
                    if is_sel:
                        lines.append(
                            f"{cyan}│{rst} {green}{rev}{padded}{rst} {cyan}│{rst}"
                        )
                    elif checked:
                        lines.append(f"{cyan}│{rst} {green}{padded}{rst} {cyan}│{rst}")
                    else:
                        lines.append(f"{cyan}│{rst} {padded} {cyan}│{rst}")

            hint = "↑/↓ move • SPACE/TAB check • Enter confirm • Esc cancel"[:inner_w]
            lines.append(f"{cyan}├{'─' * (width - 2)}┤{rst}")
            lines.append(f"{cyan}│{rst} {dim}{hint:<{inner_w}}{rst} {cyan}│{rst}")
            lines.append(f"{cyan}╰{'─' * (width - 2)}╯{rst}")

            _erase_rendered_lines(out, rendered_lines)
            out.write("\n".join(lines) + "\n")
            out.flush()
            rendered_lines = len(lines)

            key = _read_raw_keypress()
            if key == "CTRL_Z":
                _erase_rendered_lines(out, rendered_lines)
                raise HarnessQuitRequested()
            if key in ("ESC", "CTRL_C"):
                _erase_rendered_lines(out, rendered_lines)
                return None
            if key == "UP" and filtered:
                cursor = (cursor - 1) % len(filtered)
            elif key == "DOWN" and filtered:
                cursor = (cursor + 1) % len(filtered)
            elif key in (" ", "TAB") and filtered:
                toggled_any = True
                val = filtered[cursor].value
                if val in selected:
                    selected.remove(val)
                else:
                    selected.add(val)
            elif key == "BACKSPACE":
                if query:
                    query = query[:-1]
                    cursor = 0
            elif key == "ENTER":
                _erase_rendered_lines(out, rendered_lines)
                if initially_empty and not toggled_any and not selected and filtered:
                    return [filtered[cursor].value]
                return [it.value for it in items if it.value in selected]
            elif len(key) == 1 and key.isprintable():
                query += key
                cursor = 0
    finally:
        raw_ctx.__exit__(None, None, None)
        out.write("\033[?25h")
        out.flush()


# ---------------------------------------------------------------------------
# 2. Scientific Cartoon Mascot & Live Async Terminal Animations
# ---------------------------------------------------------------------------

_WELCOME_MASCOT_FRAMES: tuple[tuple[str, str, str, str, str], ...] = (
    (
        "  ╭───────────╮    ",
        "  │  · ∘ ⚛ ·  │    ",
        "  │  (=◕‿◕=)  │ ⚗  ",
        "  │  ╭─∪─∪─╮  │    ",
        "  ╰──┴─────┴──╯    ",
    ),
    (
        "  ╭───────────╮    ",
        "  │  ∘ ○ ⚛ ·  │ °  ",
        "  │  (=◕‿◕=)ノ│ ⚗  ",
        "  │  ╭─∪─╮ │  │    ",
        "  ╰──┴───┴─┴──╯    ",
    ),
    (
        "  ╭───────────╮  • ",
        "  │  · ⚛ ○ ∘  │ °  ",
        "  │  (=◕▿◕=)ノ│ ⚗  ",
        "  │  ╭─∪─╮ │  │    ",
        "  ╰──┴───┴─┴──╯    ",
    ),
    (
        "  ╭───────────╮ ✦  ",
        "  │  · ∘ ⚛ ○  │    ",
        "  │  (=◕‿-=)ノ│ ⚗° ",
        "  │  ╭─∪─╮ │  │    ",
        "  ╰──┴───┴─┴──╯    ",
    ),
    (
        "  ╭───────────╮    ",
        "  │  ✦ ∘ ⚛ ✦  │    ",
        "  │  (=◕‿◕=)  │ ⚗• ",
        "  │  ╭─∪─∪─╮  │    ",
        "  ╰──┴─────┴──╯    ",
    ),
)

_CARTOON_LOOPS: dict[str, tuple[str, ...]] = {
    "thinking": (
        "(=◕‿◕=) ⚛ ·∘○◎●·",
        "(=◕‿◕=) ⚛ ··∘○◎●",
        "(=◔‿◔=) ⚛ ●··∘○◎",
        "(=◕▿◕=) ⚛ ◎●··∘○",
        "(=◕‿◕=) ⚛ ○◎●··∘",
        "(=-‿-=) ⚛ ∘○◎●··",
    ),
    "tool": (
        "(=•̀ᴗ•́=)و ⚗[•°o.]",
        "(=•̀ᴗ•́=)✧ ⚗[°o.O]",
        "(=•̀▿•́=)و ⚗[o.O°]",
        "(=•̀ᴗ•́=)° ⚗[.O°•]",
    ),
    "council": (
        "(=◕▿◕=) 🔬⇄🧠⇄⚡",
        "(=⊙‿⊙=) 🔬⇒🧠⇒⚡",
        "(=◕‿◕=) ✦🔬⇄🧠✦",
        "(=◔▿◔=) 🔬⇐🧠⇐⚡",
    ),
    "job_wait": (
        "(= -_-) z.. [▪▫▫]",
        "(= -_-) zZ. [▫▪▫]",
        "(= -_-) zZZ [▫▫▪]",
        "(= u_u) .zZ [▫▪▫]",
        "(= -_-) ..z [▪▫▫]",
    ),
}


def format_welcome_banner_text(
    *,
    version: str,
    master_label: str,
    effort: str,
    peers_summary: str,
    pkg_summary: str = "off",
    warning: str | None = None,
    show_tuning_guide: bool = True,
    use_color: bool = True,
) -> str:
    """Build FermiLink's welcome banner + 3-switch Quick Research Tuning card as ANSI text."""
    cyan = "\033[1;36m" if use_color else ""
    mag = "\033[35m" if use_color else ""
    green = "\033[32m" if use_color else ""
    yellow = "\033[33m" if use_color else ""
    dim = "\033[2m" if use_color else ""
    warn_c = "\033[33m" if use_color else ""
    rst = "\033[0m" if use_color else ""

    info_lines = (
        f"{cyan}FermiLink{rst} v{version} — Minimal Scientific Agent Harness",
        f"{dim}master :{rst} {green}{master_label}{rst} {dim}[{effort}]{rst}",
        f"{dim}peers  :{rst} {peers_summary}   {dim}pkg:{rst} {pkg_summary}",
        f"{dim}switch :{rst} /model (Ctrl+L) • /peers • /coexplore • /pkg • /reasoning (Shift+Tab)",
        f"{dim}input  :{rst} @file/plot.png • !shell • /local • /help • /quit (Ctrl+D)",
    )
    mascot = _WELCOME_MASCOT_FRAMES[-1]
    lines = [f"{mag}{mascot[i]}{rst}{info_lines[i]}" for i in range(5)]

    if show_tuning_guide:
        pkg_hint = f" {yellow}(currently off){rst}" if pkg_summary == "off" else ""
        peer_hint = f" {yellow}(run /peers first){rst}" if peers_summary == "off" else ""
        lines.extend(
            (
                f"  {dim}┌─{rst} {cyan}Quick Research Tuning{rst} {dim}(3 switches for peak scientific accuracy) ──────────────────┐{rst}",
                f"  {dim}│{rst} 1. Ground packages : {green}/pkg pyscf maxwelllink{rst}  {dim}(probes Conda/venv source + docs){rst}{pkg_hint}",
                f"  {dim}│{rst} 2. Co-derive/audit : {green}/coexplore <goal>{rst} • {green}/council --audit <check>{rst} {dim}(2 model families){rst}{peer_hint}",
                f"  {dim}│{rst} 3. Model & effort  : {green}/reasoning high{rst} {dim}(derivations){rst} • {green}/local{rst} {dim}(auto local LLM){rst} • {green}/model{rst}",
                f"  {dim}└────────────────────────────────────────────────────────────────────────────────────┘{rst}",
            )
        )
    if warning:
        lines.append(f"  {warn_c}⚠ {warning}{rst}")
    return "\n".join(lines)


def render_welcome_banner(
    *,
    version: str,
    master_label: str,
    effort: str,
    peers_summary: str,
    pkg_summary: str = "off",
    warning: str | None = None,
    show_tuning_guide: bool = True,
    animate: bool = True,
    use_color: bool = True,
) -> None:
    """Render FermiLink's quantum-lab mascot, session info, and explicit research tuning guide."""
    cyan = "\033[1;36m" if use_color else ""
    mag = "\033[35m" if use_color else ""
    green = "\033[32m" if use_color else ""
    dim = "\033[2m" if use_color else ""
    rst = "\033[0m" if use_color else ""

    info_lines = (
        f"{cyan}FermiLink{rst} v{version} — Minimal Scientific Agent Harness",
        f"{dim}master :{rst} {green}{master_label}{rst} {dim}[{effort}]{rst}",
        f"{dim}peers  :{rst} {peers_summary}   {dim}pkg:{rst} {pkg_summary}",
        f"{dim}switch :{rst} /model (Ctrl+L) • /peers • /coexplore • /pkg • /reasoning (Shift+Tab)",
        f"{dim}input  :{rst} @file/plot.png • !shell • /local • /help • /quit (Ctrl+D)",
    )

    should_anim = animate and use_color and is_real_tty()
    frames = _WELCOME_MASCOT_FRAMES if should_anim else (_WELCOME_MASCOT_FRAMES[-1],)
    out = sys.stdout

    for f_idx, mascot in enumerate(frames):
        if f_idx > 0:
            out.write("\033[5A\r")
        for row_idx in range(5):
            art = f"{mag}{mascot[row_idx]}{rst}"
            out.write(f"\r\033[2K{art}{info_lines[row_idx]}\n")
        out.flush()
        if should_anim and f_idx < len(frames) - 1:
            time.sleep(0.065)

    full_lines = format_welcome_banner_text(
        version=version,
        master_label=master_label,
        effort=effort,
        peers_summary=peers_summary,
        pkg_summary=pkg_summary,
        warning=warning,
        show_tuning_guide=show_tuning_guide,
        use_color=use_color,
    ).splitlines()
    for extra_line in full_lines[5:]:
        out.write(f"{extra_line}\n")
    out.write("\n")
    out.flush()


class FermiCartoonAnimator:
    """Background 10-fps async cartoon status animator during thinking, tools, council & job_wait."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        use_color: bool | None = None,
        out: Any = None,
    ) -> None:
        self.enabled = enabled
        self.use_color = use_ansi_colors() if use_color is None else use_color
        self.out = out or sys.stdout
        self._mode = "thinking"
        self._label = "Thinking..."
        self._paused = False
        self._running = False
        self._visible = False
        self._started_at = 0.0
        self._frame_idx = 0
        self._task: asyncio.Task[None] | None = None

    def set_state(self, mode: str, label: str) -> None:
        if mode in _CARTOON_LOOPS:
            self._mode = mode
        self._label = " ".join(label.split())
        self._paused = False

    def pause_and_clear(self) -> None:
        """Immediately erase transient cartoon line before printing streamed tokens/output."""
        self._paused = True
        if self._visible:
            if self.use_color:
                self.out.write("\r\033[2K")
                self.out.flush()
            self._visible = False

    def resume(self, mode: str | None = None, label: str | None = None) -> None:
        if mode and mode in _CARTOON_LOOPS:
            self._mode = mode
        if label is not None:
            self._label = " ".join(label.split())
        self._paused = False

    def start(self, mode: str = "thinking", label: str = "Thinking...") -> None:
        self.set_state(mode, label)
        self._started_at = time.monotonic()
        self._frame_idx = 0
        if not (self.enabled and self.use_color and is_real_tty()):
            return
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self.pause_and_clear()

    async def _loop(self) -> None:
        cyan = "\033[36m"
        mag = "\033[35m"
        yel = "\033[33m"
        dim = "\033[2m"
        rst = "\033[0m"

        while self._running:
            if not self._paused:
                frames = _CARTOON_LOOPS.get(self._mode, _CARTOON_LOOPS["thinking"])
                cartoon = frames[self._frame_idx % len(frames)]
                self._frame_idx += 1
                elapsed = time.monotonic() - self._started_at
                accent = (
                    yel
                    if self._mode == "job_wait"
                    else (cyan if self._mode == "council" else mag)
                )
                width = terminal_width()
                max_lbl = max(18, width - len(cartoon) - 16)
                lbl = self._label[:max_lbl]
                line = f"{accent}{cartoon}{rst}  {dim}{lbl} • {elapsed:.1f}s{rst}"
                self.out.write(f"\r\033[2K{line}")
                self.out.flush()
                self._visible = True
            # Slower breathing cadence during zero-token job_wait sleep
            delay = 0.35 if self._mode == "job_wait" else 0.11
            await asyncio.sleep(delay)
