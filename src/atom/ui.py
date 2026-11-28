"""Interactive terminal interface for Atom."""

from __future__ import annotations

import asyncio
import atexit
import difflib
import functools
import math
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
from datetime import date, timedelta
from pathlib import Path

try:  # Line editing + history for input(); absent on some platforms.
    import readline  # noqa: F401

    _HAS_READLINE = True
except ImportError:  # pragma: no cover
    _HAS_READLINE = False

try:  # Rich prompt: bracketed paste, multi-line editing. Falls back to input().
    from prompt_toolkit import PromptSession
    from prompt_toolkit.application import get_app
    from prompt_toolkit.filters import Condition, is_done
    from prompt_toolkit.formatted_text import ANSI
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.layout import ConditionalContainer, Float, FloatContainer, HSplit, VSplit, Window
    from prompt_toolkit.layout.containers import WindowAlign
    from prompt_toolkit.layout.controls import FormattedTextControl, UIContent
    from prompt_toolkit.mouse_events import MouseEventType
    from prompt_toolkit.output import ColorDepth
    from prompt_toolkit.utils import get_cwidth

    _HAS_PTK = True
except ImportError:  # pragma: no cover
    _HAS_PTK = False

from .text import (
    _cell_clusters, _cell_width, _chunk_cells, _compact, _ljust, _shorten_home,
    _take_cells, _take_tail_cells, _terminal_text, _wrap_cells,
)
from .chats import _ChatStore
from .progress import Line, ProgressTracker, Update


def _user_facing_answer(verified: bool, answer: str) -> str:
    return _terminal_text(answer)  # never replace the model's real text


# --------------------------------------------------------------------------- #
# Presentation helpers
# --------------------------------------------------------------------------- #

_ANSI_SEQ = re.compile(r"(\033\[[0-9;?]*[A-Za-z])")
# Pastes bigger than this collapse into a `[Pasted text #N · X words]` chip.
_PASTE_MAX_WORDS = 30
_PASTE_MAX_LINES = 3
_PASTE_CONTROL_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"              # CSI sequences (colours, cursor moves)
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"    # OSC sequences (titles, links)
    r"|\x1b[@-Z\\-_]"                        # other two-byte escapes
    r"|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]"     # stray control characters
)
_PASTE_CHIP_RE = re.compile(r"\[Pasted text #(\d+) · [\d,]+ words?(?: · \d+ lines?)?\]")
_PASTES: dict[int, str] = {}
_KEYS = (("enter", "submit or select suggestion"), ("shift+enter", "insert a newline"),
         ("alt+enter", "insert a newline"), ("↑ / ↓", "browse slash suggestions"),
         ("alt/ctrl+backspace", "delete previous word"), ("ctrl+u", "clear draft"),
         ("ctrl+z", "undo edit"), ("ctrl+a / ctrl+e", "start / end of line"),
         ("↑", "recall last prompt"), ("← / <", "open Chats"),
         ("tab", "complete one match"),
         ("F1", "open Keybinds"), ("/", "open slash suggestions"),
         ("ctrl+c", "open stop / quit options"))
_COMMANDS = (
    ("/new", "start a new chat"),
    ("/chats", "open a saved chat"),
    ("/rename", "rename the current chat"),
    ("/delete", "delete the current chat"),
    ("/model", "provider and model in use"),
    ("/permissions", "choose an access mode"),
    ("/clear", "clear the terminal view"),
    ("/stop", "stop all running tasks"),
)
_PERMISSION_MODES = (
    ("Ask for approval", "Review edits and commands before they run"),
    ("Full access", "Allow files, commands and network access"),
    ("Read only", "Inspect files without making changes"),
)
_PLACEHOLDER = "What now, human?"

def _clean_paste(text: str) -> str:
    """Silently sanitise pasted text; newlines, tabs and indentation are kept."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _PASTE_CONTROL_RE.sub("", text)


def _expand_pastes(text: str) -> str:
    """Swap `[Pasted text #N +X lines]` chips back to the real pasted content."""
    return _PASTE_CHIP_RE.sub(lambda m: _PASTES.get(int(m.group(1)), m.group(0)), text)


if _HAS_PTK:
    try:  # Register keyboard sequences missing from prompt_toolkit's parser.
        from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES

        ANSI_SEQUENCES["\x1b[27u"] = Keys.Escape   # Escape in kitty keyboard mode
        ANSI_SEQUENCES["\x1b[P"] = Keys.F1        # F1 in kitty keyboard mode
        for suffix in "QRS":
            ANSI_SEQUENCES[f"\x1b[{suffix}"] = Keys.Ignore
        # Kitty can encode function keys and their modifiers as CSI-u.
        for number in range(57364, 57399):
            ANSI_SEQUENCES[f"\x1b[{number}u"] = Keys.F1 if number == 57364 else Keys.Ignore
            for modifier in range(2, 9):
                ANSI_SEQUENCES[f"\x1b[{number};{modifier}u"] = Keys.Ignore
        for modifier in range(2, 9):
            for suffix in "PQRS":
                ANSI_SEQUENCES[f"\x1b[1;{modifier}{suffix}"] = Keys.Ignore
            for number in (15, 17, 18, 19, 20, 21, 23, 24):
                ANSI_SEQUENCES[f"\x1b[{number};{modifier}~"] = Keys.Ignore
        ANSI_SEQUENCES["\x1b[13;3u"] = Keys.F18   # Alt+Enter in kitty keyboard mode
        for letter in "abcdefghijklmnopqrstuvwxyz":
            ANSI_SEQUENCES[f"\x1b[{ord(letter)};5u"] = Keys(f"c-{letter}")

        ANSI_SEQUENCES["\x1b[13;2u"] = Keys.F20      # kitty / foot / wezterm / ghostty
        ANSI_SEQUENCES["\x1b[27;2;13~"] = Keys.F20   # xterm modifyOtherKeys
        ANSI_SEQUENCES["\x1b[127;5u"] = Keys.F19    # Ctrl+Backspace, CSI-u
        ANSI_SEQUENCES["\x1b[27;5;127~"] = Keys.F19 # Ctrl+Backspace, modifyOtherKeys
        ANSI_SEQUENCES["\x1b[127;3u"] = Keys.F19    # Alt+Backspace, CSI-u
        ANSI_SEQUENCES["\x1b[27;3;127~"] = Keys.F19 # Alt+Backspace, modifyOtherKeys
    except Exception:  # pragma: no cover
        pass


def _flush_stdin() -> None:
    """Drop anything typed/pasted while the agent was busy, so it can't leak into the prompt."""
    try:
        import termios

        termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except Exception:  # pragma: no cover - not a tty / unsupported platform
        pass


if _HAS_PTK:
    from bisect import bisect_right

    from prompt_toolkit.layout.processors import Processor, Transformation
    from prompt_toolkit.utils import get_cwidth

    _WRAP_TOKEN_RE = re.compile(r"\[Pasted text #\d+ [^\]\n]*\]|\s+|\S+")

    class _WordWrap(Processor):
        """Soft-wrap on word boundaries instead of mid-word.

        prompt_toolkit only wraps by character. Before a word that would straddle the
        right edge, this inserts padding so the whole word starts on the next row. The
        buffer text is untouched; cursor movement is remapped around the padding.
        """

        def __init__(self, prompt_width: int = 2) -> None:
            self.prompt_width = prompt_width

        def apply_transformation(self, ti):
            avail = ti.width - self.prompt_width
            if avail < 8:
                return Transformation(ti.fragments)
            chars = [(st, ch) for st, text, *_ in ti.fragments for ch in text]
            plain = "".join(ch for _, ch in chars)
            pads: list[tuple[int, int]] = []  # (source index, padding cells)
            col = 0
            for m in _WRAP_TOKEN_RE.finditer(plain):
                tok = m.group()
                w = sum(get_cwidth(c) for c in tok)
                if tok.isspace():
                    col = (col + w) % avail if col + w >= avail else col + w
                    continue
                if 0 < col and col + w > avail and w <= avail:
                    pads.append((m.start(), avail - col))
                    col = 0
                col = (col + w) % avail if col + w >= avail else col + w
            if not pads:
                return Transformation(ti.fragments)
            out: list = []
            pad_at = dict(pads)
            for i, (st, ch) in enumerate(chars):
                if i in pad_at:
                    out.append(("", " " * pad_at[i]))
                out.append((st, ch))
            starts = [p for p, _ in pads]
            cum: list[int] = []
            run = 0
            for _, n in pads:
                run += n
                cum.append(run)

            def s2d(i: int) -> int:
                k = bisect_right(starts, i)  # a pad before char i counts for i itself
                return i + (cum[k - 1] if k else 0)

            def d2s(j: int) -> int:
                lo, hi = 0, len(chars)
                while lo < hi:  # first source index whose display position is > j
                    mid = (lo + hi) // 2
                    if s2d(mid) > j:
                        hi = mid
                    else:
                        lo = mid + 1
                return min(lo, len(chars))

            return Transformation(out, source_to_display=s2d, display_to_source=d2s)


@functools.lru_cache(maxsize=2048)
def _transcript_lines(message: str, columns: int):
    """Wrap a styled transcript row into terminal rows without losing its colors."""
    lines = [[]]
    used = 0
    for style, text in ANSI(message).__pt_formatted_text__():
        for cluster, _ in _cell_clusters(text):
            if cluster == "\t":
                cluster = " " * min(columns, 4 - used % 4)
            width = get_cwidth(cluster)
            if used and used + width > columns:
                lines.append([])
                used = 0
            lines[-1].append((style, cluster))
            used += width
    return lines


