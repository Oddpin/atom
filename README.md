# Atom

Atom is a terminal chat app for Linux. It streams replies from a local Ollama model and saves conversations on your machine. Once the model and dependencies are installed, you can chat offline.

## Run it

You'll need Git, Python 3.10+, SQLite 3.35+, and Ollama. Start Ollama with `ollama serve` if it isn't already running.

```sh
git clone https://github.com/DhruvCodess/atom-terminal.git
cd atom-terminal
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
ollama pull qwen3:14b
atom
```

## Using Atom

- Send a message to start a saved chat. Type `/new` to start another.
- Press **←** in an empty input to browse saved chats by date.
- Use `/rename New title` to rename the current chat or `/delete` to remove it.
- Press **/** for shortcuts or **F1** for keybindings.

Chats live in `~/.local/share/atom/chats.sqlite3`, or under `$XDG_DATA_HOME/atom/` if configured. You can run multiple Atom sessions, with each saved chat open in one terminal at a time.

Atom is an early chat prototype. File tools and web search are planned.
