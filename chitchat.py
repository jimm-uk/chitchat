"""
chitchat in the terminal: a chat with a local or cloud model, with replies
streamed as Markdown. Conversations can be saved (/new, /load, /list), and
long ones are summarised as they go, so the model keeps track.

The engine lives in chitchat_core.py; the Vim plugin (plugin/, autoload/) uses it too.

One-shot use, for quick questions (nothing is saved):
    chitchat "what's the tar flag for gzip?"
    git diff | chitchat "summarise this"
    chitchat < notes.txt

Long-term memory is on unless you say otherwise: --light uses only the
lessons it has learned, and --no-memory none at all (see chitchat_memory.py).

Author: Jim Morrish
License: MIT
"""

import atexit
import getpass
import readline  # noqa: F401  (gives input() line editing and history)
import select
import sys

from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.table import Table
from rich.text import Text

import chitchat_core as core

console = Console()  # Rich console for output
# Bright colours that read well on a dark background (no red, no dim).
INFO = "cyan"
ERROR = "bold bright_magenta"
STYLES = {"info": INFO, "ok": "bright_green", "warn": "bright_yellow", "error": ERROR}

# \001 and \002 tell readline the colour codes take no space, so editing stays tidy
PROMPT = "\n\001\033[1;36m\002You:\001\033[0m\002 "


def start():
    offer_keychain()  # before a model starts loading
    status = console.status("Starting...")
    backend = core.Backend(notify=status.update)
    atexit.register(stop, backend)
    status.start()
    try:
        backend.open()
    except RuntimeError as e:
        # Carry on: the next message tries again, or /model picks another.
        status.stop()
        console.print(f"{e}\nYour next message tries again, or /model picks another model.",
                      style=ERROR, markup=False)
    except KeyboardInterrupt:
        sys.exit("Interrupted.")
    finally:
        status.stop()
    backend.notify = lambda text: console.print(text, style=INFO, markup=False)
    for note in core.notes():
        console.print(note, style=INFO, markup=False)
    if backend.problem():
        console.print(backend.problem(), style=STYLES["warn"], markup=False)
    return backend


def offer_keychain():
    """Keys belong in the Keychain: offer to move any API_KEY out of the config
    files (or drop a placeholder), with the user's OK; else say how."""
    found = core.plaintext_keys()
    if not found:
        return
    for path, _, kind in found:
        console.print(core.key_advice(path, kind, asking=sys.stdin.isatty()),
                      style=STYLES["warn"], markup=False)
    if not sys.stdin.isatty() or all(kind == "unknown" for _, _, kind in found):
        return
    real = any(kind == "key" for _, _, kind in found)
    question = ("Move it into your Keychain and take it out of the file? [Y/n] " if real
                else "Delete that line? [Y/n] ")
    try:
        yes = input(question).strip().lower() in ("", "y", "yes")
    except (EOFError, KeyboardInterrupt):
        print()
        yes = False
    if yes:
        show(core.tidy_plaintext_keys())
    else:
        console.print("Left as it is. chitchat won't use it either way.", style=INFO)


def stop(backend):
    if backend.stop():
        console.print("Stopped the model server.", style=INFO)


def ensure_server(backend):
    """Start the MLX server if the model is local and it's down. False on failure."""
    try:
        backend.ensure()
        return True
    except RuntimeError as e:
        console.print(str(e), style=ERROR, markup=False)
    except KeyboardInterrupt:
        console.print("Interrupted.", style=INFO)
    return False


def show(lines):
    for level, text in lines:
        if level == "markdown":
            console.print(Markdown(text))
        else:
            console.print(text, style=STYLES[level], markup=False)


def ask_key(backend):
    """Read a key without echoing it, and save it in the Keychain."""
    host = core.key_account()
    try:
        key = getpass.getpass(f"API key for {host} (hidden; paste, then Enter): ")
    except (EOFError, KeyboardInterrupt):
        print()
        return
    if key.strip():
        show(backend.set_key(key))
    del key


def reply(chat, text):
    """Stream the reply, rendering Markdown live as it arrives."""
    console.print("\n[bold bright_white]Assistant:[/bold bright_white]")
    pieces = chat.stream(text)
    shown = ""
    try:
        with Live(console=console, refresh_per_second=12, vertical_overflow="visible") as live:
            for piece in pieces:
                shown += piece
                live.update(Markdown(shown))
    except KeyboardInterrupt:
        pieces.close()  # drops the unanswered question
        console.print("\n[cyan]Interrupted.[/cyan]")
        return
    except Exception as e:
        console.print(f"\nError: {e}", style=ERROR, markup=False)
        return
    if chat.needs_compact():
        console.print("[cyan]Updating long-term memory...[/cyan]")
    try:
        show(chat.after_reply())
    except KeyboardInterrupt:
        console.print("[cyan]Skipped; it'll try again after the next reply.[/cyan]")


