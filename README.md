# Atom

Local AI chat for your Linux terminal. Replies stream from Ollama, chats stay on your machine, and yes, the terminal needed another app.

## Run it

You’ll need Git, Python 3.10+, SQLite 3.35+, and Ollama. If Ollama isn’t running, start it with `ollama serve` in another terminal.

```sh
git clone https://github.com/Oddpin/atom.git
cd atom
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
ollama pull qwen3:14b
atom
```

Once setup is done, you can chat offline.

## Get around

| Key or command | What it does |
| --- | --- |
| **←** on an empty prompt | Browse saved chats |
| `/new` | Start a fresh chat |
| `/rename New title` | Give the current chat a better name |
| `/delete` | Delete the current chat |
| **/** or **F1** | Show commands or keybindings |

Chats are saved in `~/.local/share/atom/chats.sqlite3` by default. If you set `XDG_DATA_HOME`, look in its `atom/` directory.

Atom is an early prototype. File tools and web search are on the list.
