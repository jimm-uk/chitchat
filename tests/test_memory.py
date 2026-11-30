"""Tests for long-term memory and /resume, with a stand-in for the model: no
server needed, and your own settings, chats and memories are never touched.

    .venv/bin/python -m unittest discover tests
"""

import hashlib
import os
import sqlite3
import sys
import tempfile
import unittest
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="chitchat-test-")
# As in test_smoke.py: set before chitchat_core is imported (whichever test
# file imports it first decides, and both point at a scratch folder).
os.environ.update({
    "XDG_CONFIG_HOME": os.path.join(TMP, "config"),
    "XDG_DATA_HOME": os.path.join(TMP, "data"),
    "XDG_STATE_HOME": os.path.join(TMP, "state"),
    "CHITCHAT_CONFIG": os.path.join(TMP, "config.env"),
    "CHITCHAT_DB": os.path.join(TMP, "chitchat.db"),
    "MLX_MODEL": "", "SERVER_START": "", "MEMORY": "on", "MEMORY_CLOUD": "off",
    "BASE_URL": "http://127.0.0.1:9/v1", "MODEL_NAME": "test-model", "MLX_PORT": "9",
})
sys.path.insert(0, ROOT)

import chitchat_core as core  # noqa: E402
import chitchat_memory as memory  # noqa: E402

try:
    import numpy as np
except ImportError:
    np = None


class FakeClient:
    """Answers like an OpenAI client; `answer(messages)` decides what it says."""

    def __init__(self, answer):
        self.calls = []
        completions = SimpleNamespace(create=self.create)
        self.chat = SimpleNamespace(completions=completions)
        self.answer = answer

    def create(self, model, messages, temperature=None, stream=False, **kw):
        self.calls.append(messages)
        self.last_kw = kw
        text = self.answer(messages)
        if not stream:
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])
        chunks = [SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=text[i:i + 5]))])
                  for i in range(0, len(text), 5)]
        return FakeStream(chunks)


class FakeStream:
    def __init__(self, chunks):
        self.chunks = chunks

    def __iter__(self):
        return iter(self.chunks)

    def close(self):
        pass


class FakeBackend:
    def __init__(self, client, local=True):
        self.client, self.model, self.label = client, "fake", "fake"
        self.local, self.encoder_url = local, None

    def command(self, cmd, arg):
        return None


class FakeEncoder:
    """Vectors from the words in a text, so texts sharing words are alike."""
    url, model, threshold = "fake://encoder", "fake-encoder", 0.5

    def embed(self, texts, kind):
        out = np.zeros((len(texts), 64), dtype=np.float32)
        for row, text in enumerate(texts):
            for w in memory.words(text):
                out[row, int(hashlib.md5(w.encode()).hexdigest(), 16) % 64] += 1
        out += 1e-6
        return out / np.linalg.norm(out, axis=1, keepdims=True)


def replies(messages):
    """What the fake model says: a lesson, mined memory, or a plain reply."""
    system = messages[0]["content"]
    if system == memory.LEARN_PROMPT:
        return "On macOS, use gtimeout from coreutils; there is no timeout command."
    if system == memory.MINE_PROMPT:
        return ("SUMMARY:\n- The user asked about MLX_SLOTS.\nFACTS:\n- The user's dog is called Biscuit.\n"
                "- MLX_SLOTS defaults to 3.\nLESSONS:\n- none\nTITLE:\nSlots and dogs")
    return "Sure, here you are."