def read_message():
    """One message from the user, however many lines. A pasted block arrives
    all at once, so lines still waiting on stdin when input() returns belong
    to the same message; they're read too and kept as one history entry."""
    start = readline.get_current_history_length()
    lines = [input(PROMPT)]
    while select.select([sys.stdin], [], [], 0.05)[0]:
        try:
            lines.append(input())
        except (EOFError, KeyboardInterrupt):
            break
    text = "\n".join(lines)
    if len(lines) > 1:
        while readline.get_current_history_length() > start:
            readline.remove_history_item(readline.get_current_history_length() - 1)
        if text.strip():
            readline.add_history(text)
    return text


def banner(label, memory="on"):
    """Title on the left, the command hints right-aligned beside it."""
    top = Table.grid(expand=True, padding=(0, 2))
    top.add_column(no_wrap=True)
    top.add_column(justify="right")
    note = "" if memory == "on" else f", memory {memory}"
    top.add_row(Text(f"--- Chat Started ({label}{note}) ---", style="bold bright_green"),
                Text(core.COMMANDS, style=INFO, no_wrap=True))
    console.print(top)


USAGE = """usage: chitchat [--light | --no-memory]   chat (type /help for commands)
       chitchat [...] QUESTION...         ask once, print the answer and exit
       ... | chitchat [...] [QUESTION]    ask about what's piped in

  --light      memory's lessons only: nothing searched or learned
  --no-memory  no memory, and nothing saved"""
FLAGS = {"--light": "light", "--no-memory": "off"}


def one_shot(question, memory_mode=None):
    """Answer one question and exit. Piped input goes with it. Notices go to
    stderr, so stdout is just the answer: Markdown in a terminal, plain text
    in a pipe. Nothing is saved, and a server that's already up is reused."""
    global console
    piped = "" if sys.stdin.isatty() else sys.stdin.read()
    if piped.strip():
        question = f"{question}\n\n```\n{piped.rstrip()}\n```" if question else piped
    if not question.strip():
        sys.exit(USAGE)
    out = Console()
    console = Console(stderr=True)  # start() and friends print here
    chat = core.Chat(start(), memory_mode=memory_mode, keep=False)
    if not ensure_server(chat.backend):
        sys.exit(1)
    shown = ""
    try:
        if out.is_terminal:
            with Live(console=out, refresh_per_second=12, vertical_overflow="visible") as live:
                for piece in chat.stream(question):
                    shown += piece
                    live.update(Markdown(shown))
        else:
            for piece in chat.stream(question):
                sys.stdout.write(piece)
                sys.stdout.flush()
            sys.stdout.write("\n")
    except KeyboardInterrupt:
        sys.exit("Interrupted.")
    except Exception as e:
        console.print(f"Error: {e}", style=ERROR, markup=False)
        sys.exit(1)


def main():
    args = sys.argv[1:]
    if args and args[0] in ("-h", "--help"):
        print(USAGE)
        return
    mode = None
    while args and args[0] in FLAGS:
        mode = FLAGS[args.pop(0)]
    if args or not sys.stdin.isatty():
        one_shot(" ".join(args), mode)
        return
    core.init_db()
    chat = core.Chat(start(), memory_mode=mode)
    chat.warm()
    banner(chat.backend.label, chat.memory.mode)

    while True:
        try:
            user_input = read_message().strip()
        except (EOFError, KeyboardInterrupt):
            user_input = "/quit"
            print()

        if not user_input:
            continue

        if user_input.lower() == "/quit":
            chat.save()
            console.print("Goodbye!", style="bold bright_green")
            break

        if user_input.lower() == "/key":
            ask_key(chat.backend)
            continue

        if user_input.lower().startswith("/key ") and user_input.split()[1] not in ("status", "forget"):
            # Typed straight in: save it, but keep it out of readline's history.
            if readline.get_current_history_length():
                readline.remove_history_item(readline.get_current_history_length() - 1)
            show(chat.backend.set_key(user_input.split(None, 1)[1]))
            continue

        if user_input.startswith("/"):
            try:
                show(chat.command(user_input))
            except KeyboardInterrupt:
                console.print("Interrupted.", style=INFO)
            continue

        if ensure_server(chat.backend):
            reply(chat, user_input)


if __name__ == "__main__":
    main()