def _build_prompt_session(color: bool, truecolor: bool, *, preview_text=None, busy=None,
                          interrupt=None, saved_chats=None, open_chat=None,
                          last_chat_prompt=None, chat_title=None, delete_chat=None) -> "PromptSession":
    kb = KeyBindings()
    for number in (*range(2, 18), *range(21, 25)):
        kb.add(f"f{number}")(lambda event: None)
    kb.add(Keys.Ignore)(lambda event: None)
    shortcuts_open = False
    keybinds_open = False
    selected_command = 0
    first_command = 0
    visible_commands = 4
    permissions_open = False
    chats_open = False
    chats = []
    selected_chat = 0
    permission_mode = 0
    selected_permission = 0
    chat_notice = ""
    delete_title = None
    delete_error = ""
    exit_options = False
    transcript_top = None
    transcript_pages = 0
    transcript_wheel_rows = 0

    def matching_commands(text):
        if not re.fullmatch(r"/[a-zA-Z]*", text):
            return []
        return [(label, description) for label, description in _COMMANDS
                if label.startswith(text.lower())]

    showing_commands = Condition(
        lambda: shortcuts_open and bool(matching_commands(get_app().current_buffer.text))
    )
    showing_keybinds = Condition(lambda: keybinds_open)
    showing_permissions = Condition(lambda: permissions_open)
    showing_chats = Condition(lambda: chats_open)
    working = Condition(busy or (lambda: False))
    confirming_delete = Condition(lambda: delete_title is not None)
    showing_exit_options = Condition(lambda: exit_options)
    showing_confirmation = confirming_delete | showing_exit_options

    @kb.add("c-c", filter=~showing_confirmation, eager=True)
    def _show_exit_options(event):
        nonlocal exit_options, shortcuts_open, keybinds_open, permissions_open, chats_open
        shortcuts_open = keybinds_open = permissions_open = chats_open = False
        exit_options = True
        event.app.layout.focus(confirmation_control)

    @kb.add(Keys.Any, filter=showing_exit_options, eager=True)
    def _ignore_exit_options_input(event):
        pass

    @kb.add("escape", filter=showing_exit_options, eager=True)
    @kb.add("enter", filter=showing_exit_options, eager=True)
    def _close_exit_options(event):
        nonlocal exit_options
        exit_options = False
        event.app.layout.focus(input_control)

    @kb.add("s", filter=showing_exit_options & working, eager=True)
    def _stop_from_exit_options(event):
        interrupt()
        _close_exit_options(event)

    @kb.add("q", filter=showing_exit_options, eager=True)
    def _quit_from_exit_options(event):
        event.app.exit(exception=EOFError)

    def begin_delete(buffer):
        nonlocal delete_title, delete_error, keybinds_open
        buffer.reset()
        keybinds_open = False
        delete_title = chat_title() if chat_title is not None else None
        delete_error = "" if delete_title else "No saved chat to delete."
        if delete_title is None:
            delete_title = ""
        get_app().layout.focus(confirmation_control)

    @kb.add(Keys.Any, filter=confirming_delete, eager=True)
    def _ignore_delete_input(event):
        pass

    @kb.add("escape", filter=confirming_delete, eager=True)
    @kb.add("n", filter=confirming_delete, eager=True)
    @kb.add("enter", filter=confirming_delete, eager=True)
    def _cancel_delete(event):
        nonlocal delete_title
        delete_title = None
        event.app.layout.focus(input_control)

    def deletion_visible():
        size = get_app().output.get_size()
        return size.rows >= 10 and size.columns >= 32

    @kb.add("y", filter=confirming_delete, eager=True)
    def _confirm_delete(event):
        nonlocal delete_title, delete_error, transcript_top
        if not delete_title or not deletion_visible():
            return
        try:
            delete_chat()
        except sqlite3.Error:
            delete_error = "Couldn’t delete this chat. Try again."
            return
        transcript_top = None
        delete_title = None
        event.app.layout.focus(input_control)

    if interrupt is not None:
        @kb.add("escape", filter=working & ~(showing_commands | showing_keybinds |
                                             showing_permissions | showing_chats | showing_confirmation), eager=True)
        def _interrupt_reply(event):
            interrupt()
            event.app.invalidate()

    @kb.add("f1", filter=~showing_chats)
    def _toggle_keybinds(event):
        nonlocal shortcuts_open, keybinds_open, permissions_open
        shortcuts_open = False
        permissions_open = False
        keybinds_open = not keybinds_open

    @kb.add("/", filter=Condition(lambda: not get_app().current_buffer.text) & ~showing_chats)
    def _open_shortcuts(event):
        nonlocal shortcuts_open, keybinds_open
        event.current_buffer.insert_text("/")
        keybinds_open = False
        shortcuts_open = True

    @kb.add("escape", filter=showing_keybinds, eager=True)
    def _close_keybinds(event):
        nonlocal keybinds_open
        keybinds_open = False

    @kb.add("escape", filter=showing_commands & ~showing_keybinds, eager=True)
    def _close_commands(event):
        nonlocal shortcuts_open
        shortcuts_open = False

    def move_suggestion(direction):
        nonlocal first_command, selected_command
        count = len(matching_commands(get_app().current_buffer.text))
        if not count:
            return
        next_command = (selected_command + direction) % count
        slot = (selected_command - first_command) % count
        if direction > 0 and next_command == 0:
            first_command = 0
        elif direction < 0 and next_command == count - 1:
            first_command = max(0, count - visible_commands)
        elif count > visible_commands and not 0 <= slot + direction < visible_commands:
            first_command = (first_command + direction) % count
        selected_command = next_command

    @kb.add("up", filter=showing_commands)
    @kb.add("down", filter=showing_commands)
    def _move_suggestion(event):
        move_suggestion(-1 if event.key_sequence[-1].key == Keys.Up else 1)

    @kb.add("enter", filter=showing_commands)
    def _choose_suggestion(event):
        nonlocal shortcuts_open, permissions_open, selected_permission
        buffer = event.current_buffer
        label, _ = matching_commands(buffer.text)[selected_command]
        shortcuts_open = False
        if label == "/chats" and saved_chats is not None:
            buffer.reset()
            _open_chats(event)
            return
        if label == "/delete" and delete_chat is not None and not working():
            begin_delete(buffer)
            return
        if label == "/permissions":
            buffer.text = ""
            selected_permission = permission_mode
            permissions_open = True
            return
        buffer.text = label + " " if label == "/rename" else label
        buffer.cursor_position = len(buffer.text)

    @kb.add("up", filter=showing_permissions)
    @kb.add("down", filter=showing_permissions)
    def _move_permission(event):
        nonlocal selected_permission
        direction = -1 if event.key_sequence[-1].key == Keys.Up else 1
        selected_permission = (selected_permission + direction) % len(_PERMISSION_MODES)

    @kb.add("escape", filter=showing_permissions, eager=True)
    def _close_permissions(event):
        nonlocal permissions_open
        permissions_open = False

    @kb.add("enter", filter=showing_permissions)
    def _choose_permission(event):
        nonlocal permissions_open, permission_mode
        permission_mode = selected_permission
        permissions_open = False

    @kb.add("tab", filter=Condition(
        lambda: len(matching_commands(get_app().current_buffer.text)) == 1
    ))
    def _complete_command(event):
        buffer = event.current_buffer
        buffer.text = matching_commands(buffer.text)[0][0].split()[0]
        buffer.cursor_position = len(buffer.text)

    @kb.add(Keys.BracketedPaste)
    def _paste(event):
        text = _clean_paste(event.data)
        words = len(text.split())
        lines = text.count("\n") + 1
        if words > _PASTE_MAX_WORDS or lines > _PASTE_MAX_LINES:
            idx = max(_PASTES, default=0) + 1
            _PASTES[idx] = text
            text = f"[Pasted text #{idx} · {words:,} word{'s' if words != 1 else ''} · {lines} line{'s' if lines != 1 else ''}]"
        event.current_buffer.insert_text(text)

    @kb.add("enter", filter=working & ~(showing_commands | showing_permissions | showing_chats))
    def _wait_for_reply(event):
        """Atom is Working: keep the draft in the composer until the reply lands."""

    @kb.add("enter", filter=~(showing_commands | showing_permissions | showing_chats | working | confirming_delete))
    def _submit(event):
        nonlocal shortcuts_open, keybinds_open, permissions_open, selected_permission
        nonlocal transcript_top, transcript_pages, transcript_wheel_rows
        shortcuts_open = False
        keybinds_open = False
        buffer = event.current_buffer
        if buffer.text.strip() == "/delete" and delete_chat is not None:
            begin_delete(buffer)
            return
        if buffer.text.strip() == "/chats" and saved_chats is not None:
            buffer.reset()
            _open_chats(event)
            return
        if buffer.text.strip() == "/permissions":
            buffer.text = ""
            selected_permission = permission_mode
            permissions_open = True
            return
        buffer.text = _expand_pastes(buffer.text)
        transcript_top = None
        transcript_pages = 0
        transcript_wheel_rows = 0
        buffer.validate_and_handle()

    @kb.add(Keys.F20, filter=~showing_chats)  # Shift+Enter: newline
    @kb.add(Keys.F18, filter=~showing_chats)  # Kitty Alt+Enter: newline
    @kb.add("escape", "enter")  # Alt+Enter: newline
    @kb.add("c-j")              # Ctrl+J: newline
    def _newline(event):
        event.current_buffer.insert_text("\n")

    @kb.add("backspace")
    @kb.add(Keys.F19)
    @kb.add("escape", "backspace")
    def _backspace(event):
        buf = event.current_buffer
        before = buf.document.text_before_cursor
        chip = _PASTE_CHIP_RE.search(before[-40:]) if before.endswith("]") else None
        if chip and chip.end() == len(before[-40:]):
            buf.delete_before_cursor(count=chip.end() - chip.start())  # drop chip whole
        elif event.data == "\x08" or event.key_sequence[-1].key == Keys.F19 or len(event.key_sequence) == 2:
            offset = buf.document.find_start_of_previous_word(WORD=True)
            if offset is not None:
                buf.delete_before_cursor(count=-offset)
        else:
            buf.delete_before_cursor(count=1)

    @kb.add("c-u")
    def _clear_draft(event):
        buffer = event.current_buffer
        buffer.exit_selection()
        buffer.text = ""

    @kb.add("c-z", save_before=lambda event: False)
    def _undo_edit(event):
        event.current_buffer.undo()

    @kb.add("c-a")
    def _line_start(event):
        buffer = event.current_buffer
        buffer.cursor_position += buffer.document.get_start_of_line_position()

    @kb.add("c-e")
    def _line_end(event):
        buffer = event.current_buffer
        buffer.cursor_position += buffer.document.get_end_of_line_position()

    empty_input = Condition(lambda: not get_app().current_buffer.text)

    @kb.add("left", filter=empty_input & ~(showing_chats | showing_keybinds | showing_permissions))
    @kb.add("<", filter=empty_input & ~(showing_chats | showing_keybinds | showing_permissions))
    def _open_chats(event):
        nonlocal chats_open, chats, selected_chat, chat_notice
        chats = saved_chats() if saved_chats is not None else []
        selected_chat = 0
        chat_notice = ""
        chats_open = True
        event.app.layout.focus(chats_control)

    @kb.add("up", filter=showing_chats)
    @kb.add("down", filter=showing_chats)
    def _browse_chats(event):
        nonlocal selected_chat, chat_notice
        direction = -1 if event.key_sequence[-1].key == Keys.Up else 1
        selected_chat = (selected_chat + direction) % (len(chats) + 1)
        chat_notice = ""

    @kb.add("escape", filter=showing_chats, eager=True)
    @kb.add("enter", filter=showing_chats)
    def _close_chats(event):
        nonlocal chats_open, transcript_top, transcript_pages, transcript_wheel_rows, chat_notice
        if open_chat is not None and event.key_sequence[-1].key == Keys.ControlM and selected_chat and not working():
            notice = open_chat(chats[selected_chat - 1]["id"])
            if notice:
                chat_notice = notice
                return
            transcript_top = None
            transcript_pages = 0
            transcript_wheel_rows = 0
        chats_open = False
        event.app.layout.focus(input_control)

    recalled_prompt = False

    @kb.add("up", filter=empty_input & ~(showing_chats | showing_keybinds | showing_permissions))
    def _recall_prompt(event):
        nonlocal recalled_prompt
        if last_chat_prompt is None:
            event.current_buffer.history_backward()
        else:
            prompt = last_chat_prompt()
            if prompt:
                event.current_buffer.insert_text(prompt)
                recalled_prompt = True

    @kb.add("down", filter=Condition(lambda: recalled_prompt
                                    and get_app().current_buffer.document.is_cursor_at_the_end
                                    and get_app().current_buffer.selection_state is None)
            & ~(showing_chats | showing_keybinds | showing_permissions | showing_commands))
    def _undo_recall(event):
        event.current_buffer.text = ""

    # BufferControl maps a drag to draft character positions, including when
    # the pointer goes past the end of a line. Kitty's Shift+drag still lets
    # users select transcript text through the terminal.
    session = PromptSession(key_bindings=kb, multiline=True, enable_history_search=True,
                            input_processors=[_WordWrap()],
                            erase_when_done=True,
                            mouse_support=True,
                            color_depth=ColorDepth.TRUE_COLOR if truecolor else None)

    def close_panels_on_edit(buffer):
        nonlocal shortcuts_open, keybinds_open, selected_command, permissions_open, first_command
        nonlocal recalled_prompt
        recalled_prompt = False
        shortcuts_open = shortcuts_open and buffer.text.startswith("/")
        keybinds_open = False
        permissions_open = False
        selected_command = 0
        first_command = 0

    session.default_buffer.on_text_changed += close_panels_on_edit
    session.app.ttimeoutlen = 0
    layout = session.app.layout
    input_control = layout.current_control
    handle_input_mouse = input_control.mouse_handler

    def handle_mouse(event):
        # A double-click can select an empty line and shift the placeholder by one cell.
        if not session.default_buffer.text and event.event_type in {
            MouseEventType.MOUSE_DOWN, MouseEventType.MOUSE_MOVE, MouseEventType.MOUSE_UP,
        }:
            return None
        return handle_input_mouse(event)

    input_control.mouse_handler = handle_mouse

    chat_accent = "fg:#92c7ff bold" if color else ""
    chat_muted = "fg:#a7a9b2" if color else ""
    wide_chats = Condition(lambda: get_app().output.get_size().columns >= 76)

    def current_chat():
        return {
            "title": (chat_title() or "New chat") if chat_title is not None else "Current chat",
            "status": "Active",
            "date": date.today().isoformat(),
            "workspace": _shorten_home(Path.cwd()),
            "prompt": (last_chat_prompt() if last_chat_prompt is not None else "") or "No prompts yet.",
        }

    def chat_details():
        chat = current_chat() if selected_chat == 0 else chats[selected_chat - 1]
        fragments = [(chat_accent, "\n   Chat details\n\n"),
                     ("bold", f"   {_compact(chat['title'], 48)}\n")]
        for label, key in (("Status", "status"), ("Date", "date"), ("Workspace", "workspace"),
                           ("Last prompt", "prompt"), ("Last update", "result")):
            if chat.get(key):
                fragments.extend([(chat_muted, f"\n   {label}\n"),
                                  ("", f"   {' '.join(_terminal_text(chat[key]).split())}\n")])
        return fragments

    def chat_entries():
        entries = [current_chat(), *chats]
        list_width = get_app().output.get_size().columns - (42 if wide_chats() else 0)
        title_limit = max(2, min(48, list_width - 27))
        titles = [_compact(_terminal_text(chat["title"]), title_limit) for chat in entries]
        title_width = max(map(_cell_width, titles))
        fragments = [(chat_accent, "\n   Chats\n\n")]
        if chat_notice:
            fragments.append((chat_accent, f"   {chat_notice}\n\n"))
        today = date.today()
        recent_days = {today.isoformat(): "Today", (today - timedelta(days=1)).isoformat(): "Yesterday"}
        previous_day = None
        for index, (chat, title) in enumerate(zip(entries, titles)):
            day = recent_days.get(chat["date"], _compact(chat["date"], 20) or "Undated")
            if day != previous_day:
                fragments.extend([
                    ("", "\n   " if index else "   "),
                    (f"{chat_muted} underline".strip(), day),
                    ("", "\n\n"),
                ])
                previous_day = day
            selected = index == selected_chat
            marker = "›" if selected else " "
            tag = "This session" if index == 0 else "Saved"
            fragments.append((chat_accent if selected else "", f"   {marker}  {_ljust(title, title_width)}"))
            fragments.append((chat_muted, f"    ·    {tag}\n"))
        if not wide_chats():
            fragments.extend(chat_details())
        return fragments

    chats_control = FormattedTextControl(chat_entries, focusable=True)
    chats_view = ConditionalContainer(
        HSplit([
            VSplit([
                Window(chats_control, always_hide_cursor=True, wrap_lines=True),
                ConditionalContainer(
                    Window(
                        FormattedTextControl(chat_details), width=42, wrap_lines=True,
                        get_line_prefix=lambda line, wrap: "   " if wrap else "",
                        style="bg:#20262c" if color else "",
                    ),
                    filter=wide_chats,
                ),
            ]),
            Window(FormattedTextControl("   ↑↓ browse  ·  Enter open  ·  Esc back"),
                   height=1, style="fg:#8da9bd" if color else ""),
        ], style="bg:#101b23" if color else ""),
        filter=showing_chats & ~is_done,
    )

    def wide_keybinds():
        return get_app().output.get_size().columns >= 108

    def command_menu():
        command_style = "fg:#92c7ff bold" if color else ""
        description_style = "fg:#a7a9b2" if color else ""
        heading_style = "fg:#e4e5eb bold" if color else ""
        if keybinds_open and wide_keybinds():
            fragments = [("", "\n"), (heading_style, "   Keybinds\n\n")]
            midpoint = (len(_KEYS) + 1) // 2
            for index, (key, description) in enumerate(_KEYS[:midpoint]):
                fragments.extend([
                    (command_style, "   " + _ljust(key, 19)),
                    (description_style, _ljust(description, 32)),
                ])
                if index + midpoint < len(_KEYS):
                    key, description = _KEYS[index + midpoint]
                    fragments.extend([
                        (command_style, "   " + _ljust(key, 19)),
                        (description_style, description),
                    ])
                fragments.append(("", "\n\n" if index + 1 < midpoint else "\n"))
            return fragments
        if permissions_open:
            heading, rows, label_width = "Permissions · preview", _PERMISSION_MODES, 23
        elif keybinds_open:
            heading, rows, label_width = "Keybinds", _KEYS, 24
        else:
            heading, label_width = "Shortcuts", 16
            rows = matching_commands(session.default_buffer.text)
        if shortcuts_open and rows:
            indices = [(first_command + offset) % len(rows)
                       for offset in range(min(visible_commands, len(rows)))]
        else:
            indices = list(range(len(rows)))
        fragments = [("", "\n"), (heading_style, f"   {heading}\n\n")]
        for position, index in enumerate(indices):
            label, description = rows[index]
            if keybinds_open and position:
                fragments.append(("", "\n"))
            selected = (index == selected_permission if permissions_open
                        else shortcuts_open and index == selected_command)
            active = permissions_open and index == permission_mode
            prefix = " * " if active else "   "
            if selected:
                highlight = "bg:#343438" if color else ""
                fragments.extend([
                    (f"{command_style} {highlight}", " › " + _ljust(label, label_width)),
                    (f"{description_style} {highlight}", description),
                    ("", "\n"),
                ])
            else:
                fragments.extend([
                    (command_style, prefix + _ljust(label, label_width)),
                    (description_style, f"{description}\n"),
                ])
        return fragments

    padding = 1
    bottom_gap = 1
    composer_height = 1 + 2 * padding + bottom_gap
    roomy = Condition(lambda: get_app().output.get_size().rows > composer_height)
    menu_control = FormattedTextControl(command_menu)
    handle_menu_mouse = menu_control.mouse_handler

    def scroll_menu(event):
        if showing_commands() and event.event_type in {MouseEventType.SCROLL_UP, MouseEventType.SCROLL_DOWN}:
            move_suggestion(-1 if event.event_type == MouseEventType.SCROLL_UP else 1)
            return None
        return handle_menu_mouse(event)

    menu_control.mouse_handler = scroll_menu
    menu = ConditionalContainer(
        Window(menu_control, wrap_lines=False,
               style="bg:#242529" if color else ""),
        filter=(showing_commands | showing_keybinds | showing_permissions) & roomy & ~is_done,
    )
    def shortcut_text():
        accent = "fg:#75aaff bold" if color else ""
        if showing_keybinds():
            return [(accent, "Esc"), ("", " or "), (accent, "F1"), ("", " to close    ")]
        if showing_commands() or showing_permissions():
            return [(accent, "↑↓"), ("", " move · "), (accent, "Enter"),
                    ("", " select · "), (accent, "Esc"), ("", " close    ")]
        return [
            (accent, "F1"),
            ("", " keybinds · "),
            (accent, "/"),
            ("", " shortcuts · "),
            (accent, "←"),
            ("", " chats    "),
        ]

    shortcut_hint = ConditionalContainer(
        Window(FormattedTextControl(shortcut_text), height=1, align=WindowAlign.RIGHT,
               style="fg:#8da9bd" if color else ""),
        filter=roomy & ~is_done,
    )
    # Anchor the composer to the bottom of the available terminal rows.
    composer = HSplit(
        [ConditionalContainer(Window(height=padding), roomy),
         layout.container,
         ConditionalContainer(Window(height=padding), roomy)],
        style="bg:#343438 nobold" if color else "",
    )
    confirmation_control = FormattedTextControl(lambda: confirmation_text(), focusable=True)
    footer = HSplit([
        ConditionalContainer(shortcut_hint, ~showing_confirmation),
        ConditionalContainer(composer, ~showing_confirmation),
        ConditionalContainer(
            Window(confirmation_control, wrap_lines=True, always_hide_cursor=True,
                   style="bg:#242529 fg:#e4e5eb" if color else ""),
            showing_confirmation & ~is_done,
        ),
        ConditionalContainer(Window(height=bottom_gap), roomy),
    ])
    background = Window(height=1)
    if preview_text is not None:
        browse_transcript = ~(showing_chats | showing_commands | showing_permissions | showing_keybinds |
                              showing_confirmation)

        @kb.add("pageup", filter=browse_transcript)
        @kb.add("pagedown", filter=browse_transcript)
        def _scroll_transcript(event):
            nonlocal transcript_pages
            transcript_pages += -1 if event.key_sequence[-1].key == Keys.PageUp else 1

        @kb.add("c-home", filter=browse_transcript)
        @kb.add("c-end", filter=browse_transcript)
        def _jump_transcript(event):
            nonlocal transcript_top, transcript_pages, transcript_wheel_rows
            transcript_top = 0 if event.key_sequence[-1].key == Keys.ControlHome else None
            transcript_pages = 0
            transcript_wheel_rows = 0

        class TranscriptControl(FormattedTextControl):
            def mouse_handler(self, event):
                nonlocal transcript_wheel_rows
                if event.event_type in {MouseEventType.SCROLL_UP, MouseEventType.SCROLL_DOWN}:
                    if browse_transcript():
                        transcript_wheel_rows += -3 if event.event_type == MouseEventType.SCROLL_UP else 3
                    return None
                return NotImplemented

            def create_content(self, width, height=None):
                nonlocal transcript_top, transcript_pages, transcript_wheel_rows
                header, messages = preview_text()
                room = max(0, (height or 0) - footer.preferred_height(width, height or 0).preferred)
                if room < len(header) + 1:
                    header = header[1:2] if room > 1 else []
                room -= len(header)
                if not room:
                    return UIContent(get_line=header.__getitem__, line_count=len(header), show_cursor=False)

                rows = [line for message in messages for line in _transcript_lines(message, max(1, width))]
                latest = max(0, len(rows) - room)
                top = latest if transcript_top is None else transcript_top
                movement = transcript_pages * max(1, room - 1) + transcript_wheel_rows
                top = min(latest, max(0, top + movement))
                transcript_top = None if top == latest else top
                transcript_pages = 0
                transcript_wheel_rows = 0
                visible = header + rows[top:top + room]
                return UIContent(get_line=visible.__getitem__, line_count=len(visible), show_cursor=False)

        background = Window(TranscriptControl(), wrap_lines=False, ignore_content_height=True)
    def confirmation_text():
        if exit_options:
            return [
                ("bold", "\n  " + ("Reply in progress" if working() else "Quit Atom?") + "\n\n"),
                *([("bold", "  S"), ("", " Stop reply  ·  ")] if working() else [("", "  ")]),
                ("bold", "Q"), ("", " Quit Atom  ·  "),
                ("bold", "Esc"), ("", " Back\n"),
            ]
        if not deletion_visible():
            return "\n Enlarge window · Esc back"
        if not delete_title:
            return f"\n  {delete_error}\n\n  Esc back\n"
        title = _compact(_terminal_text(delete_title), 48)
        return [
            ("bold", "\n  Delete chat?\n\n"),
            ("", f"  {title}\n"),
            ("", "  This can’t be undone.\n\n"),
            ("bold", "  Y"),
            ("", " Delete  ·  "),
            ("bold", "N / Esc"),
            ("", " Cancel\n"),
            *([("", f"  {delete_error}\n")] if delete_error else []),
        ]

    layout.container = FloatContainer(
        background,
        [Float(bottom=0, left=0, right=0, content=footer),
         Float(bottom=composer_height + 1, left=0,
               width=lambda: 108 if keybinds_open and wide_keybinds()
               else min(72 if permissions_open else 60 if shortcuts_open else 52,
                        get_app().output.get_size().columns),
               content=menu),
         Float(top=3 if preview_text is not None else 0, bottom=0, left=0, right=0,
               content=chats_view)],
    )
    for container in layout.walk():
        if isinstance(container, (HSplit, VSplit)):
            container.window_too_small = Window()
    return session


