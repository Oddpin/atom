"""Terminal-safe text, cell widths, and path formatting."""

import functools
import os
import re
import textwrap
import unicodedata
from pathlib import Path


def _compact(value: str, limit: int = 360) -> str:
    normalized = " ".join(_terminal_text(value).strip().split())
    return normalized if _cell_width(normalized) <= limit else _take_cells(normalized, limit - 1) + "…"


_TERMINAL_ESCAPE_RE = re.compile(
    r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x9c|\x1b\\)?"      # OSC (titles, hyperlinks)
    r"|(?:\x1b[PX^_]|[\x90\x98\x9e\x9f])[^\x1b\x9c]*(?:\x9c|\x1b\\)?"  # DCS / SOS / PM / APC
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]?"                       # CSI (colors, cursor moves)
    r"|\x1b[ -/]*[0-~]?"                                         # other two-byte escapes
)
_JOINERS = "\u200c\u200d"   # ZWNJ / ZWJ: needed by emoji sequences and Indic scripts


def _terminal_text(value: str) -> str:
    value = _TERMINAL_ESCAPE_RE.sub("", value)
    return "".join(char for char in value if char.isprintable() or char in "\n\t" + _JOINERS)


_ZERO_CELL_CATEGORIES = frozenset({"Mn", "Me", "Cf", "Cc", "Cs", "Zl", "Zp"})


@functools.lru_cache(maxsize=4096)
def _char_cells(char: str) -> int:
    """Cells one code point occupies on its own: 0, 1 or 2."""
    if unicodedata.category(char) in _ZERO_CELL_CATEGORIES or 0x1160 <= ord(char) <= 0x11FF:
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


def _is_regional_indicator(char: str) -> bool:
    return "\U0001F1E6" <= char <= "\U0001F1FF"


def _cell_clusters(text: str):
    """Yield (cluster, cells): a base character plus whatever renders in its cells."""
    cluster, cells = "", 0
    for char in text:
        width = _char_cells(char)
        if cluster:
            joins = (
                (width == 0 and unicodedata.category(char) != "Cc")
                or (cluster[-1] == "\u200d" and cells > 0)
                or "\U0001F3FB" <= char <= "\U0001F3FF"
                or (len(cluster) == 1 and _is_regional_indicator(cluster)
                    and _is_regional_indicator(char))
            )
            if joins:
                if (char == "\ufe0f" and cells == 1) or _is_regional_indicator(char):
                    cells = 2   # emoji presentation / flag renders double width
                cluster += char
                continue
            yield cluster, cells
        cluster, cells = char, width
    if cluster:
        yield cluster, cells


def _cell_width(text: str) -> int:
    """Visible width of plain text in terminal cells (ANSI codes not handled)."""
    return sum(cells for _, cells in _cell_clusters(text))


def _take_cells(text: str, cells: int) -> str:
    """Longest prefix of `text` that fits in `cells` cells, never splitting a cluster."""
    used, end = 0, 0
    for cluster, width in _cell_clusters(text):
        if used + width > cells:
            break
        used += width
        end += len(cluster)
    return text[:end]


def _take_tail_cells(text: str, cells: int) -> str:
    """Longest suffix of `text` that fits in `cells` cells, never splitting a cluster."""
    if cells <= 0:
        return ""
    used, start = 0, len(text)
    for cluster, width in reversed(list(_cell_clusters(text))):
        if used + width > cells:
            break
        used += width
        start -= len(cluster)
    return text[start:]


def _ljust(text: str, width: int) -> str:
    """str.ljust measured in terminal cells."""
    return text + " " * max(0, width - _cell_width(text))


def _chunk_cells(text: str, width: int) -> list[str]:
    """Hard-wrap `text` into pieces of at most `width` cells, never splitting a cluster."""
    chunks, current, used = [], "", 0
    for cluster, cells in _cell_clusters(text):
        if current and used + cells > width:
            chunks.append(current)
            current, used = "", 0
        current += cluster
        used += cells
    if current:
        chunks.append(current)
    return chunks


class _CellWrapper(textwrap.TextWrapper):
    """textwrap.TextWrapper that measures lines in terminal cells instead of characters."""

    def _wrap_chunks(self, chunks):
        lines = []
        if self.width <= 0:
            raise ValueError("invalid width %r (must be > 0)" % self.width)
        chunks.reverse()
        while chunks:
            cur_line, cur_len = [], 0
            indent = self.subsequent_indent if lines else self.initial_indent
            width = self.width - _cell_width(indent)
            if self.drop_whitespace and chunks[-1].strip() == "" and lines:
                del chunks[-1]
            while chunks:
                size = _cell_width(chunks[-1])
                if cur_len + size > width:
                    break
                cur_line.append(chunks.pop())
                cur_len += size
            if chunks and _cell_width(chunks[-1]) > width:
                self._handle_long_word(chunks, cur_line, cur_len, width)
                cur_len = sum(map(_cell_width, cur_line))
            if self.drop_whitespace and cur_line and cur_line[-1].strip() == "":
                cur_len -= _cell_width(cur_line[-1])
                del cur_line[-1]
            if cur_line:
                lines.append(indent + "".join(cur_line))
        return lines

    def _handle_long_word(self, reversed_chunks, cur_line, cur_len, width):
        space_left = 1 if width < 1 else width - cur_len
        if self.break_long_words:
            chunk = reversed_chunks[-1]
            head = _take_cells(chunk, space_left)
            if not head and not cur_line:   # a wide cluster wider than the line: still make progress
                head = next(_cell_clusters(chunk))[0]
            end = len(head)
            if self.break_on_hyphens and end < len(chunk):
                hyphen = chunk.rfind("-", 0, end)
                if hyphen > 0 and any(c != "-" for c in chunk[:hyphen]):
                    end = hyphen + 1
            cur_line.append(chunk[:end])
            reversed_chunks[-1] = chunk[end:]
        elif not cur_line:
            cur_line.append(reversed_chunks.pop())


def _wrap_cells(text: str, width: int, **options) -> list[str]:
    """textwrap.wrap with `width` and indents measured in terminal cells."""
    return _CellWrapper(width=width, **options).wrap(text)


def _shorten_home(path: Path) -> str:
    text = str(path)
    home = str(Path.home())
    if text == home:
        return "~"
    if text.startswith(home + os.sep):
        return "~" + text[len(home):]
    return text
