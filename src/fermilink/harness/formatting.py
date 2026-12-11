"""ANSI styling for grayscale `/compact` summaries, thinking gutters, Markdown, and code blocks."""

from __future__ import annotations

import re
from typing import Any

# 256-color ANSI palette designed for high readability on dark & modern terminals
_RST = "\033[0m"
_THINK_STYLE = "\033[3;38;5;243m"  # True muted slate-gray + italic
_THINK_GUTTER = "\033[38;5;239m  ┆ \033[0m"

_GRAY_BORDER = "\033[38;5;240m"
_GRAY_HEADER = "\033[1;38;5;250m"
_GRAY_TEXT = "\033[38;5;244m"
_GRAY_BULLET = "\033[38;5;242m"

_HEADING_1 = "\033[1;4;38;5;117m"
_HEADING_2 = "\033[1;38;5;81m"
_HEADING_3 = "\033[1;38;5;110m"
_BOLD = "\033[1;97m"
_ITALIC = "\033[3m"
_INLINE_CODE = "\033[38;5;222m\033[48;5;236m"
_BULLET_ACCENT = "\033[1;38;5;75m"
_QUOTE_STYLE = "\033[3;38;5;246m"

_CODE_FRAME = "\033[38;5;67m"
_CODE_BASE = "\033[38;5;252m"
_SYN_KW = "\033[38;5;176m"
_SYN_STR = "\033[38;5;114m"
_SYN_COMMENT = "\033[3;38;5;242m"
_SYN_NUM = "\033[38;5;215m"
_SYN_DEF = "\033[1;38;5;117m"

_KEYWORDS_RE = re.compile(
    r"\b("
    r"def|class|return|import|from|as|if|elif|else|for|while|break|continue|"
    r"try|except|finally|with|async|await|yield|lambda|pass|raise|in|not|and|or|"
    r"True|False|None|const|let|var|function|export|struct|enum|impl|fn|pub|use|"
    r"int|float|double|void|auto|bool|char|std|pragma|omp|MPI_Init|MPI_Finalize|"
    r"SBATCH|module|load|mpirun|srun|sbatch"
    r")\b"
)
_TOKEN_SCANNER_RE = re.compile(
    r"(?P<comment>#[^\n]*|//[^\n]*)"
    r"|(?P<string>\"\"\"[\s\S]*?\"\"\"|'''[\s\S]*?'''|\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')"
    r"|(?P<func>(?<=\bdef\s)[A-Za-z_][A-Za-z0-9_]*|(?<=\bclass\s)[A-Za-z_][A-Za-z0-9_]*)"
    r"|(?P<number>\b[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?\b)"
)

_INLINE_MD_RE = re.compile(
    r"(?P<code>`[^`\n]+`)"
    r"|(?P<bold>\*\*[^*\n]+\*\*)"
    r"|(?P<link>\[([^\]]+)\]\((https?://[^)\s]+)\))"
)


def highlight_code_line(line: str, *, use_color: bool = True) -> str:
    """Apply lightweight, zero-dependency scientific syntax highlighting to one code line."""
    if not use_color or not line:
        return line

    out: list[str] = [_CODE_BASE]
    cursor = 0
    for match in _TOKEN_SCANNER_RE.finditer(line):
        start, end = match.span()
        if start > cursor:
            segment = line[cursor:start]
            out.append(_KEYWORDS_RE.sub(f"{_SYN_KW}\\1{_CODE_BASE}", segment))
        token = match.group(0)
        kind = match.lastgroup
        if kind == "comment":
            out.append(f"{_SYN_COMMENT}{token}{_CODE_BASE}")
        elif kind == "string":
            out.append(f"{_SYN_STR}{token}{_CODE_BASE}")
        elif kind == "func":
            out.append(f"{_SYN_DEF}{token}{_CODE_BASE}")
        elif kind == "number":
            out.append(f"{_SYN_NUM}{token}{_CODE_BASE}")
        else:
            out.append(token)
        cursor = end

    if cursor < len(line):
        tail = line[cursor:]
        out.append(_KEYWORDS_RE.sub(f"{_SYN_KW}\\1{_CODE_BASE}", tail))

    out.append(_RST)
    return "".join(out)