_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_CODE_RE = re.compile(r"`([^`\n]+)`")
_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
_TABLE_SEP_RE = re.compile(r"^:?-+:?$")
_HRULE_RE = re.compile(r"^\s*([-*_])\1{2,}\s*$")
_SHA256_RE = re.compile(r"(?i)(?:\bsha-?256\b\s*[:=]?\s*)?[0-9a-f]{64}")

# Basic SGR codes (work on every ANSI terminal). Cool palette only: no
# purple / pink / green / orange. Status colours stay semantic and quiet.
_ACCENT = "1;36"
_CYAN = "36"
_MUTED = "90"
_OK = "36"
_OK_BOLD = "1;36"
_WARN = "33"
_WARN_BOLD = "1;33"
_ERR = "31"
_ERR_BOLD = "1;31"
_BOLD = "1"

# Brand gradient: ice -> sky -> cobalt. Shimmer glow and frame colours (RGB).
_BRAND_STOPS = ((120, 232, 255), (74, 178, 255), (58, 124, 235))
_GLOW_BASE = (78, 100, 132)
_GLOW_PEAK = (228, 249, 255)
_FRAME = (74, 98, 132)
_ELECTRON_A = (160, 244, 255)
_ELECTRON_B = (120, 170, 255)
_STEP_DOT = (96, 190, 255)