class MemoryTest(unittest.TestCase):
    def setUp(self):
        core.init_db()
        conn = sqlite3.connect(core.DB_FILE)
        conn.executescript("DELETE FROM memories; DELETE FROM threads; DELETE FROM thread_vecs;")
        conn.commit()
        conn.close()
        self.client = FakeClient(replies)
        self.chat = core.Chat(FakeBackend(self.client))

    def say(self, text):
        out = "".join(self.chat.stream(text))
        return out, self.chat.after_reply()

    def test_lessons_in_system_prompt_facts_in_message(self):
        self.chat.command("/lesson Use British spelling.")
        self.chat.command("/remember MLX_SLOTS sets how many caches the server keeps.")
        self.say("What does MLX_SLOTS do?")
        self.say("And anything else?")
        first, second = self.client.calls
        self.assertIn("Use British spelling.", first[0]["content"])
        self.assertEqual(first[0]["content"], second[0]["content"])  # the cache stays valid
        self.assertTrue(first[1]["content"].startswith("<memories>"))
        self.assertIn("MLX_SLOTS sets", first[1]["content"])
        # ...and stays in the history, unchanged, on the next turn
        self.assertEqual(second[1]["content"], first[1]["content"])
        self.assertNotIn("<memories>", second[-1]["content"])  # not brought up twice
        self.assertNotIn("<memories>", self.chat.as_markdown())

    def test_learns_from_a_correction(self):
        self.say("How do I time out a command?")
        _, notes = self.say("No, macOS doesn't have timeout.")
        self.assertIn("Noted for next time", notes[0][1])
        self.say("Try again")
        # Not mid-conversation, which would change the system prompt...
        self.assertNotIn("gtimeout", self.client.calls[-1][0]["content"])
        self.chat.reset()
        self.say("A new chat")
        # ...but from the next one on.
        self.assertIn("gtimeout", self.client.calls[-1][0]["content"])

    def test_compaction_keeps_facts_and_titles_the_thread(self):
        saved, core.HISTORY_CHARS = core.HISTORY_CHARS, 150
        try:
            for i in range(4):
                self.say(f"question {i} about MLX_SLOTS")
        finally:
            core.HISTORY_CHARS = saved
        kinds = [r[1] for r in self.chat.memory.listing()]
        self.assertEqual(kinds.count("fact"), 2)
        self.assertEqual(self.chat.name, "Slots and dogs")
        self.assertEqual(self.chat.summary, "- The user asked about MLX_SLOTS.")
        self.assertIn("Slots and dogs", str(self.chat.command("/list")))

    def test_compacts_by_size_and_reads_ahead(self):
        self.chat.backend.encoder_url = "http://127.0.0.1:9/v1"  # as with chitchat's server
        saved, core.HISTORY_CHARS = core.HISTORY_CHARS, 1800  # passed on the 6th exchange
        try:
            for i in range(6):
                self.say(f"question {i}: " + "x" * 300)
                if i < 5:
                    self.assertEqual(len(self.chat.buffer), 2 * (i + 1))  # nothing folded yet
        finally:
            core.HISTORY_CHARS = saved
        self.assertLess(len(self.chat.buffer), 12)
        self.chat.warming.join(5)
        warm = self.client.calls[-1]
        self.assertEqual(warm[-1]["role"], "user")  # up to your last message
        self.assertEqual(self.client.last_kw.get("max_tokens"), 1)

    def test_parse_mined_without_sections(self):
        self.assertIsNone(memory.parse_mined("- just a summary"))
        got = memory.parse_mined("**SUMMARY:** one\nFACTS:\n1. a fact\nLESSONS: none\nTITLE: T")
        self.assertEqual((got["facts"], got["lessons"], got["title"]), (["a fact"], [], "T"))

    def test_saved_unless_off(self):
        self.say("Where do backups go?")
        self.assertEqual(core.list_threads()[0][1], "Where do backups go?")
        other = core.Chat(FakeBackend(self.client), memory_mode="off")
        "".join(other.stream("secret question"))
        self.assertEqual(len(core.list_threads()), 1)
        self.assertEqual(other.lessons_block(), "")

    def test_one_shot_saves_nothing(self):
        once = core.Chat(FakeBackend(self.client), keep=False)
        "".join(once.stream("No, that's wrong"))
        self.assertEqual(once.after_reply(), [])
        self.assertEqual(core.list_threads(), [])

    def test_cloud_models_get_no_memory(self):
        self.chat.command("/lesson Never use emoji.")
        cloud = core.Chat(FakeBackend(self.client, local=False))
        "".join(cloud.stream("hello"))
        self.assertNotIn("emoji", self.client.calls[-1][0]["content"])
        self.assertIn("MEMORY_CLOUD", str(cloud.command("/memory")))

    def test_resume(self):
        self.say("Plan the Northwind data pipeline quote")
        self.chat.reset()
        self.say("Sourdough starter tips")
        self.chat.reset()
        out = self.chat.command("/resume")
        self.assertIn("Sourdough", out[0][1])
        out = self.chat.command("/resume northwind pipeline")
        self.assertIn("Northwind", out[0][1])
        self.assertIn("No thread clearly matches", str(self.chat.command("/resume quantum chromodynamics")))

    def test_commands(self):
        self.assertIn("Nothing remembered", str(self.chat.command("/memories")))
        out = self.chat.command("/remember The NAS backs up nightly at 02:00.")
        mid = int(out[0][1].split("[")[1].split("]")[0])
        again = self.chat.command("/remember the NAS backs up nightly at 02:00.")
        self.assertIn("in place of a similar one", again[0][1])
        self.assertIn("NAS", str(self.chat.command("/memories nas")))
        self.assertIn("1 fact", str(self.chat.command("/memory")))
        self.assertEqual(self.chat.command(f"/forget {mid}")[0][0], "ok")
        self.assertEqual(self.chat.command(f"/forget {mid}")[0][0], "error")
        self.assertEqual(self.chat.command("/memory light")[0][0], "ok")
        self.assertEqual(self.chat.memory.mode, "light")
        self.assertEqual(self.chat.command("/memory sideways")[0][0], "warn")

    def test_words_fallback(self):
        self.chat.command("/remember Port 8080 is the default MLX_PORT.")
        self.chat.command("/remember Biscuit is a border collie.")
        hits = self.chat.memory.by_words("is 8080 free?")
        self.assertEqual(len(hits), 1)
        self.assertEqual(self.chat.memory.by_words("tell me a story"), [])

    @unittest.skipIf(np is None, "needs numpy")
    def test_by_meaning(self):
        mem = self.chat.memory
        mem.remember("Biscuit the dog is a border collie", "fact")  # before the encoder: no vector
        mem.encoder = FakeEncoder()
        mem.remember("The VAT return is due in January", "fact")
        hits = mem.recall("what breed is my dog Biscuit")
        self.assertEqual([t for _, t in hits], ["Biscuit the dog is a border collie"])
        conn = sqlite3.connect(core.DB_FILE)
        self.assertEqual(conn.execute("SELECT count(*) FROM memories WHERE vec IS NULL").fetchone()[0], 0)
        conn.close()
        _, how = mem.remember("Biscuit the dog is a border collie!", "fact")
        self.assertEqual(how, "replaced")
        mid, how = mem.remember("Biscuit is a border collie", "fact", source="summary")
        self.assertEqual(how, "kept")  # your fuller wording stays
        self.assertIn("Biscuit the dog is a border collie!", mem.texts([mid]))

    def test_encoder_is_not_a_chat_model(self):
        root = os.path.join(TMP, "models")
        for name, config in (("chat-model", '{"model_type": "qwen3"}'),
                             ("embeddinggemma-2-text", '{"chitchat": "embedder"}')):
            os.makedirs(os.path.join(root, name), exist_ok=True)
            with open(os.path.join(root, name, "config.json"), "w") as f:
                f.write(config)
            open(os.path.join(root, name, "model.safetensors"), "w").close()
        saved, core.MLX_MODELS_ROOT = core.MLX_MODELS_ROOT, root
        try:
            self.assertEqual(core.local_models(), ["chat-model"])
        finally:
            core.MLX_MODELS_ROOT = saved