def format_markdown_prose_line(line: str, *, use_color: bool = True) -> str:
    """Format headings, bullets, blockquotes, bold, links, and inline code in a single line."""
    if not use_color:
        return line

    stripped = line.lstrip()
    indent = line[: len(line) - len(stripped)]

    if stripped.startswith("### "):
        return f"{indent}{_HEADING_3}▸ {stripped[4:]}{_RST}"
    if stripped.startswith("## "):
        return f"{indent}{_HEADING_2}◆ {stripped[3:]}{_RST}"
    if stripped.startswith("# "):
        return f"{indent}{_HEADING_1}{stripped[2:]}{_RST}"
    if stripped.startswith("> "):
        return f"{indent}{_GRAY_BORDER}▎{_RST} {_QUOTE_STYLE}{stripped[2:]}{_RST}"

    prefix = indent
    body = stripped
    bullet_match = re.match(r"^([-*•]|\d+\.)\s+(.*)$", stripped)
    if bullet_match:
        marker, body = bullet_match.group(1), bullet_match.group(2)
        if marker in {"-", "*", "•"}:
            prefix = f"{indent}{_BULLET_ACCENT}•{_RST} "
        else:
            prefix = f"{indent}{_BULLET_ACCENT}{marker}{_RST} "

    def _replace_inline(m: re.Match[str]) -> str:
        if m.group("code"):
            inner = m.group("code")[1:-1]
            return f"{_INLINE_CODE} {inner} {_RST}"
        if m.group("bold"):
            inner = m.group("bold")[2:-2]
            return f"{_BOLD}{inner}{_RST}"
        if m.group("link"):
            label = m.group(4)
            url = m.group(5)
            return f"\033[38;5;117m{label}{_RST} \033[4;38;5;244m{url}{_RST}"
        return m.group(0)

    styled_body = _INLINE_MD_RE.sub(_replace_inline, body)
    return f"{prefix}{styled_body}"


def render_grayscale_compact_card(
    summary_markdown: str,
    *,
    use_color: bool = True,
    width: int = 86,
) -> str:
    """Render `/compact` output in a restful, easy-to-scan grayscale card."""
    clean_lines = summary_markdown.strip().splitlines()
    if not use_color:
        return "── Compacted Scientific Context ──\n" + "\n".join(clean_lines)

    bar_w = max(40, min(88, width - 6))
    title = " Compacted Scientific State "
    rem_bar = max(4, bar_w - len(title) - 3)
    rendered: list[str] = [
        f"{_GRAY_BORDER}╭──{_GRAY_HEADER}{title}{_RST}{_GRAY_BORDER}{'─' * rem_bar}{_RST}"
    ]

    for raw in clean_lines:
        s = raw.strip()
        if not s:
            rendered.append(f"{_GRAY_BORDER}│{_RST}")
            continue
        if s.startswith("#"):
            heading_txt = s.lstrip("#").strip()
            rendered.append(f"{_GRAY_BORDER}│{_RST} {_GRAY_HEADER}{heading_txt}{_RST}")
        elif s.startswith(("- ", "* ")):
            item_txt = s[2:].strip()
            # Keep inline backticks subtly brighter silver inside grayscale card
            item_txt = re.sub(
                r"`([^`]+)`",
                f"\033[38;5;251m\\1{_GRAY_TEXT}",
                item_txt,
            )
            rendered.append(
                f"{_GRAY_BORDER}│{_RST}   {_GRAY_BULLET}·{_RST} {_GRAY_TEXT}{item_txt}{_RST}"
            )
        else:
            txt = re.sub(
                r"`([^`]+)`",
                f"\033[38;5;251m\\1{_GRAY_TEXT}",
                s,
            )
            rendered.append(f"{_GRAY_BORDER}│{_RST} {_GRAY_TEXT}{txt}{_RST}")

    rendered.append(f"{_GRAY_BORDER}╰{'─' * (bar_w - 1)}{_RST}")
    return "\n".join(rendered)


