"""
A simple chat application that uses OpenAI's API to interact with language models.
It supports thread management (new, load, list, delete) and maintains conversation history.
The application uses SQLite for persistent storage of chat threads and implements
a summarization mechanism to maintain context in long conversations.

- Streaming responses for real-time interaction
- Markdown rendering for formatted output
- Automatic summarization of conversation history

Author: Jim Morrish
License: MIT
"""

import json
import os
import readline
import sqlite3
from datetime import datetime

from dotenv import load_dotenv
from openai import OpenAI
from rich.console import Console
from rich.markdown import Markdown

# --- CONFIGURATION ---
load_dotenv()  # load .env file if present

BASE_URL = os.getenv("BASE_URL", "http://localhost:1234/v1")
DB_FILE = f"{os.path.splitext(__file__)[0]}.db"
MAX_BUFFER = 6
SUMMARIZE_THRESHOLD = 8
MODEL_NAME = os.getenv("MODEL_NAME", "google/gemma-3-1b")
MODEL_TEMP = float(os.getenv("MODEL_TEMP", 0.8))
API_KEY = os.getenv("API_KEY", "lm-studio")

client = OpenAI(base_url=BASE_URL, api_key=API_KEY)
console = Console()  # Rich console for output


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


def get_summary(history):
    console.print("\n[System: Updating long-term memory...]", style="dim")
    combined_text = "\n".join([f"{m['role']}: {m['content']}" for m in history])
    try:
        response = client.chat.completions.create(
            model=MODEL_NAME,
            messages=[
                {
                    "role": "system",
                    "content": "Summarise this chat history into concise bullet points of facts:",
                },
                {"role": "user", "content": combined_text},
            ],
            temperature=MODEL_TEMP,
        )
        return response.choices[0].message.content
    except Exception:
        return "Summary update failed."


# --- INITIALIZE ---
init_db()
current_thread_id = None
thread_name = None
chat_summary = "No previous history."
message_buffer = []
system_prompt = "You are a helpful assistant."

console.print("--- Chat Started ---", style="bold green")
commands = "Commands: /new <name>, /load <id>, /list, /quit, /clear, /rm <name>"
console.print(commands, style="dim")

while True:
    user_input = input("\n\033[1;36mYou:\033[0m ")

    if user_input.lower() == "/quit":
        if current_thread_id:
            save_thread(current_thread_id, thread_name, chat_summary, message_buffer)
        console.print("Goodbye!", style="bold green")
        break

    if user_input.lower() == "/help" or user_input.lower() == "/?":
        console.print(commands, style="dim")
        continue

    if user_input.lower().startswith("/new "):
        thread_name = (
            user_input[5:].strip()
            or f"Thread {datetime.now().strftime('%Y-%m-%d %H:%M')}"
        )
        current_thread_id = None
        chat_summary = "No previous history."
        message_buffer = []
        console.print(f"Started new thread: {thread_name}", style="green")
        continue

    if user_input.lower().startswith("/load "):
        try:
            tid = int(user_input[6:].strip())
            thread_name, chat_summary, message_buffer = load_thread(tid)
            if thread_name:
                current_thread_id = tid
                console.print(f"Loaded: {thread_name}", style="green")
            else:
                console.print("Thread not found.", style="red")
        except ValueError:
            console.print("Usage: /load <thread_id>", style="yellow")
        continue

    if user_input.lower() == "/list":
        threads = list_threads()
        if threads:
            console.print("\nThreads:", style="bold")
            for tid, name, updated in threads:
                console.print(f"  [{tid}] {name} (updated: {updated[:16]})")
        else:
            console.print("No threads saved.", style="dim")
        continue

    if user_input.lower() == "/clear":
        chat_summary = "No previous history."
        message_buffer = []
        current_thread_id = None
        thread_name = None
        console.print("Memory cleared.", style="yellow")
        continue

    if user_input.lower().startswith("/rm "):
        try:
            tid = int(user_input[4:].strip())
            delete_thread(tid)
            if current_thread_id == tid:
                current_thread_id = None
                thread_name = None
                chat_summary = "No previous history."
                message_buffer = []
            console.print(f"Thread {tid} deleted.", style="yellow")
        except ValueError:
            console.print("Usage: /rm <thread_id>", style="yellow")
        continue

    message_buffer.append({"role": "user", "content": user_input})

    current_payload = [
        {
            "role": "system",
            "content": f"{system_prompt} Key facts from past: {chat_summary}",
        }
    ] + message_buffer

    try:
        response = client.chat.completions.create(
            model=MODEL_NAME,
            messages=current_payload,
            stream=True,  # current_payload type: ignore
        )

        console.print("\n[bold magenta]Assistant:[/bold Magenta]\n", end="")
        ai_response = ""
        for chunk in response:
            if chunk.choices[0].delta.content:
                content = chunk.choices[0].delta.content
                ai_response += content
        # Render markdown with rich
        console.print(Markdown(ai_response))

        message_buffer.append({"role": "assistant", "content": ai_response})

        if len(message_buffer) >= SUMMARIZE_THRESHOLD:
            to_summarize = message_buffer[:4]
            chat_summary = get_summary(to_summarize)
            message_buffer = message_buffer[4:]

        if current_thread_id or thread_name:
            current_thread_id = save_thread(
                current_thread_id, thread_name, chat_summary, message_buffer
            )

    except Exception as e:
        console.print(f"\n[Error]: {e}", style="bold red")
