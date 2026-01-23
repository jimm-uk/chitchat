import os
import json
import sqlite3
from datetime import datetime
from openai import OpenAI

# --- CONFIGURATION ---
BASE_URL = "http://localhost:1234/v1"
DB_FILE = f"{os.path.splitext(__file__)[0]}.db"
print(f"DB_FILE: {DB_FILE}")
MAX_BUFFER = 6
SUMMARIZE_THRESHOLD = 8

client = OpenAI(base_url=BASE_URL, api_key="lm-studio")

def init_db():
    """Create threads table if it doesn't exist."""
    conn = sqlite3.connect(DB_FILE)
    conn.execute('''CREATE TABLE IF NOT EXISTS threads
                    (id INTEGER PRIMARY KEY AUTOINCREMENT,
                     name TEXT,
                     summary TEXT,
                     buffer TEXT,
                     updated TEXT)''')
    conn.commit()
    conn.close()

def save_thread(thread_id, name, summary, buffer):
    """Save or update a thread."""
    conn = sqlite3.connect(DB_FILE)
    if thread_id is None:
        conn.execute("INSERT INTO threads (name, summary, buffer, updated) VALUES (?, ?, ?, ?)",
                     (name, summary, json.dumps(buffer), datetime.now().isoformat()))
        thread_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    else:
        conn.execute("UPDATE threads SET summary=?, buffer=?, updated=? WHERE id=?",
                     (summary, json.dumps(buffer), datetime.now().isoformat(), thread_id))
    conn.commit()
    conn.close()
    return thread_id

def load_thread(thread_id):
    """Load a thread by ID."""
    conn = sqlite3.connect(DB_FILE)
    row = conn.execute("SELECT name, summary, buffer FROM threads WHERE id=?", (thread_id,)).fetchone()
    conn.close()
    if row:
        return row[0], row[1], json.loads(row[2])
    return None, "No previous history.", []

def list_threads():
    """Show all threads."""
    conn = sqlite3.connect(DB_FILE)
    rows = conn.execute("SELECT id, name, updated FROM threads ORDER BY updated DESC").fetchall()
    conn.close()
    return rows

def delete_thread(thread_id):
    """Delete a thread by ID."""
    conn = sqlite3.connect(DB_FILE)
    conn.execute("DELETE FROM threads WHERE id=?", (thread_id,))
    conn.commit()
    conn.close()

def get_summary(history):
    print("\n[System: Updating long-term memory...]")
    combined_text = "\n".join([f"{m['role']}: {m['content']}" for m in history])
    try:
        response = client.chat.completions.create(
            model="qwen/qwen2.5-coder-14b",
            messages=[{"role": "system", "content": "Summarise this chat history into concise bullet points of facts:"},
                      {"role": "user", "content": combined_text}],
            temperature=0.3,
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

print("--- Chat Started ---")
commands="Commands: /new <name>, /load <id>, /list, /quit, /clear, /rm <name>"
print(commands)

while True:
    user_input = input("\nYou: ")
    
    if user_input.lower() == "/quit":
        if current_thread_id:
            save_thread(current_thread_id, thread_name, chat_summary, message_buffer)
        print("Goodbye!")
        break
    
    if user_input.lower() == "/help" or user_input.lower() == "/?":
        print(commands)
        continue
    
    if user_input.lower().startswith("/new "):
        thread_name = user_input[5:].strip() or f"Thread {datetime.now().strftime('%Y-%m-%d %H:%M')}"
        current_thread_id = None
        chat_summary = "No previous history."
        message_buffer = []
        print(f"Started new thread: {thread_name}")
        continue
    
    if user_input.lower().startswith("/load "):
        try:
            tid = int(user_input[6:].strip())
            thread_name, chat_summary, message_buffer = load_thread(tid)
            if thread_name:
                current_thread_id = tid
                print(f"Loaded: {thread_name}")
            else:
                print("Thread not found.")
        except ValueError:
            print("Usage: /load <thread_id>")
        continue
    
    if user_input.lower() == "/list":
        threads = list_threads()
        if threads:
            print("\nThreads:")
            for tid, name, updated in threads:
                print(f"  [{tid}] {name} (updated: {updated[:16]})")
        else:
            print("No threads saved.")
        continue
    
    if user_input.lower() == "/clear":
        chat_summary = "No previous history."
        message_buffer = []
        current_thread_id = None
        thread_name = None
        print("Memory cleared.")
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
            print(f"Thread {tid} deleted.")
        except ValueError:
            print("Usage: /rm <thread_id>")
        continue

    message_buffer.append({"role": "user", "content": user_input})

    current_payload = [
        {"role": "system", "content": f"{system_prompt} Key facts from past: {chat_summary}"}
    ] + message_buffer

    try:
        response = client.chat.completions.create(
            model="qwen/qwen2.5-coder-14b",
            messages=current_payload,
            stream=True
        )

        print("Assistant: ", end="", flush=True)
        ai_response = ""
        for chunk in response:
            if chunk.choices[0].delta.content:
                content = chunk.choices[0].delta.content
                print(content, end="", flush=True)
                ai_response += content
        print()

        message_buffer.append({"role": "assistant", "content": ai_response})

        if len(message_buffer) >= SUMMARIZE_THRESHOLD:
            to_summarize = message_buffer[:4]
            chat_summary = get_summary(to_summarize)
            message_buffer = message_buffer[4:]
        
        if current_thread_id or thread_name:
            current_thread_id = save_thread(current_thread_id, thread_name, chat_summary, message_buffer)

    except Exception as e:
        print(f"\n[Error]: {e}")