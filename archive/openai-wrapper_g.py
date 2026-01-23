import sqlite3
import json
import os
from openai import OpenAI

# --- CONFIGURATION ---
DB_PATH = "chat_history.db"
client = OpenAI(base_url="http://localhost:1234/v1", api_key="lm-studio")

def init_db():
    """Creates the table if it doesn't exist."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS threads (
                id TEXT PRIMARY KEY, 
                summary TEXT, 
                buffer TEXT
            )""")

def save_thread(thread_id, summary, buffer):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            INSERT INTO threads (id, summary, buffer) VALUES (?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET summary=excluded.summary, buffer=excluded.buffer
        """, (thread_id, summary, json.dumps(buffer)))

def load_thread(thread_id):
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT summary, buffer FROM threads WHERE id = ?", (thread_id,)).fetchone()
        if row:
            return row[0], json.loads(row[1])
    return "No previous history.", []

def list_threads():
    with sqlite3.connect(DB_PATH) as conn:
        return [row[0] for row in conn.execute("SELECT id FROM threads").fetchall()]

# --- APPLICATION LOGIC ---
init_db()
print(f"Existing threads: {list_threads()}")
current_thread = input("Enter Thread Name: ").strip() or "default"

chat_summary, message_buffer = load_thread(current_thread)

while True:
    user_input = input("\nYou: ")
    if user_input.lower() in ["/quit", "/exit"]: break

    message_buffer.append({"role": "user", "content": user_input})
    
    # Simple payload with summary injected into system prompt
    messages = [{"role": "system", "content": f"Past facts: {chat_summary}"}] + message_buffer

    response = client.chat.completions.create(
        model="qwen/qwen2.5-coder-14b", 
        messages=messages, 
        stream=True
    )

    print("Assistant: ", end="", flush=True)
    ai_response = "".join([chunk.choices[0].delta.content or "" for chunk in response])
    print(ai_response)

    message_buffer.append({"role": "assistant", "content": ai_response})
    
    # Save automatically after every turn
    save_thread(current_thread, chat_summary, message_buffer)