def _lerp(a: tuple, b: tuple, t: float) -> tuple:
    t = min(1.0, max(0.0, t))
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _mix(stops: tuple, t: float) -> tuple:
    t = min(1.0, max(0.0, t))
    seg = t * (len(stops) - 1)
    i = min(int(seg), len(stops) - 2)
    return _lerp(stops[i], stops[i + 1], seg - i)


def _rgb_to_256(rgb: tuple) -> int:
    r, g, b = (round(c / 255 * 5) for c in rgb)
    return 16 + 36 * r + 6 * g + b


def _format_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, secs = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _terminal_width(default: int = 100) -> int:
    try:
        return max(40, shutil.get_terminal_size((default, 24)).columns)
    except OSError:  # pragma: no cover
        return default


def _tail(text: str, limit: int) -> str:
    """Keep the END of a path (the part that matters) when it is too long."""
    return text if _cell_width(text) <= limit else "…" + _take_tail_cells(text, limit - 1)


class _Turn:
    """One reply in flight. `fetch` runs on a worker thread, so the UI loop never blocks on the model."""

    def __init__(self, messages: list[str] | None, fetch, save=None) -> None:
        self.messages = messages
        self.started = time.monotonic()
        self.done = threading.Event()
        self.cancelled = threading.Event()
        self.partial = ""
        self.answer = ""
        self.state = "answered"
        self.save = save
        threading.Thread(target=self._run, args=(fetch,), daemon=True).start()

    def _run(self, fetch) -> None:
        try:
            self.answer = _terminal_text(fetch(on_text=self._publish, cancelled=self.cancelled))
        except Exception as exc:  # a failed model call must still end the status
            self.state = "error"
            notice = _terminal_text(f"Couldn't complete the reply: {exc}")
            self.answer = f"{self.partial}\n\n{notice}" if self.partial else notice
        finally:
            self.done.set()

    def _publish(self, text: str) -> None:
        self.partial = _terminal_text(text)


