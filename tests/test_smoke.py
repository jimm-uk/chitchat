"""Smoke test for the terminal tool and the shared core: no model or server
needed, and your own settings and chats are never touched.

    .venv/bin/python -m unittest discover tests
"""

import io
import json
import shutil
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="chitchat-test-")

# Set before chitchat_core is imported, since it reads them on import. The
# environment wins over any config file, so these settings are the ones used.
ENV = {
    "XDG_CONFIG_HOME": os.path.join(TMP, "config"),
    "XDG_DATA_HOME": os.path.join(TMP, "data"),
    "XDG_STATE_HOME": os.path.join(TMP, "state"),
    "CHITCHAT_CONFIG": os.path.join(TMP, "config.env"),
    "CHITCHAT_DB": os.path.join(TMP, "chitchat.db"),
    "MLX_MODEL": "",
    "SERVER_START": "",
    "BASE_URL": "http://127.0.0.1:9/v1",  # nothing listens here
    "MODEL_NAME": "test-model",
    "MLX_PORT": "9",  # nothing listens here either
}
os.environ.update(ENV)
sys.path.insert(0, ROOT)

import chitchat  # noqa: E402
import chitchat_core as core  # noqa: E402


def run(*args, stdin=""):
    """Run chitchat.py as you would from the shell."""
    return subprocess.run([sys.executable, os.path.join(ROOT, "chitchat.py"), *args],
                          input=stdin, capture_output=True, text=True, timeout=30,
                          env={**os.environ, **ENV})


class Core(unittest.TestCase):
    def setUp(self):
        core.init_db()
        self.chat = core.Chat(core.Backend())

    def levels(self, line):
        out = self.chat.command(line)
        self.assertTrue(out, line)
        for level, text in out:
            self.assertIn(level, chitchat.STYLES.keys() | {"markdown"}, line)
            self.assertIsInstance(text, str)
        return out

    def test_help(self):
        text = "\n".join(t for _, t in self.levels("/help"))
        self.assertIn("/quit", text)
        self.assertIn("leave chitchat", text)
        self.assertNotIn("/yank", text)  # Vim's own

    def test_help_in_vim(self):
        # The bar asks chitchat_vim.py, which lists Vim's commands too.
        sent = '{"cmd": "command", "text": "/help"}\n'
        out = subprocess.run([sys.executable, os.path.join(ROOT, "chitchat_vim.py")],
                             input=sent, capture_output=True, text=True, timeout=30,
                             env={**os.environ, **ENV}).stdout
        text = "\n".join(m.get("text", "") for m in map(json.loads, out.splitlines()))
        for line in core.help_lines(vim=True):
            self.assertIn(line, text)
        self.assertIn("/yank", text)

    def test_threads(self):
        self.levels("/new smoke")
        self.chat.buffer = [{"role": "user", "content": "hi"},
                            {"role": "assistant", "content": "hello"}]
        self.chat.save()
        self.assertIn("smoke", str(self.levels("/list")))
        self.levels("/history")
        self.levels(f"/load {self.chat.thread_id}")
        self.assertEqual(self.chat.buffer[-1]["content"], "hello")
        self.levels("/clear")
        self.levels(f"/rm {self.chat.thread_id}")

    def test_export(self):
        path = os.path.join(TMP, "out.md")
        self.levels(f"/export {path}")
        self.assertTrue(os.path.exists(path))

    def test_unknown(self):
        self.assertEqual(self.levels("/nope")[0][0], "warn")

    def test_server_status_line(self):
        status = {"server": "chitchat", "pid": 1, "model": "/m/Qwen3-Coder", "busy": False,
                  "idle_minutes": 15, "unloads_in_s": 600, "memory_gb": 23.1}
        line = core.describe_mlx(status)
        self.assertIn("Qwen3-Coder", line)
        self.assertIn("in 10 min", line)
        self.assertIn("busy", core.describe_mlx({**status, "busy": True}))
        self.assertIn("stays loaded", core.describe_mlx({**status, "idle_minutes": 0}))
        self.assertIsNone(core.mlx_status())  # nothing on MLX_PORT in the tests

    def test_edit_stops_after_its_code(self):
        import chitchat_vim
        self.assertFalse(chitchat_vim.code_closed("Here:\n```py\nx = 1\n"))
        self.assertFalse(chitchat_vim.code_closed("Here:\n```py\nx = 1\n```"))  # may go on
        self.assertTrue(chitchat_vim.code_closed("Here:\n```py\nx = 1\n```\nThat"))
        self.assertFalse(chitchat_vim.code_closed("<think>```\nno\n```\n"))
        pieces = ["```\n", "x\n", "```\n", "talk", "more talk"]
        self.assertEqual("".join(chitchat_vim.until_code_ends(iter(p for p in pieces))),
                         "```\nx\n```\n")

    def test_server_script_parses(self):
        import ast
        with open(os.path.join(ROOT, "chitchat_serve.py")) as f:
            ast.parse(f.read())


class Terminal(unittest.TestCase):
    def setUp(self):
        self.saved = chitchat.console
        chitchat.console = chitchat.Console(file=io.StringIO(), width=80)

    def tearDown(self):
        chitchat.console = self.saved

    def test_show_every_level(self):
        chitchat.show([(level, "x") for level in chitchat.STYLES] + [("markdown", "*x*")])

    def test_banner(self):
        chitchat.banner("test-model")

    def test_usage(self):
        result = run("--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn("usage:", result.stdout)

    def test_one_shot_needs_a_question(self):
        result = run(stdin="")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("usage:", result.stderr)

    def test_one_shot_without_a_server(self):
        # Fails cleanly, with the reason on stderr and nothing on stdout.
        result = run("hello")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("No server", result.stderr)


@unittest.skipUnless(shutil.which("vim"), "needs vim")
class Vim(unittest.TestCase):
    def test_edit_in_place(self):
        # The plugin, end to end, with tests/fake_backend.py for the model.
        fake = os.path.join(TMP, "fake-python")
        with open(fake, "w") as f:
            f.write(f'#!/bin/sh\nexec "{sys.executable}" -u '
                    f'"{os.path.join(ROOT, "tests", "fake_backend.py")}"\n')
        os.chmod(fake, 0o755)
        out = os.path.join(TMP, "vim-errors.txt")
        env = {**os.environ, "CHITCHAT_ROOT": ROOT, "CHITCHAT_FAKE": fake,
               "CHITCHAT_TEST_OUT": out}
        subprocess.run(["vim", "--not-a-term", "-Nu", "NONE", "-i", "NONE",
                        "-S", os.path.join(ROOT, "tests", "test_edit.vim")],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, env=env, timeout=60)
        with open(out) as f:
            self.assertEqual(f.read(), "")


if __name__ == "__main__":
    unittest.main()