class FileTest(unittest.TestCase):
    """The file goes into the conversation once, then as changes, so the
    conversation is only ever added to and the server's cache stays valid."""

    def setUp(self):
        import chitchat_vim
        self.vim = chitchat_vim
        core.init_db()
        self.client = FakeClient(replies)
        self.chat = core.Chat(FakeBackend(self.client), memory_mode="off")
        self.file = {"name": "a.py", "filetype": "python", "cursor": 1, "modified": False,
                     "lines": [f"line {i}" for i in range(1, 41)]}

    def ask(self, text):
        note, view = self.vim.file_note(self.chat, self.file, None)
        "".join(self.chat.stream(text, note, view=view))
        return self.client.calls[-1]

    def test_sent_once_then_as_changes(self):
        first = self.ask("one")
        self.assertIn("line 40", first[1]["content"])
        self.file["cursor"] = 12
        second = self.ask("two")
        self.assertIn("as you last saw it. Cursor on line 12", second[-1]["content"])
        self.file["lines"][19] = "line twenty, changed"
        self.file["modified"] = True
        third = self.ask("three")
        self.assertIn("+line twenty, changed", third[-1]["content"])
        self.assertNotIn("line 40", third[-1]["content"])
        for before, after in ((first, second), (second, third)):
            self.assertEqual(after[:len(before)], before)  # only ever added to
        self.file["name"] = "b.py"
        self.assertIn("line 40", self.ask("four")[-1]["content"])
        self.assertNotIn("<file>", self.chat.as_markdown())

    def test_compaction_keeps_the_file(self):
        self.ask("one")
        self.file["lines"][0] = "line one, changed"
        self.ask("two")
        self.ask("three")
        self.chat.compact()
        first = self.chat.buffer[0]["content"]
        self.assertTrue(first.startswith("<file>"))
        self.assertIn("line one, changed", first)  # as the model knew it then
        self.assertEqual(self.chat.known_view().lines[0], "line one, changed")

    def test_a_big_file_doesnt_mean_compacting_every_turn(self):
        self.file["lines"] = [f"a fairly long line of code, number {i}" for i in range(30)]  # ~1300
        saved = core.HISTORY_CHARS
        try:
            for limit, most in ((3000, 2), (1500, 6)):  # a file of 40% of the limit, then 87%
                core.HISTORY_CHARS = limit
                self.chat.reset()
                folds = 0
                for i in range(12):
                    self.ask(f"question {i} " + "y" * 100)
                    if self.chat.needs_compact():
                        self.chat.compact()
                        folds += 1
                self.assertLessEqual(folds, most, limit)
                self.assertIn("number 29", self.chat.buffer[0]["content"])  # the file is still there
        finally:
            core.HISTORY_CHARS = saved


if __name__ == "__main__":
    unittest.main()
