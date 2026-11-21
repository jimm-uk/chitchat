"""
Backend for the chitchat Vim plugin. Vim runs this as a job and talks to it in
JSON, one object per line.

Vim sends:
  {"cmd": "chat", "text": "...", "file": {...} | null, "selection": {...} | null}
  {"cmd": "command", "text": "/list"}
  {"cmd": "key", "key": "..."}          save an API key in the Keychain
where file is {"name", "filetype", "lines", "cursor", "modified"} and selection
is {"start", "end"} (1-based, inclusive, lines of that file).
SIGINT interrupts the reply in progress.

The backend answers with {"type": ...}:
  ready {model, models} · model {model} · state {text} · info {level, text}
  · start · chunk {text} · done {interrupted} · cancelled (no reply is coming)
model is the label of the model in use (sent again whenever it may have changed),
models the local MLX model names, state "" or what it's busy with (e.g. loading).

Author: Jim Morrish
License: MIT
"""

import atexit
import json
import os
import signal
import sys

import chitchat_core as core

MAX_CONTEXT = int(os.getenv("CHITCHAT_MAX_CONTEXT", 24000))  # characters of file sent

SYSTEM_PROMPT = """You are a pair programmer working with the user inside the Vim editor.
You can see the file they are editing, with line numbers added (the numbers are not
part of the file). Be concise and practical: explain, review, debug and suggest
improvements, referring to line numbers where it helps.
When you propose a code change, put the complete replacement code in a fenced code
block, without line numbers. If the user attached a selection, a single code block
in your reply should be a drop-in replacement for exactly the selected lines,
keeping their indentation."""

out = sys.stdout


def send(**msg):
    out.write(json.dumps(msg) + "\n")
    out.flush()


def info(text, level="info"):
    send(type="info", level=level, text=text)


def numbered(lines, lo, hi):
    width = len(str(hi))
    return "\n".join(f"{i:>{width}}  {lines[i - 1]}" for i in range(lo, hi + 1))


def visible_range(lines, centre):
    """The whole file if it fits in MAX_CONTEXT, else the lines around `centre`."""
    n = len(lines)
    if sum(len(s) + 1 for s in lines) <= MAX_CONTEXT:
        return 1, n
    lo = hi = max(1, min(centre, n))
    used = len(lines[lo - 1])
    while lo > 1 or hi < n:
        grew = False
        for side in ("up", "down"):
            i = lo - 1 if side == "up" else hi + 1
            if 1 <= i <= n and used + len(lines[i - 1]) + 1 <= MAX_CONTEXT:
                used += len(lines[i - 1]) + 1
                lo, hi = (i, hi) if side == "up" else (lo, i)
                grew = True
        if not grew:
            break
    return lo, hi


def file_context(f, sel):
    """System-prompt text describing the file being edited. Nothing for a
    private file: then only the selected lines are sent (see question)."""
    if not f or not f.get("lines") or f.get("private"):
        return ""
    lines, name = f["lines"], f.get("name") or "[No Name]"
    ft = f.get("filetype") or ""
    centre = (sel["start"] + sel["end"]) // 2 if sel else f.get("cursor", 1)
    lo, hi = visible_range(lines, centre)
    shown = "" if (lo, hi) == (1, len(lines)) else f" Showing lines {lo}-{hi} only."
    unsaved = " It has unsaved changes." if f.get("modified") else ""
    return (f"\n\nThe user is editing `{name}` ({ft or 'plain text'}, {len(lines)} lines), "
            f"cursor on line {f.get('cursor', 1)}.{unsaved}{shown}\n\n"
            f"```{ft}\n{numbered(lines, lo, hi)}\n```")


def question(text, f, sel):
    """The user's message, with the selected lines quoted if there are any."""
    if not (f and sel):
        return text
    picked = "\n".join(f["lines"][sel["start"] - 1:sel["end"]])
    return (f"Selected lines {sel['start']}-{sel['end']} of `{f.get('name') or '[No Name]'}`:\n"
            f"```{f.get('filetype') or ''}\n{picked}\n```\n\n{text}")


def ensure_server(backend):
    """Start the MLX server if needed. False if it couldn't be."""
    try:
        backend.ensure()
        return True
    except RuntimeError as e:
        info(str(e), "error")
    except KeyboardInterrupt:
        info("Server start interrupted.", "warn")
    finally:
        send(type="state", text="")
    return False


def reply(chat, msg, turn):
    """Stream the reply. Returns False if there was none, or it was cut short."""
    if not ensure_server(chat.backend):
        return False
    f, sel = msg.get("file"), msg.get("selection")
    pieces = chat.stream(question(msg["text"], f, sel), file_context(f, sel))
    send(type="start")
    turn["started"] = True
    try:
        for piece in pieces:
            send(type="chunk", text=piece)
    except KeyboardInterrupt:
        pieces.close()  # drops the unanswered question
        return False
    except Exception as e:
        info(f"Error: {e}", "error")
        return False
    send(type="done", interrupted=False)
    turn["ended"] = True
    return True


def chat_turn(chat, msg):
    # Vim is busy from sending the message until it hears "done" (a reply
    # started) or "cancelled" (none did), so always end with one of them,
    # whenever an error or Ctrl-C lands.
    turn = {"started": False, "ended": False}
    try:
        ok = reply(chat, msg, turn)
    finally:
        if not turn["ended"]:
            send(type="done", interrupted=True) if turn["started"] else send(type="cancelled")
    if ok and chat.needs_compact():
        info("Updating long-term memory...")
        chat.compact()


def main():
    # Make SIGTERM/SIGHUP run atexit, so a server we started gets stopped.
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: sys.exit(0))
    sys.stdin.reconfigure(errors="replace")  # files that aren't valid UTF-8

    def loading(text):
        info(text)
        send(type="state", text="loading model")

    core.init_db()
    backend = core.Backend(notify=loading)
    atexit.register(backend.stop)
    try:
        backend.open()
    except RuntimeError as e:
        info(f"{e}\nUse /model to pick another model.", "error")
    else:
        if backend.problem():
            info(backend.problem(), "warn")
    for note in core.notes():
        info(note)
    for path, _, kind in core.plaintext_keys():  # we can't ask here, so say how
        info(core.key_advice(path, kind), "warn")
    send(type="state", text="")
    chat = core.Chat(backend, system_prompt=SYSTEM_PROMPT)
    send(type="ready", model=backend.label, models=core.local_models())

    while True:
        try:
            line = sys.stdin.readline()
            if not line:
                break  # Vim went away
            msg = json.loads(line)
            if msg["cmd"] == "chat":
                chat_turn(chat, msg)
            elif msg["cmd"] == "key":
                for level, text in backend.set_key(msg.pop("key")):
                    info(text, level)
            elif msg["text"].split()[0].lower() == "/quit":
                break
            else:
                try:
                    for level, text in chat.command(msg["text"]):
                        info(text, level)
                finally:
                    send(type="state", text="")
                    send(type="model", model=backend.label)
        except KeyboardInterrupt:
            continue  # an interrupt with nothing to interrupt
        except Exception as e:
            info(f"Error: {e}", "error")
    chat.save()


if __name__ == "__main__":
    main()
