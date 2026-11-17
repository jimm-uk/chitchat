"""
A simple chat application that uses OpenAI's API to interact with language models.
It supports thread management (new, load, list, delete) and maintains conversation history.
The application uses SQLite for persistent storage of chat threads and implements
a summarization mechanism to maintain context in long conversations.

- Streaming responses rendered live as Markdown
- Markdown rendering for formatted output
- Automatic summarization of conversation history

Author: Jim Morrish
License: MIT
"""

import atexit
import glob
import json
import os
import readline
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from datetime import datetime

from dotenv import load_dotenv
from openai import OpenAI
from openai.types.chat import ChatCompletionMessageParam
from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown

# --- CONFIGURATION ---
load_dotenv()  # load .env file if present

BASE_URL = os.getenv("BASE_URL", "http://localhost:1234/v1")
DB_FILE = f"{os.path.splitext(__file__)[0]}.db"
SUMMARIZE_THRESHOLD = 8
MODEL_NAME = os.getenv("MODEL_NAME", "google/gemma-3-1b")
MODEL_TEMP = float(os.getenv("MODEL_TEMP", 0.8))
API_KEY = os.getenv("API_KEY", "lm-studio")

# Local MLX server (mlx_serve.py). Set MLX_MODEL to a model folder, or a folder
# name under MLX_MODELS_ROOT, and chitchat starts the server if it isn't up.
MLX_MODEL = os.getenv("MLX_MODEL")
MLX_PORT = int(os.getenv("MLX_PORT", 8080))
MLX_MODELS_ROOT = os.path.expanduser(os.getenv("MLX_MODELS_ROOT", "~/models"))
MLX_PYTHON = os.getenv("MLX_PYTHON")  # interpreter with mlx-lm installed
MLX_LOG = f"{os.path.splitext(__file__)[0]}-mlx.log"

console = Console()  # Rich console for output


def find_model_dir(name):
    """A path, 'publisher/repo' or 'repo' under MLX_MODELS_ROOT."""
    for d in (os.path.expanduser(name), os.path.join(MLX_MODELS_ROOT, name),
              *glob.glob(os.path.join(MLX_MODELS_ROOT, "*", name))):
        if os.path.isfile(os.path.join(d, "config.json")):
            return os.path.abspath(d)
    return None


def mlx_python():
    """MLX_PYTHON, else the interpreter behind mlx_lm.server, else this one."""
    if MLX_PYTHON:
        return MLX_PYTHON
    exe = shutil.which("mlx_lm.server")
    if exe:
        with open(exe) as f:
            first = f.readline()
        if first.startswith("#!"):
            return first[2:].strip()
    return sys.executable


def server_up(base_url):
    try:
        urllib.request.urlopen(f"{base_url}/models", timeout=2).close()
        return True
    except OSError:
        return False


