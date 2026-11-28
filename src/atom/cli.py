"""Atom command entry point."""

import functools
import os
import sys
from pathlib import Path

from .text import _compact, _terminal_text
from .chats import _ChatStore, _save_chat_reply
from .ollama import _local_preview_reply
from .ui import TerminalUI, _HAS_PTK


def main() -> None:
    ui = TerminalUI()
    model = "qwen3:14b"
    ui.set_model_chain([{"provider": "ollama", "model": model, "ready": True}])
    alternate_screen = ui.ansi and sys.stdin.isatty()
    data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    store = _ChatStore(data_home / "atom" / "chats.sqlite3")
    ui.chat_store = store
    try:
        if alternate_screen:
            ui.stream.write("\033[?1049h")
            ui.clear_for_start()
        preview_messages: list[str] | None = [] if alternate_screen and _HAS_PTK else None
        if preview_messages is None:
            ui.header(Path.cwd())
        else:
            ui.set_workspace(Path.cwd())
            ui._interactive = True
        while True:
            request = ui.read_request(preview_messages=preview_messages)
            if preview_messages is not None and request.strip() == "/new":
                store.set_lock(None)
                ui.chat_id = None
                preview_messages.clear()
                continue
            command, _, argument = request.strip().partition(" ")
            if command == "/delete":
                notice = "Use /delete by itself." if argument else "Open Atom’s interactive chat to delete a chat."
                if preview_messages is not None:
                    preview_messages.extend(["", ui._muted("  " + notice), ""])
                    continue
                ui._out(notice)
                break
            if command == "/rename":
                title = _compact(_terminal_text(argument), 48)
                if not title:
                    notice = "Usage: /rename New title"
                elif ui.chat_id is None:
                    notice = "Send a message before renaming this chat."
                else:
                    store.rename(ui.chat_id, title)
                    notice = f"Renamed to {title}."
                if preview_messages is None:
                    ui._out(notice)
                    if not alternate_screen:
                        break
                else:
                    preview_messages.extend(["", ui._muted("  " + notice), ""])
                continue
            if request.strip():
                ui.chat_id, turn_id = store.submit(ui.chat_id, request)
                if preview_messages is not None:
                    preview_messages.extend(ui._preview_prompt(request))
                messages = []
                for turn in store.turns(ui.chat_id, 29, before=turn_id):
                    if turn["state"] == "answered":
                        messages.extend([
                            {"role": "user", "content": turn["prompt"]},
                            {"role": "assistant", "content": turn["answer"]},
                        ])
                messages.append({"role": "user", "content": request})
                ui.show_reply(preview_messages, functools.partial(_local_preview_reply, model, messages),
                              save=functools.partial(_save_chat_reply, store, ui.chat_id, turn_id, model, request))
            if not alternate_screen:
                break
    except (EOFError, KeyboardInterrupt):
        ui._interrupt_preview_turn()
        print()
    finally:
        store.set_lock(None)
        store.db.close()
        if alternate_screen:
            ui.stream.write("\033[?1049l")
            ui.stream.flush()


if __name__ == "__main__":
    main()
