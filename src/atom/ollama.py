"""Ollama chat requests and streaming."""

from __future__ import annotations

import json
import threading
from urllib.request import Request, urlopen

from .text import _terminal_text


def _local_preview_reply(model: str, messages: list[dict[str, str]], *,
                         title_request: bool = False, on_text=None,
                         cancelled: threading.Event | None = None) -> str:
    payload = {
        "model": model,
        "messages": messages,
        "stream": on_text is not None,
        "think": False,
        "options": {"num_predict": 32 if title_request else -1},
    }
    request = Request(
        "http://127.0.0.1:11434/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urlopen(request, timeout=60) as response:
        if on_text is None:
            content = json.load(response)["message"]["content"]
        else:
            chunks = []
            for line in response:
                if cancelled is not None and cancelled.is_set():
                    return ""
                if not line.strip():
                    continue
                event = json.loads(line)
                if event.get("error"):
                    raise ValueError(event["error"])
                chunk = event.get("message", {}).get("content", "")
                if chunk:
                    chunks.append(chunk)
                    on_text("".join(chunks))
                if event.get("done"):
                    if event.get("done_reason") == "length":
                        raise ValueError("Ollama reached its generation limit before finishing.")
                    break
            else:
                raise ValueError("Ollama disconnected before finishing.")
            content = "".join(chunks)
    if not isinstance(content, str) or not _terminal_text(content).strip():
        raise ValueError("Ollama returned an empty reply. Try sending your message again.")
    return content