def start_mlx():
    """Start mlx_serve.py for MLX_MODEL unless it's already up. Returns
    (base_url, process), process being None if it was already running."""
    url = f"http://127.0.0.1:{MLX_PORT}/v1"
    if server_up(url):
        console.print(f"MLX server already up on :{MLX_PORT}", style="dim")
        return url, None
    model = find_model_dir(MLX_MODEL)
    if not model:
        sys.exit(f"MLX model not found: {MLX_MODEL} (looked in {MLX_MODELS_ROOT})")
    log = open(MLX_LOG, "w")
    proc = subprocess.Popen(
        [mlx_python(), os.path.join(os.path.dirname(os.path.abspath(__file__)), "mlx_serve.py"),
         "--model", model, "--host", "127.0.0.1", "--port", str(MLX_PORT),
         "--prompt-cache-size", "2", "--prompt-cache-bytes", "6GB",
         "--chat-template-args", os.getenv("MLX_TEMPLATE_ARGS", '{"enable_thinking":false}')],
        stdout=log, stderr=subprocess.STDOUT,
        env={**os.environ, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"},
    )
    with console.status(f"Loading {os.path.basename(model)} (log: {MLX_LOG})..."):
        for _ in range(300):
            if server_up(url):
                return url, proc
            if proc.poll() is not None:
                log.close()
                with open(MLX_LOG) as f:
                    print("".join(f.readlines()[-20:]))
                sys.exit("MLX server exited")
            time.sleep(1)
    proc.terminate()
    sys.exit(f"MLX server not ready after 300s, see {MLX_LOG}")


mlx_proc = None
if MLX_MODEL:
    BASE_URL, mlx_proc = start_mlx()
    MODEL_NAME = "default_model"  # whatever the server was started with
    API_KEY = "mlx"


def stop_mlx():
    if mlx_proc and mlx_proc.poll() is None:
        mlx_proc.terminate()
        try:
            mlx_proc.wait(10)
        except subprocess.TimeoutExpired:
            mlx_proc.kill()
        console.print("Stopped MLX server.", style="dim")


atexit.register(stop_mlx)
client = OpenAI(base_url=BASE_URL, api_key=API_KEY)


def init_db():
    """Create threads table if it doesn't exist."""
    conn = sqlite3.connect(DB_FILE)
    conn.execute("""CREATE TABLE IF NOT EXISTS threads
                    (id INTEGER PRIMARY KEY AUTOINCREMENT,
                     name TEXT,
                     summary TEXT,
                     buffer TEXT,
                     updated TEXT)""")
    conn.commit()
    conn.close()


def save_thread(thread_id, name, summary, buffer):
    """Save or update a thread."""
    conn = sqlite3.connect(DB_FILE)
    if thread_id is None:
        conn.execute(
            "INSERT INTO threads (name, summary, buffer, updated) VALUES (?, ?, ?, ?)",
            (name, summary, json.dumps(buffer), datetime.now().isoformat()),
        )
        thread_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    else:
        conn.execute(
            "UPDATE threads SET summary=?, buffer=?, updated=? WHERE id=?",
            (summary, json.dumps(buffer), datetime.now().isoformat(), thread_id),
        )
    conn.commit()
    conn.close()
    return thread_id


def load_thread(thread_id):
    """Load a thread by ID."""
    conn = sqlite3.connect(DB_FILE)
    row = conn.execute(
        "SELECT name, summary, buffer FROM threads WHERE id=?", (thread_id,)
    ).fetchone()
    conn.close()
    if row:
        return row[0], row[1], json.loads(row[2])
    return None, "No previous history.", []


def list_threads():
    """Show all threads."""
    conn = sqlite3.connect(DB_FILE)
    rows = conn.execute(
        "SELECT id, name, updated FROM threads ORDER BY updated DESC"
    ).fetchall()
    conn.close()
    return rows


def delete_thread(thread_id):
    """Delete a thread by ID."""
    conn = sqlite3.connect(DB_FILE)
    conn.execute("DELETE FROM threads WHERE id=?", (thread_id,))
    conn.commit()
    conn.close()


def get_summary(previous, history):
    """Fold older messages into the running summary so no facts are lost."""
    console.print("[dim]Updating long-term memory...[/dim]")
    combined_text = "\n".join(f"{m['role']}: {m['content']}" for m in history)
    try:
        response = client.chat.completions.create(
            model=MODEL_NAME,
            messages=[
                {
                    "role": "system",
                    "content": "Merge the existing summary and the new messages into "
                    "concise bullet points of facts.",
                },
                {
                    "role": "user",
                    "content": f"Existing summary:\n{previous}\n\nNew messages:\n{combined_text}",
                },
            ],
            temperature=MODEL_TEMP,
        )
        return response.choices[0].message.content
    except Exception:
        return previous  # keep what we had rather than losing it


def stream_reply(messages: list[ChatCompletionMessageParam]):
    """Stream the reply, rendering Markdown live as it arrives."""
    response = client.chat.completions.create(
        model=MODEL_NAME, messages=messages, temperature=MODEL_TEMP, stream=True
    )
    console.print("\n[bold magenta]Assistant:[/bold magenta]")
    text = ""
    with Live(console=console, refresh_per_second=12, vertical_overflow="visible") as live:
        for chunk in response:
            if chunk.choices and chunk.choices[0].delta.content:
                text += chunk.choices[0].delta.content
                live.update(Markdown(text))
    return text


# --- INITIALIZE ---
init_db()
EMPTY = "No previous history."
current_thread_id = None
thread_name = None
chat_summary = EMPTY
message_buffer: list[ChatCompletionMessageParam] = []
system_prompt = "You are a helpful assistant."
# \001 and \002 tell readline the colour codes take no space, so editing stays tidy
PROMPT = "\n\001\033[1;36m\002You:\001\033[0m\002 "
commands = (
    "Commands: /new <name>, /load <id>, /list, /rm <id>, /history,"
    " /export [file], /clear, /help, /quit"
)


def as_markdown():
    """The current thread as Markdown: summary of older messages, then recent ones."""
    parts = [f"# {thread_name or 'Unsaved chat'}"]
    if chat_summary != EMPTY:
        parts.append(f"## Earlier (summary)\n\n{chat_summary}")
    for m in message_buffer:
        parts.append(f"## {m['role'].title()}\n\n{m['content']}")
    return "\n\n".join(parts) + "\n"


def save():
    global current_thread_id
    if current_thread_id or thread_name:
        current_thread_id = save_thread(
            current_thread_id, thread_name, chat_summary, message_buffer
        )


shown = os.path.basename(MLX_MODEL.rstrip("/")) if MLX_MODEL else MODEL_NAME
console.print(f"--- Chat Started ({shown}) ---", style="bold green")
console.print(commands, style="dim")

while True:
    try:
        user_input = input(PROMPT).strip()
    except (EOFError, KeyboardInterrupt):
        user_input = "/quit"
        print()

    if not user_input:
        continue

    cmd, _, arg = user_input.partition(" ")
    cmd, arg = cmd.lower(), arg.strip()

    if cmd == "/quit":
        save()
        console.print("Goodbye!", style="bold green")
        break

    if cmd in ("/help", "/?"):
        console.print(commands, style="dim")
        continue

    if cmd == "/new":
        save()
        thread_name = arg or f"Thread {datetime.now().strftime('%Y-%m-%d %H:%M')}"
        current_thread_id = None
        chat_summary = EMPTY
        message_buffer = []
        console.print(f"Started new thread: {thread_name}", style="green")
        continue

    if cmd == "/load":
        try:
            tid = int(arg)
        except ValueError:
            console.print("Usage: /load <thread_id>", style="yellow")
            continue
        name, summary, buffer = load_thread(tid)
        if name:
            save()
            current_thread_id, thread_name = tid, name
            chat_summary, message_buffer = summary, buffer
            console.print(f"Loaded: {thread_name}", style="green")
        else:
            console.print("Thread not found.", style="red")
        continue

    if cmd == "/list":
        threads = list_threads()
        if threads:
            console.print("\nThreads:", style="bold")
            for tid, name, updated in threads:
                marker = "*" if tid == current_thread_id else " "
                console.print(f" {marker}[{tid}] {name} [dim](updated: {updated[:16]})[/dim]")
        else:
            console.print("No threads saved.", style="dim")
        continue

    if cmd == "/history":
        if message_buffer or chat_summary != EMPTY:
            console.print(Markdown(as_markdown()))
        else:
            console.print("Nothing yet.", style="dim")
        continue

    if cmd == "/export":
        default = (thread_name or "chat").replace("/", "-") + ".md"
        path = arg or default
        try:
            with open(path, "w") as f:
                f.write(as_markdown())
            console.print(f"Exported to {path}", style="green")
        except OSError as e:
            console.print(f"Export failed: {e}", style="red")
        continue

    if cmd == "/clear":
        chat_summary = EMPTY
        message_buffer = []
        current_thread_id = None
        thread_name = None
        console.print("Memory cleared.", style="yellow")
        continue

    if cmd == "/rm":
        try:
            tid = int(arg)
        except ValueError:
            console.print("Usage: /rm <thread_id>", style="yellow")
            continue
        delete_thread(tid)
        if current_thread_id == tid:
            current_thread_id = None
            thread_name = None
            chat_summary = EMPTY
            message_buffer = []
        console.print(f"Thread {tid} deleted.", style="yellow")
        continue

    if cmd.startswith("/"):
        console.print(f"Unknown command. {commands}", style="yellow")
        continue

    message_buffer.append({"role": "user", "content": user_input})
    payload: list[ChatCompletionMessageParam] = [
        {"role": "system", "content": f"{system_prompt} Key facts from past: {chat_summary}"}
    ] + message_buffer

    try:
        ai_response = stream_reply(payload)
    except KeyboardInterrupt:
        message_buffer.pop()
        console.print("\n[dim]Interrupted.[/dim]")
        continue
    except Exception as e:
        message_buffer.pop()  # don't keep a question that never got an answer
        console.print(f"\n[Error]: {e}", style="bold red")
        continue

    message_buffer.append({"role": "assistant", "content": ai_response})

    if len(message_buffer) >= SUMMARIZE_THRESHOLD:
        chat_summary = get_summary(chat_summary, message_buffer[:4])
        message_buffer = message_buffer[4:]

    save()