class StreamingMarkdownStyler:
    """Line-buffered streaming renderer separating thinking (gray italic), prose, and code blocks."""

    def __init__(self, out: Any, *, use_color: bool = True) -> None:
        self.out = out
        self.use_color = use_color
        self._thinking_active = False
        self._thinking_at_line_start = True
        self._printed_thought_icon = False
        self._text_buf = ""
        self._in_code_fence = False
        self._code_lang = ""

    def write_thinking_delta(self, chunk: str) -> None:
        if not chunk:
            return
        self.flush_text()
        self._thinking_active = True
        if not self.use_color:
            if self._thinking_at_line_start:
                self.out.write("  | ")
                self._thinking_at_line_start = False
            self.out.write(chunk.replace("\n", "\n  | "))
            if chunk.endswith("\n"):
                self._thinking_at_line_start = True
            self.out.flush()
            return

        parts = chunk.split("\n")
        for idx, part in enumerate(parts):
            if part:
                if self._thinking_at_line_start:
                    icon = "" if self._printed_thought_icon else "💭 "
                    self.out.write(f"{_THINK_GUTTER}{_THINK_STYLE}{icon}")
                    self._printed_thought_icon = True
                    self._thinking_at_line_start = False
                self.out.write(f"{_THINK_STYLE}{part}{_RST}")
            if idx < len(parts) - 1:
                self.out.write("\n")
                self._thinking_at_line_start = True
        self.out.flush()

    def close_thinking(self) -> None:
        if self._thinking_active:
            if not self._thinking_at_line_start:
                self.out.write(f"{_RST}\n")
            self._thinking_active = False
            self._thinking_at_line_start = True
            self._printed_thought_icon = False
            self.out.flush()

    def write_text_delta(self, chunk: str) -> None:
        if not chunk:
            return
        self.close_thinking()
        if not self.use_color:
            self.out.write(chunk)
            self.out.flush()
            return

        self._text_buf += chunk
        while "\n" in self._text_buf:
            line, self._text_buf = self._text_buf.split("\n", 1)
            self._emit_formatted_line(line)
        self.out.flush()

    def _emit_formatted_line(self, line: str) -> None:
        fence_match = re.match(r"^\s*```([A-Za-z0-9_+-]*)\s*$", line)
        if fence_match:
            if not self._in_code_fence:
                self._in_code_fence = True
                self._code_lang = fence_match.group(1) or "code"
                hdr = f" {self._code_lang} "
                self.out.write(
                    f"  {_CODE_FRAME}╭─{hdr}{'─' * max(8, 46 - len(hdr))}{_RST}\n"
                )
            else:
                self._in_code_fence = False
                self._code_lang = ""
                self.out.write(f"  {_CODE_FRAME}╰{'─' * 48}{_RST}\n")
            return

        if self._in_code_fence:
            highlighted = highlight_code_line(line, use_color=self.use_color)
            self.out.write(f"  {_CODE_FRAME}│{_RST} {highlighted}\n")
            return

        self.out.write(
            format_markdown_prose_line(line, use_color=self.use_color) + "\n"
        )

    def flush_text(self) -> None:
        if self._text_buf:
            rem = self._text_buf
            self._text_buf = ""
            self._emit_formatted_line(rem)
        if self._in_code_fence:
            self._in_code_fence = False
            self._code_lang = ""
            if self.use_color:
                self.out.write(f"  {_CODE_FRAME}╰{'─' * 48}{_RST}\n")
        self.out.flush()

    def finish(self) -> None:
        self.close_thinking()
        self.flush_text()
