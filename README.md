# Atom

A local personal assistant for your Linux terminal. Ask it to draft a message, sort out your plans, or make sense of the mess you just pasted. It runs on Ollama and keeps your chats on your machine. Your questionable plans are your business.

## Start

You’ll need Git, Python 3.10+, SQLite 3.35+, and Ollama. If Ollama isn’t running, start it with `ollama serve` in another terminal.

```sh
git clone https://github.com/Oddpin/atom.git
cd atom
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
ollama pull qwen3:14b
```

Type `atom` to start. Once the model is downloaded and setup is done, it works offline.

Still a work in progress. The README got here first.