class TerminalUI:
    """Presentation adapter from semantic agent events to terminal-native output."""

    _ORBIT_FRAMES = ("◜", "◠", "◝", "◞", "◡", "◟")
    _ASCII_FRAMES = ("|", "/", "-", "\\")
    _FRAME_DELAY = 0.05      # ~20 fps so the shimmer wave is smooth
    _SWEEP_SPEED = 15.0      # characters per second
    _MAX_WIDTH = 76          # never stretch across the whole terminal
    _DOT_DELAY = 0.3         # seconds per ellipsis frame
    _TIMER_AFTER = 3         # seconds before showing elapsed time
    _POLL_DELAY = 0.1        # how often the prompt checks whether the reply has arrived

    def __init__(self, stream=None) -> None:
        self.stream = stream or sys.stdout
        is_tty = bool(getattr(self.stream, "isatty", lambda: False)())
        term = os.environ.get("TERM", "")
        self.ansi = is_tty and bool(term) and term != "dumb"  # cursor control + spinner
        self.color = self.ansi and "NO_COLOR" not in os.environ
        colorterm = os.environ.get("COLORTERM", "").casefold()
        self.truecolor = self.color and colorterm in {"truecolor", "24bit"}
        self.c256 = self.color and (self.truecolor or "256" in term)
        encoding = getattr(self.stream, "encoding", "") or ""
        self.unicode = "utf" in encoding.casefold()
        self._working = False
        self._paused = False
        self._visible = False
        self._started = 0.0
        self._spinner_task: asyncio.Task | None = None
        self._frame = 0
        self._phase = "Working"
        self._current = ""
        self._tool_started = 0.0
        self._cur: dict = {}          # facts about the tool step in flight
        self._approval_wait = 0.0     # seconds spent waiting on y/N during this step
        self._steps: list[tuple[str, str]] = []
        self._step_total = 0
        self._rendered_lines = 0
        self._declined = False
        self._safety_blocked = False
        self._state_changes = 0
        self._touched: dict[str, str] = {}   # display path -> created/modified/deleted
        self._added = 0
        self._removed = 0
        self._full_answer = ""
        self._readings_shown = ""   # verified readings already printed for this request
        self._interactive = False
        self._always: set[str] = set()   # tools auto-approved for this session
        self._workspace: Path | None = None
        self._cursor_hidden = False
        self._session = None  # prompt_toolkit session, created lazily for real TTYs
        self._turn: _Turn | None = None   # the reply being waited for, while Working
        self.chat_store: _ChatStore | None = None
        self.chat_id: int | None = None
        self._ran: list[list] = []   # every step of the current task: [label, state]
        self._progress = ProgressTracker(self._display_path)   # plain-English status from real events
        self._chain: list[dict] = []  # model fallback chain for the agent task class
        if self.ansi:
            atexit.register(self._show_cursor)

    # -- primitives --------------------------------------------------------- #

    def _style(self, text: str, code: str) -> str:
        return f"\033[{code}m{text}\033[0m" if (self.color and code) else text

    def _symbol(self, unicode_value: str, ascii_value: str) -> str:
        return unicode_value if self.unicode else ascii_value

    def _separator(self) -> str:
        return "·" if self.unicode else "-"

    def _rule(self) -> str:
        """A thin dim horizontal line the width of the content column."""
        return self._style(("─" if self.unicode else "-") * self._width(), self._rgb(_FRAME))

    def _ellipsis(self) -> str:
        return "…" if self.unicode else "..."

    def _muted(self, text: str) -> str:
        return self._style(text, _MUTED)

    def _width(self) -> int:
        return max(38, min(_terminal_width() - 2, self._MAX_WIDTH))

    def _out(self, text: str = "") -> None:
        print(text, file=self.stream, flush=True)

    def _readline_safe(self, text: str) -> str:
        """Wrap ANSI sequences so readline computes the prompt width correctly."""
        if self.color and _HAS_READLINE:
            return _ANSI_SEQ.sub("\001\\1\002", text)
        return text

    def _show_cursor(self) -> None:
        if self._cursor_hidden:
            try:
                self.stream.write("\033[?25h")
                self.stream.flush()
            except (OSError, ValueError):
                pass
            self._cursor_hidden = False

    def _hide_cursor(self) -> None:
        if self.ansi and not self._cursor_hidden:
            self.stream.write("\033[?25l")
            self.stream.flush()
            self._cursor_hidden = True

    # -- colour ------------------------------------------------------------- #

    def _rgb(self, rgb: tuple, bold: bool = False) -> str:
        """Best SGR foreground code for an RGB colour on this terminal."""
        if self.truecolor:
            code = "38;2;%d;%d;%d" % tuple(rgb)
        elif self.c256:
            code = f"38;5;{_rgb_to_256(rgb)}"
        else:
            luma = 0.3 * rgb[0] + 0.59 * rgb[1] + 0.11 * rgb[2]
            code = "36" if luma > 120 else "90"
            if luma > 185:
                bold = True
        return ("1;" if bold else "") + code

    def _brand(self, t: float, bold: bool = False) -> str:
        return self._rgb(_mix(_BRAND_STOPS, t), bold=bold)

    def _gradient_segments(self, text: str, bold: bool = True) -> list:
        """Per-character (char, sgr) segments across the brand gradient."""
        clusters = [cluster for cluster, _ in _cell_clusters(text)]
        n = max(1, len(clusters) - 1)
        return [(ch, self._brand(i / n, bold)) for i, ch in enumerate(clusters)]

    def _gradient(self, text: str, bold: bool = True) -> str:
        return "".join(self._style(ch, code) for ch, code in self._gradient_segments(text, bold))

    def _shimmer(self, text: str, pos: float, radius: float = 5.0) -> str:
        """Text with a bright band centred on `pos`, sweeping left to right.

        A faint travelling ripple keeps the rest of the text alive so the
        motion reads as a wave, not just a moving highlight.
        """
        if not self.color:
            return text
        out = []
        for i, (ch, _) in enumerate(_cell_clusters(text)):
            band = max(0.0, 1.0 - abs(i - pos) / radius)
            band = band * band * (3 - 2 * band)  # smoothstep for a soft falloff
            ripple = 0.16 * (0.5 + 0.5 * math.sin(i * 0.75 - pos * 0.9))
            t = max(band, ripple)
            out.append(self._style(ch, self._rgb(_lerp(_GLOW_BASE, _GLOW_PEAK, t), bold=t > 0.65)))
        return "".join(out)

    # -- frames ------------------------------------------------------------- #

    def _box(self, rows: list, width: int, edge_code: str | None = None) -> list[str]:
        """Rounded box around rows of (text, sgr) segments. Returns styled lines."""
        tl, tr, bl, br, h, v = (("╭", "╮", "╰", "╯", "─", "│") if self.unicode
                                else ("+", "+", "+", "+", "-", "|"))
        code = edge_code if edge_code is not None else self._rgb(_FRAME)

        def edge(s: str) -> str:
            return self._style(s, code)

        inner = width - 4
        lines = [edge(tl + h * (width - 2) + tr)]
        for segs in rows:
            used = sum(_cell_width(t) for t, _ in segs)
            body = "".join(self._style(t, c) for t, c in segs)
            lines.append(edge(v) + " " + body + " " * max(0, inner - used) + " " + edge(v))
        lines.append(edge(bl + h * (width - 2) + br))
        return lines

    def _header_text(self) -> str:
        mark = self._style(self._symbol("◈", "*"), self._brand(0.8, True))
        return mark + " " + self._gradient("Atom")

    def _preview_reply(self, text: str) -> list[str]:
        width = max(1, min(68, _terminal_width() - 9))
        mark = self._reply_mark()
        lines = self._render_answer(text, width)
        return ["", *(
            ("  " + mark + " " if index == 0 else "    ")
            + "  " + line
            for index, line in enumerate(lines)
        ), "", ""]

    def _reply_mark(self) -> str:
        return self._style(self._symbol("◈", "*"), self._brand(0.8, True))

    def _working_row(self, started: float, *, can_interrupt: bool = False) -> str:
        """Render the animated status and show elapsed time after a short wait."""
        elapsed = time.monotonic() - started
        frames = (self._ellipsis(), ".", "..")
        dots = frames[int(elapsed / self._DOT_DELAY) % len(frames)]
        status = "Working" + dots
        if elapsed >= self._TIMER_AFTER:
            status = _ljust(status, len("Working") + max(map(_cell_width, frames)))
        label = self._symbol("◈", "*") + " " + status
        position = elapsed * self._SWEEP_SPEED % 18
        suffix = ""
        if elapsed >= self._TIMER_AFTER:
            seconds = int(elapsed)
            duration = f"{seconds}s" if seconds < 60 else _format_duration(seconds)
            suffix = self._muted(f" ({duration}")
            if can_interrupt:
                suffix += self._muted(f" {self._symbol('•', '-')} ")
                suffix += self._style("Esc", "1;37") + self._muted(" to interrupt)")
            else:
                suffix += self._muted(")")
        return "  " + self._shimmer(label, position, radius=3) + suffix

    def _working_rows(self) -> list[str]:
        """Transcript rows for a reply in flight: a blank line, then the status where the reply will go."""
        turn = self._turn
        if turn is None:
            return []
        partial = turn.partial
        if partial.strip():
            return self._preview_reply(partial)[:-2]
        return ["", self._working_row(turn.started, can_interrupt=True)]

    def _interrupt_preview_turn(self) -> None:
        turn = self._turn
        if turn is not None:
            turn.cancelled.set()
            self._turn = None
            if turn.save is not None:
                turn.save("Interrupted", "interrupted")
            turn.messages.extend(["", self._muted("  Interrupted"), "", ""])

    def _drive_turn(self, expected: _Turn | None = None) -> None:
        """Timer on the prompt's event loop (it never sleeps): animate, then swap `Working…` for the reply."""
        turn = self._turn
        if turn is None or (expected is not None and expected is not turn):
            return
        if turn.done.is_set():
            self._turn = None
            if turn.save is not None:
                turn.save(turn.answer, turn.state)
            turn.messages.extend(self._preview_reply(turn.answer))
        else:
            asyncio.get_running_loop().call_later(self._POLL_DELAY, self._drive_turn, turn)
        if self._session is not None:
            self._session.app.invalidate()

    def show_reply(self, messages: list[str] | None, fetch, *, save=None) -> None:
        """Run `fetch` off the UI thread; show `◈ Working…` where the reply goes until it returns."""
        turn = _Turn(messages, fetch, save)
        if messages is not None:
            self._turn = turn          # the next prompt() runs the timer that watches it
        elif self.ansi:
            self._play_inline(turn)
        else:
            turn.done.wait()
            for line in self._preview_reply(turn.answer):
                self._out(line)
        if messages is None and save is not None:
            save(turn.answer, turn.state)

    def _play_inline(self, turn: _Turn) -> None:
        """Without prompt_toolkit: redraw the status line in place on an asyncio timer, then print the reply."""

        async def animate() -> None:
            while not turn.done.is_set():
                self.stream.write("\r\033[2K" + self._working_row(turn.started))
                self.stream.flush()
                await asyncio.sleep(self._POLL_DELAY)

        self._out()
        self._hide_cursor()
        try:
            asyncio.run(animate())
        finally:
            self.stream.write("\r\033[2K")
            self._show_cursor()
        for line in self._preview_reply(turn.answer)[1:]:
            self._out(line)

    def header(self, workspace: Path) -> None:
        self._interactive = True
        self.set_workspace(workspace)
        self._out()
        self._out(self._header_text())

    def set_workspace(self, workspace: Path) -> None:
        self._workspace = workspace.resolve()

    def help(self) -> None:
        rows_data = [("<task>", "describe what you want done"), *_COMMANDS, *_KEYS]
        width = min(self._width(), 60)
        rows = [[("Commands", _BOLD)], []]
        rows += [[(_ljust(key, 14), _ACCENT), (text, "")] for key, text in rows_data]
        self._out()
        for line in self._box(rows, width):
            self._out(line)

    def _arrow(self) -> str:
        return self._style("❯ " if self.unicode else "> ", self._brand(0.0, True))

    def prompt(self) -> str:
        if self.ansi:
            return self._readline_safe(self._arrow())
        return "> "

    def _preview_prompt(self, text: str) -> list[str]:
        background = "48;2;33;37;42" if self.truecolor else "48;5;235" if self.c256 else "100"
        first, *rest = [
            self._style(f" {line} ", background) if self.color and line else line
            for line in _terminal_text(text).split("\n")
        ]
        return ["  " + self._arrow() + first, *("    " + line for line in rest)]

    def _open_saved_chat(self, chat_id: int, rows: list[str]) -> str:
        handle = self.chat_store.acquire(chat_id)
        if handle is None:
            return "Chat already open elsewhere."
        restored = []
        try:
            turns = self.chat_store.turns(chat_id)
            if not turns:
                handle.close()
                return "Chat no longer exists."
            for turn in turns:
                restored.extend(self._preview_prompt(turn["prompt"]))
                if turn["state"] == "pending":
                    restored.extend(["", self._muted("  No reply saved"), "", ""])
                elif turn["state"] == "interrupted":
                    restored.extend(["", self._muted("  Interrupted"), "", ""])
                else:
                    restored.extend(self._preview_reply(_terminal_text(turn["answer"])))
        except Exception:
            handle.close()
            raise
        self.chat_store.set_lock(handle)
        rows[:] = restored
        self.chat_id = chat_id
        return ""

    def _delete_current_chat(self, rows: list[str]) -> None:
        self.chat_store.delete(self.chat_id)
        self.chat_store.set_lock(None)
        self.chat_id = None
        rows.clear()

    def _last_saved_prompt(self) -> str:
        turns = self.chat_store.turns(self.chat_id, 1) if self.chat_id is not None else []
        return turns[0]["prompt"] if turns else ""

    def read_request(self, *, preview_messages: list[str] | None = None) -> str:
        if preview_messages is None:
            self._out()
        if _HAS_PTK and self.ansi and sys.stdin.isatty():
            placeholder = ANSI(self._muted(_PLACEHOLDER))
            if self._session is None:
                preview_text = None
                if preview_messages is not None:
                    def preview_text():
                        divider = self._style(self._symbol("─", "-") * min(24, _terminal_width()),
                                              self._rgb(_FRAME))
                        header = ["", self._header_text(), divider, ""]
                        return [ANSI(row).__pt_formatted_text__() for row in header], (
                            *preview_messages, *self._working_rows(),
                        )
                self._session = _build_prompt_session(
                    self.color, self.truecolor, preview_text=preview_text,
                    busy=lambda: self._turn is not None,
                    interrupt=self._interrupt_preview_turn,
                    saved_chats=(lambda: self.chat_store.list_chats(self.chat_id))
                    if self.chat_store is not None and preview_messages is not None else None,
                    open_chat=(lambda chat_id: self._open_saved_chat(chat_id, preview_messages))
                    if self.chat_store is not None and preview_messages is not None else None,
                    last_chat_prompt=self._last_saved_prompt if self.chat_store is not None else None,
                    chat_title=(lambda: (self.chat_store.title(self.chat_id) or "New chat")
                                if self.chat_id is not None else "")
                    if self.chat_store is not None else None,
                    delete_chat=(lambda: self._delete_current_chat(preview_messages))
                    if self.chat_store is not None and preview_messages is not None else None,
                )
                if preview_text is not None and os.environ.get("TERM") == "xterm-kitty":
                    # Keep the renderer's temporary cursor movements off screen.
                    def begin_frame(app):
                        app.output.write_raw("\x1b[?2026h")

                    def end_frame(app):
                        app.output.write_raw("\x1b[?2026l")
                        app.output.flush()

                    self._session.app.before_render += begin_frame
                    self._session.app.after_render += end_frame
            _flush_stdin()
            message = ANSI(self._arrow())
            kwargs = {
                "prompt_continuation": lambda width, line_number, wrap_count: " " * width,
                "placeholder": placeholder,
                "pre_run": self._drive_turn,
            }
            kitty_keys = os.environ.get("TERM") == "xterm-kitty"
            if kitty_keys:
                # Ask kitty to distinguish Shift+Enter from plain Enter.
                self.stream.write("\x1b[>1u")
                self.stream.flush()
            try:
                try:
                    text = self._session.prompt(message, in_thread=preview_messages is None, **kwargs)
                except TypeError:  # Older prompt_toolkit versions lack placeholder support.
                    kwargs.pop("placeholder")
                    text = self._session.prompt(message, in_thread=preview_messages is None, **kwargs)
            finally:
                if kitty_keys:
                    if preview_messages is not None:
                        self.stream.write("\x1b[?2026l")
                    self.stream.write("\x1b[<1u")
                    self.stream.flush()
            full = _expand_pastes(text)
            _PASTES.clear()
            if preview_messages is None:
                first, *rest = full.split("\n")
                self._out(self._arrow() + first)
                for line in rest:
                    self._out("  " + line)
            return full
        return input(self.prompt())

    # -- model / session commands ------------------------------------------- #

    def set_model_chain(self, chain: list) -> None:
        self._chain = chain

    def _active_model(self) -> dict | None:
        return next((c for c in self._chain if c["ready"]), None)

    def _model_text(self) -> str:
        active = self._active_model()
        if active is None:
            return "no model configured"
        return f"{active['provider']} {self._separator()} {active['model']}"

    def model_info(self) -> None:
        active = self._active_model()
        rows = [[("Models", _BOLD), ("  agent tasks, in fallback order", _MUTED)], []]
        for c in self._chain:
            if c is active:
                mark, state, code = self._symbol("●", "*"), "active", _ACCENT
            elif c["ready"]:
                mark, state, code = self._symbol("○", "o"), "fallback", _MUTED
            else:
                mark, state, code = self._symbol("○", "o"), "not configured", _MUTED
            rows.append([(mark + " ", code), (_ljust(c["key"], 18), ""),
                         (_ljust(_compact(c["model"], 22), 23), ""), (state, code)])
        if not self._chain:
            rows.append([("No routing entry for agent tasks.", _MUTED)])
        self._out()
        for line in self._box(rows, min(self._width(), 72)):
            self._out(line)

    def status(self, session_id: int, messages: int, max_steps: int) -> None:
        width = min(self._width(), 72)
        room = width - 4 - 15
        ws = _shorten_home(self._workspace) if self._workspace else "(none)"
        items = [
            ("workspace", _tail(ws, room)),
            ("model", _compact(self._model_text(), room)),
            ("session", f"#{session_id} {self._separator()} {_plural(messages, 'message')}"),
            ("max steps", str(max_steps)),
            ("auto-approved", _compact(", ".join(sorted(self._always)) or "none", room)),
        ]
        rows = [[("Status", _BOLD)], []]
        rows += [[(_ljust(k, 15), _ACCENT), (v, "")] for k, v in items]
        self._out()
        for line in self._box(rows, width):
            self._out(line)

    def history(self, turns) -> None:
        if not turns:
            self._out(self._muted("No messages in this session yet."))
            return
        room = max(20, self._width() - 8)
        self._out()
        for t in turns:
            user = t.role == "user"
            who = self._style("you ".ljust(5) if user else "atom ", _ACCENT if user else _MUTED)
            self._out(who + _compact(t.content, room))

    def unknown_command(self, cmd: str) -> None:
        self._out(self._muted(f"Unknown command {cmd}. Type /help for the list."))

    def clear_screen(self) -> None:
        if self.ansi:
            self.stream.write("\033[2J\033[3J\033[H")
            self.stream.flush()

    def clear_for_start(self) -> None:
        """Wipe the visible screen so the header starts at the top, hiding the
        `atom` command that launched it. Scrollback is left alone."""
        if self.ansi:
            self.stream.write("\033[2J\033[H")
            self.stream.flush()

    def reset_session(self) -> None:
        """Forget per-session UI state (a fresh session starts clean)."""
        self._always = set()
        self._full_answer = ""
        self._ran = []
        self._touched = {}
        self._added = self._removed = 0

    def goodbye(self) -> None:
        self._out(self._muted("Goodbye.") + " " + self._gradient(self._symbol("◉", "o")))

    def interrupted(self) -> None:
        elapsed = max(0.0, time.monotonic() - self._started) if self._started else 0.0
        sep = self._separator()
        self._out()
        for line in self._progress.flush():
            self._out(self._progress_line(line))
        self._out(self._style(self._symbol("■", "x") + " Stopped", _WARN_BOLD) + self._dur(elapsed))
        if not self._ran:
            self._out("  " + self._muted("Nothing had run yet."))
            return
        done = sum(1 for _, st in self._ran if st == "done")
        failed = sum(1 for _, st in self._ran if st == "failed")
        cut_short = sum(1 for _, st in self._ran if st == "running")
        parts = [f"{_plural(len(self._ran), 'step')} ran"]
        if done:
            parts.append(f"{done} done")
        if failed:
            parts.append(f"{failed} failed")
        if cut_short:
            parts.append(f"{cut_short} cut short")
        self._out("  " + self._muted(f" {sep} ".join(parts)))
        shown = self._ran[-6:]
        if len(self._ran) > len(shown):
            self._out("  " + self._muted(f"{self._ellipsis()} +{len(self._ran) - len(shown)} earlier"))
        for label, state in shown:
            if state == "done":
                mark = self._style(self._symbol("●", "*"), self._rgb(_STEP_DOT))
            elif state == "failed":
                mark = self._style(self._symbol("↻", "~"), _WARN)
            else:
                mark = self._style(self._symbol("■", "x"), _WARN)
            tail = self._muted("  (cut short)") if state == "running" else ""
            self._out("  " + mark + " " + _compact(_terminal_text(label), self._width() - 18) + tail)
        self._print_change_summary()

    def error(self, message: str) -> None:
        cross = self._symbol("✗", "x")
        self._out()
        self._out(self._style(cross + " Couldn't complete that request", _ERR_BOLD))
        reason = _terminal_text(message or "").strip()
        if reason:
            for line in _wrap_cells(reason, width=max(20, self._width() - 2),
                                    initial_indent="  ", subsequent_indent="  "):
                self._out(line)
        self._out(self._muted("  The session is still open; you can try again."))

    # -- live working state ------------------------------------------------- #

    async def start_working(self, request: str = "") -> None:
        # Show the thinking line immediately, like Claude Code: the person should
        # never stare at a silent terminal while the model is responding.
        self._working = True
        self._paused = False
        self._visible = True
        self._started = time.monotonic()
        self._frame = 0
        self._phase = "Working"
        self._current = ""
        self._steps = []
        self._ran = []
        self._step_total = 0
        self._rendered_lines = 0
        self._progress.reset()
        self._declined = False
        self._safety_blocked = False
        self._readings_shown = ""
        self._state_changes = 0
        self._touched = {}
        self._added = 0
        self._removed = 0
        self._tool_started = 0.0
        self._cur = {}
        self._approval_wait = 0.0
        if self.ansi:
            self._hide_cursor()
            self._draw_panel()
            self._spinner_task = asyncio.create_task(self._spin())

    async def stop_working(self) -> float:
        self._working = False
        if self._spinner_task is not None:
            self._spinner_task.cancel()
            try:
                await self._spinner_task
            except asyncio.CancelledError:
                pass
            except Exception:
                self.disable_live_updates()
            self._spinner_task = None
        elapsed = max(0.0, time.monotonic() - self._started)
        self._clear_panel()
        self._show_cursor()
        return elapsed

    def pause(self) -> None:
        self._clear_panel()
        self._paused = True
        self._show_cursor()

    def resume(self) -> None:
        self._paused = False
        if self.ansi and self._working and self._visible:
            self._hide_cursor()
            self._draw_panel()

    async def _spin(self) -> None:
        while self._working:
            await asyncio.sleep(self._FRAME_DELAY)
            if self._working and self._visible and not self._paused:
                self._frame += 1
                self._draw_panel()

    def _elapsed_text(self) -> str:
        secs = max(0, int(time.monotonic() - self._started))
        return f"{secs}s" if secs < 60 else _format_duration(secs)

    def _panel_rows(self) -> list[str]:
        """One line, always: spinner + shimmering activity + elapsed + hint."""
        now = time.monotonic() - self._started
        frames = self._ORBIT_FRAMES if self.unicode else self._ASCII_FRAMES
        glyph = frames[int(now * 12) % len(frames)]
        base = self._current or self._phase
        text = _compact(_terminal_text(base), self._width() - 30)
        label = text + self._ellipsis()
        radius = 5.0
        cycle = sum(1 for _ in _cell_clusters(label)) + 2 * radius + 8          # short rest between sweeps
        pos = (now * self._SWEEP_SPEED) % cycle - radius
        steps = f"{_plural(self._step_total, 'step')} {self._separator()} " if self._step_total else ""
        retry = f"retry {self._progress.retry} {self._separator()} " if self._progress.retry else ""
        meta = f"({steps}{retry}{self._elapsed_text()} {self._separator()} ctrl+c to stop)"
        return [
            self._style(glyph, self._brand(0.1, True)) + " "
            + self._shimmer(label, pos, radius) + "  " + self._muted(meta)
        ]

    def _draw_panel(self) -> None:
        if not self.ansi or self._paused or not self._visible:
            return
        rows = self._panel_rows()
        buf: list[str] = []
        old = self._rendered_lines
        if old:
            up = old - 1
            if up:
                buf.append(f"\033[{up}A")
            buf.append("\r")
            if len(rows) < old:  # shrinking: wipe leftovers first
                buf.append("\n".join("\033[2K" for _ in range(old)))
                if up:
                    buf.append(f"\033[{up}A")
                buf.append("\r")
        buf.append("\n".join("\r\033[2K" + row for row in rows))
        self.stream.write("".join(buf))  # one write per frame: no flicker
        self.stream.flush()
        self._rendered_lines = len(rows)

    def _clear_panel(self) -> None:
        if self.ansi and self._rendered_lines:
            count = self._rendered_lines
            try:
                self.stream.write(f"\033[{count - 1}A\r" if count > 1 else "\r")
                self.stream.write("\n".join("\033[2K" for _ in range(count)))
                self.stream.write(f"\033[{count - 1}A\r" if count > 1 else "\r")
                self.stream.flush()
            except Exception:
                self.disable_live_updates()
        self._rendered_lines = 0

    def _display_path(self, raw: object) -> str:
        if not isinstance(raw, str) or not raw:
            return ""
        path = Path(raw).expanduser()
        if not path.is_absolute() and self._workspace is not None:
            path = self._workspace / path
        if self._workspace is not None:
            try:
                return str(path.resolve(strict=False).relative_to(self._workspace)) or "."
            except ValueError:
                pass
        return _shorten_home(path)

    def _abs_path(self, raw: object) -> Path | None:
        if not isinstance(raw, str) or not raw:
            return None
        path = Path(raw).expanduser()
        if not path.is_absolute() and self._workspace is not None:
            path = self._workspace / path
        return path

    def _snapshot(self, tool: str, inputs: dict) -> dict:
        """Capture what we need *before* the tool runs (tool_call fires pre-execution)."""
        info: dict = {"tool": tool, "inputs": inputs, "exists": False, "old": None}
        if tool == "filesystem_write":
            path = self._abs_path(inputs.get("path") or inputs.get("target"))
            try:
                if path is not None and path.is_file():
                    info["exists"] = True
                    if path.stat().st_size <= 400_000:
                        info["old"] = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                pass
        if tool == "filesystem_edit":
            path = self._abs_path(inputs.get("path") or inputs.get("target"))
            try:
                if path is not None and path.is_file():
                    info["exists"] = True
                    if path.stat().st_size <= 400_000:
                        # bytes -> str keeps CRLF intact (read_text would translate it)
                        info["old"] = path.read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError):
                pass
        if tool == "filesystem_delete":
            info["stat"] = self._path_stats(self._abs_path(inputs.get("path") or inputs.get("target")))
        return info

    @staticmethod
    def _human_size(n: float) -> str:
        for unit in ("B", "KB", "MB", "GB"):
            if n < 1024 or unit == "GB":
                return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
            n /= 1024
        return f"{n:.1f} GB"

    def _path_stats(self, path: Path | None) -> str:
        """Size for a file, file count + total size for a directory."""
        if path is None:
            return ""
        try:
            if path.is_symlink():
                return "symlink"
            if path.is_file():
                return self._human_size(path.stat().st_size)
            if path.is_dir():
                files = total = 0
                for root, _dirs, names in os.walk(path):
                    for name in names:
                        files += 1
                        try:
                            total += os.lstat(os.path.join(root, name)).st_size
                        except OSError:
                            pass
                        if files >= 5000:
                            return "directory, 5000+ files"
                return f"directory, {_plural(files, 'file')}, {self._human_size(total)}"
        except OSError:
            pass
        return ""

    def _record_change(self) -> None:
        """Track created/modified/deleted paths and line counts for the final summary."""
        info = self._cur
        tool = info.get("tool")
        inputs = info.get("inputs") or {}
        path = self._display_path(inputs.get("path") or inputs.get("target"))
        if not path:
            return
        if tool == "filesystem_write":
            new = inputs.get("content")
            if not isinstance(new, str):
                self._touched.setdefault(path, "modified")
                return
            new_lines = new.splitlines()
            if not info.get("exists"):
                self._touched[path] = "created"
                self._added += len(new_lines)
            else:
                if self._touched.get(path) != "created":
                    self._touched[path] = "modified"
                old = info.get("old")
                if old is not None:
                    for d in difflib.unified_diff(old.splitlines(), new_lines, lineterm="", n=0):
                        if d.startswith("+") and not d.startswith("+++"):
                            self._added += 1
                        elif d.startswith("-") and not d.startswith("---"):
                            self._removed += 1
        elif tool == "filesystem_edit":
            details = info.get("details") or {}
            if details.get("edited") is False or details.get("no_op"):
                return
            if self._touched.get(path) != "created":
                self._touched[path] = "modified"
            old_text = inputs.get("old_text")
            new_text = inputs.get("new_text")
            if isinstance(old_text, str) and isinstance(new_text, str):
                for d in difflib.unified_diff(old_text.splitlines(), new_text.splitlines(),
                                              lineterm="", n=0):
                    if d.startswith("+") and not d.startswith("+++"):
                        self._added += 1
                    elif d.startswith("-") and not d.startswith("---"):
                        self._removed += 1
        elif tool == "filesystem_delete":
            if self._touched.get(path) == "created":
                del self._touched[path]  # created and removed in one task: no net change
            else:
                self._touched[path] = "deleted"

    def _print_change_summary(self) -> None:
        if not self._touched:
            return
        sep = self._separator()
        counts = {"created": 0, "modified": 0, "deleted": 0}
        for action in self._touched.values():
            counts[action] += 1
        parts = [_plural(len(self._touched), "file") + " changed"]
        parts += [f"{n} {name}" for name, n in counts.items() if n]
        if self._added or self._removed:
            parts.append(f"+{self._added} {self._symbol(chr(0x2212), '-')}{self._removed}")
        self._out()
        self._out(self._muted(f" {sep} ".join(parts)))
        marks = {"created": ("+", _OK), "modified": ("~", _WARN),
                 "deleted": (self._symbol(chr(0x2212), "-"), _ERR)}
        for i, (path, action) in enumerate(self._touched.items()):
            if i >= 10:
                self._out("  " + self._muted(f"{self._ellipsis()} +{len(self._touched) - 10} more"))
                break
            mark, code = marks[action]
            self._out("  " + self._style(mark, code) + " " + self._fit(path))

    def _add_step(self, label: str) -> None:
        self._current = label
        self._steps.append((label, "running"))
        self._ran.append([label, "running"])
        self._step_total += 1
        if len(self._steps) > 12:
            self._steps = self._steps[-12:]

    def _emit_lines(self, lines: list[str]) -> None:
        """Print permanent lines above the live spinner with a single redraw."""
        live = self.ansi and self._visible and not self._paused and self._rendered_lines
        if live:
            self._clear_panel()
        for line in lines:
            self._out(line)
        if live:
            self._draw_panel()

    def _emit_line(self, line: str) -> None:
        self._emit_lines([line])

    # -- step results ------------------------------------------------------- #

    _PREVIEW_MAX = 8

    @staticmethod
    def _clean_lines(text: str) -> tuple[list[str], bool]:
        truncated = "[output truncated]" in text
        text = text.replace("[output truncated]", "")
        text = _ANSI_SEQ.sub("", text).replace("\r", "").replace("\t", "    ")
        lines = [_terminal_text(line).rstrip() for line in text.split("\n")]
        while lines and not lines[-1]:
            lines.pop()
        return lines, truncated

    def _more(self, hidden: int) -> str:
        return self._muted(f"{self._ellipsis()} +{_plural(hidden, 'more line')}")

    def _fit(self, text: str) -> str:
        limit = max(20, self._width() - 10)
        return text if _cell_width(text) <= limit else _take_cells(text, limit - 1) + self._ellipsis()

    def _write_detail(self) -> tuple[str, list[str]]:
        info = self._cur
        new = info.get("inputs", {}).get("content")
        if not isinstance(new, str):
            return "Wrote file", []
        new_lines = new.splitlines()
        old = info.get("old")
        if not info.get("exists"):
            n = len(new_lines)
            body = [self._muted(f"{i:>3}  ") + self._fit(line)
                    for i, line in enumerate(new_lines[:self._PREVIEW_MAX], 1)]
            if n > self._PREVIEW_MAX:
                body.append(self._more(n - self._PREVIEW_MAX))
            return f"Wrote {_plural(n, 'line')} (+{n})", body
        if old is None:
            return "Overwrote file", []
        diff = list(difflib.unified_diff(old.splitlines(), new_lines, lineterm="", n=1))
        added = sum(1 for d in diff if d.startswith("+") and not d.startswith("+++"))
        removed = sum(1 for d in diff if d.startswith("-") and not d.startswith("---"))
        if not diff:
            return "No changes (content identical)", []
        minus = self._symbol("\u2212", "-")
        body: list[str] = []
        for d in diff[2:]:  # skip ---/+++ headers
            if len(body) >= self._PREVIEW_MAX:
                break
            if d.startswith("@@"):
                body.append(self._muted(d))
            elif d.startswith("+"):
                body.append(self._style("+ " + self._fit(d[1:]), _OK))
            elif d.startswith("-"):
                body.append(self._style(minus + " " + self._fit(d[1:]), _ERR))
            else:
                body.append(self._muted("  " + self._fit(d[1:])))
        rest = len(diff) - 2 - len(body)
        if rest > 0:
            body.append(self._more(rest))
        return f"Updated {self._separator()} +{added} {minus}{removed}", body

    def _edit_detail(self) -> tuple[str, list[str]]:
        """Summary + diff of just the replaced snippet for a filesystem_edit."""
        info = self._cur
        inputs = info.get("inputs", {})
        old_text = inputs.get("old_text")
        new_text = inputs.get("new_text")
        if not isinstance(old_text, str) or not isinstance(new_text, str):
            return "Edited file", []
        if old_text == new_text:
            return "No changes (content identical)", []
        line_no = None
        base = info.get("old")
        if isinstance(base, str):
            idx = base.find(old_text)
            if idx >= 0:
                line_no = base.count("\n", 0, idx) + 1
        diff = [d for d in difflib.unified_diff(old_text.splitlines(), new_text.splitlines(),
                                                lineterm="", n=0)
                if not d.startswith(("---", "+++", "@@"))]
        added = sum(1 for d in diff if d.startswith("+"))
        removed = sum(1 for d in diff if d.startswith("-"))
        minus = self._symbol("\u2212", "-")
        body: list[str] = []
        if line_no is not None:
            body.append(self._muted(f"line {line_no}"))
        shown = 0
        for d in diff[:self._PREVIEW_MAX]:
            if d.startswith("+"):
                body.append(self._style("+ " + self._fit(d[1:]), _OK))
            else:
                body.append(self._style(minus + " " + self._fit(d[1:]), _ERR))
            shown += 1
        if len(diff) > shown:
            body.append(self._more(len(diff) - shown))
        return f"Edited {self._separator()} +{added} {minus}{removed}", body

    def _step_detail(self, state: str, data: dict) -> tuple[str, list[str], str]:
        """Return (summary, preview lines, colour code) for the finished step."""
        tool = self._cur.get("tool", "")
        output = str(data.get("output") or "")
        error = str(data.get("error") or "")
        details = data.get("details") if isinstance(data.get("details"), dict) else {}
        lines, truncated = self._clean_lines(output)

        if state == "failed":
            if "did not approve" in error.casefold():
                return "Declined by you", [], _WARN
            reason = _compact(error, 200) if error else "No error message was returned"
            body = [self._muted(self._fit(l)) for l in lines[-6:]] if tool == "shell" else []
            return f"Failed {self._separator()} {reason}", body, _WARN

        if tool == "filesystem_read":
            n = len(lines)
            return f"Read {_plural(n, 'line')}" + (" (truncated)" if truncated else ""), [], ""
        if tool == "filesystem_write":
            summary, body = self._write_detail()
            return summary, body, ""
        if tool == "filesystem_edit":
            if details.get("no_op"):
                return "Already up to date", [], ""
            summary, body = self._edit_detail()
            return summary, body, ""
        if tool == "filesystem_delete":
            stat = self._cur.get("stat")
            return "Removed" + (f" {self._separator()} {stat}" if stat else ""), [], ""
        if tool == "shell":
            code = next((details[k] for k in ("exit_code", "returncode", "exit") if k in details), None)
            head = f"Exit {code}" if code is not None else "Done"
            if not lines:
                return f"{head} {self._separator()} no output", [], ""
            shown = lines[:self._PREVIEW_MAX]
            body = [self._muted(self._fit(l)) for l in shown]
            if len(lines) > len(shown):
                body.append(self._more(len(lines) - len(shown)))
            return head, body, ""
        if lines:
            return _compact(lines[0], 80) + (f" (+{len(lines) - 1})" if len(lines) > 1 else ""), [], ""
        return "Done", [], ""

    def _finish_step(self, state: str, data: dict | None = None, update: Update | None = None) -> None:
        """Commit the current step to the scrollback: head line, result line, preview."""
        if not self._steps:
            return
        label, _ = self._steps[-1]
        self._steps[-1] = (label, state)
        if self._ran:
            self._ran[-1][1] = state
        if update is not None and update.quiet and state != "failed":
            self._current = ""  # a one-line lookup: its verified result is printed when it is verified
            return
        failure = update.failure if update is not None and state == "failed" else None
        took = max(0.0, time.monotonic() - self._tool_started - self._approval_wait)
        clock = "  " + self._muted(_format_duration(took)) if took >= 0.5 else ""
        text = _compact(_terminal_text(label), self._width() - 14)
        wrapped = _wrap_cells(_compact(failure, 400), width=max(20, self._width() - 6)) if failure else []
        if failure:
            dot = self._style(self._symbol("\u21bb", "~"), _WARN)
            head = dot + " " + self._style(wrapped[0], _WARN) + clock
        elif state == "failed":
            dot = self._style(self._symbol("\u21bb", "~"), _WARN)
            head = dot + " " + self._muted(text) + clock
        else:
            dot = self._style(self._symbol("\u25cf", "*"), self._rgb(_STEP_DOT))
            head = dot + " " + text + clock
        lines = [head] + ["  " + self._style(extra, _WARN) for extra in wrapped[1:3]]
        try:
            summary, body, code = self._step_detail(state, data or {})
        except Exception:  # never let detail rendering break the run
            summary, body, code = "", [], ""
        if failure:
            summary = ""  # the head already says what failed and why; the output tail stays below
        if summary:
            elbow = self._muted(self._symbol("\u23bf", "|_"))
            lines.append("  " + elbow + " " + (self._style(self._fit(summary), code) if code else self._fit(summary)))
        if summary or failure:
            lines += ["      " + b for b in body]
        self._emit_lines(lines)
        self._current = ""

    def _progress_line(self, line: Line) -> str:
        text = _compact(line.text, self._width() - 6)
        if line.tone == "ok":
            return self._style(self._symbol("\u2713", "+"), _OK_BOLD) + " " + text
        return self._muted(text)

    def on_event(self, event: AgentEvent) -> None:
        data = event.data if isinstance(getattr(event, "data", None), dict) else {}
        kind = event.kind
        if kind == "tool_call":
            # Fires before the tool runs, so capture what the result will need.
            self._tool_started = time.monotonic()
            self._approval_wait = 0.0
            self._cur = self._snapshot(
                str(data.get("tool") or event.message.partition(":")[0]).casefold(),
                data.get("input") if isinstance(data.get("input"), dict) else {})
        # Status text comes from the real event and the tool's typed input, never from model prose.
        update = self._progress.on_event(
            kind, event.message, data, exists=self._cur.get("exists") if kind == "tool_call" else None)
        if update.lines and self._visible:
            self._emit_lines([self._progress_line(line) for line in update.lines])
        if kind == "tool_call":
            self._phase = "Working"
            if update.announce and not self.ansi and self._visible:
                self._out(self._muted((update.live or "") + self._ellipsis()))
            self._add_step(update.live or "Working")
        elif kind == "tool_result":
            error = str(data.get("error") or "")
            if "did not approve" in error.casefold():
                self._declined = True
                self._finish_step("failed", data)
            elif data.get("risk") == "BLOCKED":
                self._safety_blocked = True
                self._finish_step("failed", data)
            elif data.get("ok"):
                if isinstance(data.get("details"), dict):
                    self._cur["details"] = data["details"]
                self._finish_step("done", data, update)
                try:
                    self._record_change()
                except Exception:
                    pass
                if data.get("risk") not in {"READ_ONLY", "BLOCKED"} and not (
                    self._cur.get("tool") == "filesystem_edit"
                    and (data.get("details") or {}).get("no_op")
                ):
                    self._state_changes += 1
            else:
                self._finish_step("failed", data, update)
            self._phase = "Working"
        elif kind == "observation":
            # A verified, read-only fact shown as soon as a tool returns it. Display only: it must
            # not disturb the spinner, and it stays in the scrollback.
            detail = _compact(_terminal_text(event.message), max(20, self._width() - 30))
            if detail:
                self._emit_line(
                    self._style(self._symbol("\u25c6", ">"), _OK_BOLD) + " Verified observation "
                    + self._muted(f"{self._separator()} {detail}"))
        elif kind == "readings":
            # The finished checklist's verified readings, printed before the model is asked for its
            # verdict. Display only: the spinner continues. final() drops this text from the answer
            # so the readings appear once.
            text = _terminal_text(event.message).replace("\r", "").strip()
            if text and self._visible:
                width = max(20, self._width() - 6)
                body = ["    " + line for line in self._render_answer(text, width)]
                self._emit_lines([self._style(self._symbol("\u25c6", ">"), _OK_BOLD) + " Verified readings"] + body)
                self._readings_shown = text
        elif kind == "permission_request":
            self._paused = True
        elif kind in {"tool_rejected", "model_error", "verification_failed"}:
            # Automatic retries stay on the status line (the tracker counts them); nothing is printed.
            if update.live:
                self._current = update.live
        elif kind == "verified":
            self._phase = "Verifying"
            if self._visible and not update.handled:
                detail = _compact(_terminal_text(str(
                    data.get("detail") or data.get("summary") or event.message or "")), 100)
                self._emit_line(
                    self._style(self._symbol("\u2713", "+"), _OK_BOLD) + " Verified"
                    + (" " + self._muted(f"{self._separator()} {detail}") if detail else ""))

        if self.ansi and self._working and self._visible and not self._paused:
            self._draw_panel()

    def disable_live_updates(self) -> None:
        """Keep a presentation failure from changing the agent's task outcome."""
        self._visible = False
        self._paused = True
        self._show_cursor()

    def _approval_summary(self, tool: str, inputs: dict) -> str:
        raw = inputs.get("path") or inputs.get("target")
        target = self._display_path(raw)
        if tool == "filesystem_write":
            if not target:
                return "Write to a protected file"
            p = self._abs_path(raw)
            try:
                exists = bool(p and p.is_file())
            except OSError:
                exists = False
            return f"{'Update existing file' if exists else 'Create new file'} {target}"
        if tool == "filesystem_edit":
            return f"Edit existing file {target}" if target else "Edit a protected file"
        if tool == "filesystem_delete":
            if not target:
                return "Delete the requested item"
            stat = self._path_stats(self._abs_path(raw))
            return f"Delete {target}" + (f" ({stat})" if stat else "")
        if tool == "shell":
            command = _terminal_text(str(inputs.get("command") or ""))
            return f"Run: {command}" if command else "Run a system command"
        return f"Change {target}" if target else "Perform the requested system operation"

    def _approval_preview(self, tool: str, inputs: dict) -> list[str]:
        """Content (new file) or diff (existing file) shown under the approval box."""
        if tool not in {"filesystem_write", "filesystem_edit"}:
            return []
        saved = self._cur
        self._PREVIEW_MAX = 20
        try:
            self._cur = self._snapshot(tool, inputs)
            head, body = (self._edit_detail() if tool == "filesystem_edit"
                          else self._write_detail())
            return [self._muted(head)] + body
        except Exception:
            return []
        finally:
            self._cur = saved
            del self._PREVIEW_MAX

    def _explain(self, tool: str, inputs: dict, reason: str) -> None:
        self._out(self._muted(f"  tool:   {tool}"))
        self._out(self._muted(f"  reason: {_compact(_terminal_text(reason), 400) or '(none given)'}"))
        for key, value in inputs.items():
            self._out(self._muted(f"  {key}: {_compact(_terminal_text(str(value)), 300)}"))

    def approval(self, tool: str, inputs: dict, reason: str = "") -> bool:
        if tool in self._always and tool != "shell":   # every shell command needs its own approval
            self._emit_line(self._muted(f"{self._symbol('✓', '+')} auto-approved ({tool}, this session)"))
            return True
        asked = time.monotonic()
        try:
            return self._approval(tool, inputs, reason)
        finally:
            self._approval_wait += time.monotonic() - asked

    def _show_approval(self, tool: str, inputs: dict, reason: str = "") -> None:
        width = min(self._width(), 72)
        rows = [[(f"{self._symbol('⚠', '!')} Approval required", _WARN_BOLD)], []]
        command = _terminal_text(str(inputs.get("command") or "")) if tool == "shell" else ""
        if command.strip():
            # Show the whole command: keep its text and line breaks, hard-wrapping
            # only lines that are wider than the box.
            room = width - 4
            rows.append([("Run:", "")])
            for line in command.expandtabs(4).split("\n"):
                rows += [[(piece, "")] for piece in _chunk_cells(line, room)] or [[]]
        else:
            summary = _compact(self._approval_summary(tool, inputs), 400)
            rows += [[(l, "")] for l in _wrap_cells(summary, width=width - 4, break_long_words=True) or [""]]
        why = _compact(_terminal_text(reason or ""), 300)
        if why:
            rows.append([])
            rows += [[("Why: " + l if i == 0 else l, "2")]
                     for i, l in enumerate(_wrap_cells(why, width=width - 9) or [""])]
        self._out()
        for line in self._box(rows, width, edge_code=_WARN):
            self._out(line)
        for line in self._approval_preview(tool, inputs):
            self._out("  " + line)

    def _approval(self, tool: str, inputs: dict, reason: str = "") -> bool:
        self.pause()
        self._show_approval(tool, inputs, reason)
        choices = ("[y]es / [n]o / [e]xplain / [m]odify" if tool == "shell"
                   else "[y]es / [n]o / [a]lways / [e]xplain")
        prompt = self._style("Allow this operation?", _WARN_BOLD) + self._muted(f" {choices} ")
        approved = False
        while True:
            try:
                _flush_stdin()  # keys typed while Atom was working must not answer this prompt
                answer = input(self._readline_safe(prompt)).strip().casefold()
            except (EOFError, KeyboardInterrupt):
                self._out()
                break
            if answer in {"y", "yes"}:
                approved = True
                break
            if answer in {"a", "always"}:
                if tool == "filesystem_delete":
                    self._out(self._muted("  Deletes are never auto-approved."))
                    continue
                if tool == "shell":
                    self._out(self._muted("  Shell commands are never auto-approved."))
                    continue
                self._always.add(tool)
                approved = True
                break
            if answer in {"e", "explain"}:
                self._explain(tool, inputs, reason)
                continue
            if answer in {"m", "modify"} and tool == "shell":
                try:
                    new = input(self._readline_safe(self._muted("New command: "))).strip()
                except (EOFError, KeyboardInterrupt):
                    self._out()
                    break
                if new:
                    # Show the edited command in full and require a fresh "y" for it.
                    inputs["command"] = new
                    self._show_approval(tool, inputs, reason)
                continue
            break
        self.resume()
        return approved

    # -- final result ------------------------------------------------------- #

    def _inline(self, piece: str) -> str:
        if self.color:
            piece = _BOLD_RE.sub(lambda m: self._style(m.group(1), _BOLD), piece)
            piece = _CODE_RE.sub(lambda m: self._style(m.group(1), _CYAN), piece)
        return piece

    @staticmethod
    def _plain(text: str) -> str:
        text = _LINK_RE.sub(lambda m: f"{m.group(1)} ({m.group(2)})", text)
        return _BOLD_RE.sub(r"\1", text).replace("`", "")

    def _render_table(self, rows: list[str], inner: int) -> list[str]:
        parsed: list[list[str]] = []
        for r in rows:
            cells = [self._plain(c.strip()) for c in r.strip().strip("|").split("|")]
            if any(cells) and all(_TABLE_SEP_RE.match(c) for c in cells if c):
                continue
            parsed.append(cells)
        if not parsed:
            return []
        ncols = max(len(r) for r in parsed)
        parsed = [r + [""] * (ncols - len(r)) for r in parsed]
        widths = [max(_cell_width(r[i]) for r in parsed) for i in range(ncols)]
        avail = inner - 3 * (ncols - 1)
        while sum(widths) > avail:
            i = widths.index(max(widths))
            if widths[i] <= 6:
                break
            widths[i] -= 1
        bar = self._muted(f" {self._symbol('│', '|')} ")

        def fmt(cells: list[str], style: str = "") -> str:
            return bar.join(self._style(_ljust(_compact(c, w), w), style) for c, w in zip(cells, widths))

        out = [fmt(parsed[0], _BOLD)]
        if len(parsed) > 1:
            out.append(self._muted(self._symbol("\u2500", "-") * min(inner, sum(widths) + 3 * (ncols - 1))))
        out += [fmt(r) for r in parsed[1:]]
        return out

    def _render_answer(self, text: str, inner: int) -> list[str]:
        """Wrap and lightly style the answer (markdown-lite)."""
        out: list[str] = []
        in_fence = False
        gutter = self._style(self._symbol("\u2502", "|"), self._rgb(_FRAME))
        raw_lines = text.splitlines()
        i = 0

        def is_row(s: str) -> bool:
            s = s.strip()
            return len(s) > 2 and s.startswith("|") and s.endswith("|")

        while i < len(raw_lines):
            raw = raw_lines[i]
            i += 1
            stripped = raw.strip()
            if stripped.startswith("```"):
                in_fence = not in_fence
                lang = stripped[3:].strip()
                if in_fence and lang:
                    out.append(self._muted(f"{self._symbol('╌', '-')} {lang}"))
                continue
            if in_fence:
                out.append(f"{gutter} {raw}")
                continue
            if is_row(raw):
                block = [raw]
                while i < len(raw_lines) and is_row(raw_lines[i]):
                    block.append(raw_lines[i])
                    i += 1
                out += self._render_table(block, inner)
                continue
            if _HRULE_RE.match(raw):
                out.append(self._muted(self._symbol("\u2500", "-") * min(inner, 40)))
                continue
            heading = re.match(r"^#{1,6}\s+(.*)$", raw)
            if heading:
                out.append(self._style(self._plain(heading.group(1)), _ACCENT))
                continue
            quote = re.match(r"^\s*>+\s?(.*)$", raw)
            if quote:
                qbar = self._muted(self._symbol("\u258e", "|") + " ")
                for piece in _wrap_cells(self._plain(quote.group(1)), width=max(10, inner - 2),
                                         break_long_words=False, break_on_hyphens=False) or [""]:
                    out.append(qbar + self._inline(piece))
                continue
            body = _LINK_RE.sub(lambda m: f"{m.group(1)} ({m.group(2)})", raw)
            hang = re.match(r"\s*", body).group(0)
            bullet = re.match(r"^(\s*)[-*+]\s+(.*)$", body)
            numbered = re.match(r"^(\s*)(\d+[.)])\s+(.*)$", body)
            if bullet:
                body = f"{bullet.group(1)}{self._symbol('•', '*')} {bullet.group(2)}"
                hang = bullet.group(1) + "  "
            elif numbered:
                body = f"{numbered.group(1)}{numbered.group(2)} {numbered.group(3)}"
                hang = numbered.group(1) + " " * (_cell_width(numbered.group(2)) + 1)
            pieces = _wrap_cells(body, width=inner, subsequent_indent=hang,
                                 break_long_words=False, break_on_hyphens=False,
                                 drop_whitespace=True, replace_whitespace=False) or [""]
            out += [self._inline(p) for p in pieces]
        return out

    def _display_answer(self, answer: str) -> str:
        original = _terminal_text(answer).replace("\r", "")
        text = _SHA256_RE.sub("[hash omitted]", original)
        limit = 2400
        if self._interactive and text != original:
            self._full_answer = original   # keep the unmasked answer for /more
        if self._interactive and len(text) > limit:
            self._full_answer = original
            text = text[:limit].rstrip() + self._ellipsis() + " (shortened - type /more for the full answer)"
        return text

    def show_full(self) -> None:
        """Print the complete last answer that _display_answer shortened."""
        if not self._full_answer:
            self._out(self._muted("Nothing was shortened."))
            return
        self._out()
        for line in self._render_answer(self._full_answer, self._width() - 2):
            self._out("  " + line)

    def _blocked_message(self, answer: str) -> str:
        if self._declined:
            return "Approval was declined. No changes were made."
        text = _terminal_text(answer)
        text = re.sub(r"(?i)^I blocked [\w-]+ for safety:\s*",
                      "Atom won't perform this operation because ", text)
        text = re.sub(r"(?i)\.?\s*I stopped without retrying it\.?$", ".", text).strip()
        replacements = {
            "filesystem_delete": "deletion",
            "filesystem_write": "file changes",
            "filesystem_edit": "file edits",
            "filesystem_read": "file access",
            "package_inspect": "package inspection",
            "desktop_defaults": "default application lookup",
            "process_inspect": "process inspection",
            "system_inspect": "system inspection",
        }
        for old, new in replacements.items():
            text = text.replace(old, new)
        return self._display_answer(text)

    def _say(self, lines: list[str], glyph: str, glyph_code: str) -> None:
        """First line gets the status glyph; the rest hang under the text."""
        for i, line in enumerate(lines or [""]):
            lead = self._style(glyph, glyph_code) if i == 0 else " " * _cell_width(glyph)
            self._out(lead + " " + line)

    def _dur(self, elapsed: float) -> str:
        return " " + self._muted(f"{self._separator()} {_format_duration(elapsed)}") if elapsed >= 1 else ""

    def final(self, status: str, answer: str, elapsed: float) -> None:
        self._full_answer = ""
        result = self._progress.take_result()
        if status == "verified" and result is not None:
            # A standalone lookup: the verified answer is the whole result, shown once. The full
            # sentence (with the desktop ID) stays in the session history, the audit trail and /more.
            self._out()
            self._out(self._progress_line(result) + self._dur(elapsed))
            self._full_answer = _terminal_text(answer).replace("\r", "")
            self._print_change_summary()
            return
        for line in ((result,) if result is not None else ()) + self._progress.flush():
            self._out(self._progress_line(line))  # a verified result stays visible whatever happened next
        shown, self._readings_shown = self._readings_shown, ""
        remainder = answer.strip()
        if shown and remainder.startswith(shown):
            # The readings are already on screen; print only what follows them.
            self._final_body(status, remainder[len(shown):].strip(), elapsed, readings_shown=True)
            if status != "answered":
                self._print_change_summary()
            return
        self._final_body(status, answer, elapsed)
        if status != "answered":
            self._print_change_summary()

    def _final_body(self, status: str, answer: str, elapsed: float, readings_shown: bool = False) -> None:
        check = self._symbol("\u2713", "+")
        warn = self._symbol("\u26a0", "!")
        cross = self._symbol("\u2717", "x")
        stop = self._symbol("\u25a0", "x")
        dur = self._dur(elapsed)
        body = self._display_answer(answer).strip()
        text_width = self._width() - 2
        self._out()

        if status == "answered":
            lines = self._render_answer(body, text_width) if body else []
            self._say(lines, self._symbol("\u25c9", "o"), self._brand(0.15, True))
            return

        if status == "verified":
            self._out(self._style(f"{check} Completed", _OK_BOLD) + dur)
            for line in (self._render_answer(body, text_width) if body else []):
                self._out("  " + line)
            return

        if status == "blocked" and self._declined:
            self._out(self._style(f"{warn} Approval declined", _WARN_BOLD) + dur)
            message = ("An earlier approved operation already succeeded."
                       if self._state_changes else "No changes were made.")
            self._out("  " + self._muted(message))
            return

        if status == "blocked" and self._safety_blocked:
            self._out(self._style(f"{warn} Action blocked", _WARN_BOLD) + dur)
            for line in self._render_answer(self._blocked_message(answer), text_width):
                self._out("  " + line)
            return

        if status == "blocked":
            title, color = f"{cross} Couldn't verify the requested result", _ERR_BOLD
        elif status == "provider_error":
            title, color = f"{cross} Couldn't reach the model", _ERR_BOLD
            hint = "Check the model provider connection, then try again."
            body = f"{body}\n{hint}" if readings_shown and body else hint
        elif status == "model_timeout":
            title, color = f"{warn} Model timed out, task not complete", _WARN_BOLD
        elif status == "interrupted":
            self._out(self._style(f"{stop} Stopped", _WARN_BOLD) + dur)
            return
        else:
            title, color = f"{cross} Couldn't complete the task", _ERR_BOLD

        self._out(self._style(title, color) + dur)
        for line in self._render_answer(body, text_width):
            self._out("  " + line)
