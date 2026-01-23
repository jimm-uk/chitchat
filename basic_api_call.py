# ── Local OpenAI‑compatible API call ───────────────────────────────

import os
from openai import OpenAI           # pip install openai==1.3.*

# ----------------------------------------------------------------------
# 1. Configure the client to point at your local server
BASE_URL = "http://localhost:1234/v1"   # ← change to your host/port
API_KEY  = "dummy-key"              # local servers usually ignore this

client = OpenAI(
    base_url=BASE_URL,   # the URL of your local endpoint
    api_key=API_KEY      # required only if your server checks it
)

# ----------------------------------------------------------------------
# 2. Simple chat‑completion request (same as the OpenAI API)
response = client.chat.completions.create(
    model="qwen/qwen2.5-coder-14b",          # or the name your local server registers
    messages=[
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user",   "content": "Tell me a short joke about cats."}
    ],
    temperature=0.7,
    max_tokens=150
)

print(response.choices[0].message.content)
