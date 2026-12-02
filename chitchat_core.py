"""
Shared engine for chitchat: configuration, the optional local MLX server,
SQLite thread storage, the rolling summary, long-term memory (see
chitchat_memory.py) and streaming replies.

Used by chitchat.py (terminal chat) and chitchat_vim.py (the Vim plugin backend).

Author: Jim Morrish
License: MIT
"""

from __future__ import annotations  # annotations stay unevaluated: openai loads later

import glob
import importlib.util
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import threading
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from dotenv import dotenv_values, load_dotenv

import chitchat_memory as memory

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionMessageParam


class Client:
    """An OpenAI client, made the first time it's used: importing openai takes
    a noticeable part of start-up, and nothing needs it until a model is asked."""

    def __init__(self, **kw):
        self.kw, self.real = kw, None

    def __getattr__(self, name):
        if self.real is None:
            from openai import OpenAI
            self.real = OpenAI(**self.kw)
        return getattr(self.real, name)


HERE = os.path.dirname(os.path.abspath(__file__))


# --- WHERE THINGS LIVE ---
# The XDG locations most terminal tools use: settings in ~/.config/chitchat,
# conversations in ~/.local/share/chitchat, logs in ~/.local/state/chitchat.
def _xdg(var, default):
    return os.path.join(os.path.expanduser(os.getenv(var) or default), "chitchat")


CONFIG_DIR = _xdg("XDG_CONFIG_HOME", "~/.config")
DATA_DIR = _xdg("XDG_DATA_HOME", "~/.local/share")
STATE_DIR = _xdg("XDG_STATE_HOME", "~/.local/state")
CONFIG_FILE = os.path.expanduser(os.getenv("CHITCHAT_CONFIG") or os.path.join(CONFIG_DIR, "config.env"))
LEGACY_ENV = os.path.join(HERE, ".env")         # before install.sh: next to chitchat.py
LEGACY_DB = os.path.join(HERE, "chitchat.db")

# --- CONFIGURATION ---
# The environment wins, then CONFIG_FILE, then an old .env next to chitchat.py.
load_dotenv(CONFIG_FILE)
load_dotenv(LEGACY_ENV)
# Secrets live only in the Keychain. An API_KEY in a config file is never used
# (see plaintext_keys), and kept out of what the servers we start inherit.
os.environ.pop("API_KEY", None)

BASE_URL = os.getenv("BASE_URL", "http://localhost:1234/v1")
DB_FILE = os.path.expanduser(os.getenv("CHITCHAT_DB") or (
    LEGACY_DB if os.path.exists(LEGACY_DB) and not os.path.exists(os.path.join(DATA_DIR, "chitchat.db"))
    else os.path.join(DATA_DIR, "chitchat.db")))
# How much conversation is sent as it is, in characters (about 10,000 tokens).
# Past that, the older half is folded into the running summary. Folding
# changes the start of the conversation, which the server has to read again,
# so it's done rarely, and that reading is done straight after, in the background.
HISTORY_CHARS = int(os.getenv("HISTORY_CHARS", 40000))
MODEL_NAME = os.getenv("MODEL_NAME", "google/gemma-3-1b")
MODEL_TEMP = float(os.getenv("MODEL_TEMP", 0.8))
KEYCHAIN_SERVICE = "chitchat"

# Local MLX server. Set MLX_MODEL to a model folder, or a folder name under
# MLX_MODELS_ROOT, and chitchat starts the server if it isn't up. Its own server
# (chitchat_serve.py) is shared by every session and stays loaded until it's
# been idle MLX_IDLE minutes (0: stop it when the session that started it
# ends). MLX_SERVER=mlx_lm uses mlx_lm.server (via mlx_serve.py) instead.
MLX_MODEL = os.getenv("MLX_MODEL")
MLX_SERVER = os.getenv("MLX_SERVER", "chitchat").lower()
MLX_IDLE = float(os.getenv("MLX_IDLE", 15))
MLX_PORT = int(os.getenv("MLX_PORT", 8080))
MLX_MODELS_ROOT = os.path.expanduser(os.getenv("MLX_MODELS_ROOT", "~/models"))
MLX_PYTHON = os.getenv("MLX_PYTHON")  # interpreter with mlx-lm installed
MLX_LOG = os.path.join(STATE_DIR, "mlx.log")

# Any other server on a local BASE_URL (Ollama, LM Studio...): the command that
# starts it, run when it isn't answering, e.g. "ollama serve" or "lms server
# start". SERVER_STOP is for servers that carry on after that command exits
# ("lms server stop"); otherwise chitchat stops what it started when you leave.
SERVER_START = os.getenv("SERVER_START")
SERVER_STOP = os.getenv("SERVER_STOP")
SERVER_LOG = os.path.join(STATE_DIR, "server.log")

# Long-term memory (see chitchat_memory.py): on, light or off. It's only used
# with models on your Mac unless MEMORY_CLOUD=on. EMBED_MODEL is the text
# encoder chitchat's MLX server uses to find memories by meaning: a folder,
# or a name under MLX_MODELS_ROOT (chitchat_embed.py fetch puts it there).
MEMORY = os.getenv("MEMORY", "on").strip().lower()
MEMORY_CLOUD = os.getenv("MEMORY_CLOUD", "off").strip().lower() in ("on", "1", "yes", "true")
EMBED_MODEL = os.getenv("EMBED_MODEL", "embeddinggemma-2-text")


def private_dir(path):
    """Make `path` (and parents) and keep it to you: conversations and logs can
    hold your code and questions."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def private_open(path, mode="w"):
    """Open a file only you can read (for logs)."""
    private_dir(os.path.dirname(path))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if "w" in mode else os.O_APPEND), 0o600)
    os.chmod(path, 0o600)
    return os.fdopen(fd, mode)


def check_config_trusted():
    """The config can run commands (SERVER_START, SERVER_STOP, MLX_PYTHON), so
    only use them from files that you own and nobody else can change. Raises
    RuntimeError otherwise."""
    for path in (CONFIG_FILE, LEGACY_ENV):
        if os.path.exists(path):
            st = os.stat(path)
            if st.st_uid != os.getuid() or st.st_mode & 0o022:
                raise RuntimeError(
                    f"Not running commands from {path}: others can change it."
                    f" Fix it with: chmod 600 {path}")


def notes():
    """Things worth saying at start-up about where settings come from."""
    out = []
    if os.path.exists(LEGACY_ENV):
        out.append(f"Settings are read from {LEGACY_ENV}; ./install.sh moves them to {CONFIG_FILE}.")
    if DB_FILE == LEGACY_DB:
        out.append(f"Conversations are in {LEGACY_DB}; ./install.sh moves them to {DATA_DIR}.")
    return out

EMPTY = "No previous history."
COMMANDS = "/new  /resume  /list  /model  /help for more  /quit"
# What /help lists, in the terminal and in Vim: (heading, [(command, what it
# does)]). Rows marked VIM are Vim's own, so the terminal leaves them out.
VIM = "vim"
HELP = [
    ("Conversations", [
        ("/resume [words]", "back to your last conversation, or the one about those words"),
        ("/new <name>", "start a new conversation, with a name of your own"),
        ("/list [all]", "list conversations (the latest 20, or all)"),
        ("/load <id>", "resume a conversation"),
        ("/rm <id>", "delete one"),
        ("/history", "show this conversation"),
        ("/export [file]", "save it as Markdown"),
        ("/clear", "start afresh; the saved conversation is kept as it was"),
    ]),
    ("Your file", [
        ("/file on|off", "send the file with your messages, or don't", VIM),
        ("/drop", "detach the lines you selected", VIM),
        ("/apply", "show the last reply's code over your file as a diff", VIM),
        ("/yank", "copy the last reply's code (or the whole reply)", VIM),
    ]),
    ("Memory", [
        ("/remember <fact>", "keep a fact, brought up when it's relevant"),
        ("/lesson <how>", "keep a lesson, followed in every chat"),
        ("/memories [words]", "what chitchat remembers"),
        ("/forget <id>", "remove one"),
        ("/memory [on|light|off]", "how much memory is used, and how facts are found"),
    ]),
    ("Models and server", [
        ("/model [name]", "show the model, or switch"),
        ("/models [filter]", "list the models on BASE_URL, e.g. /models qwen"),
        ("/server", "is the server up, which model, and when it unloads"),
        ("/server start [name]", "start the local server, optionally with a new model"),
        ("/server stop", "stop it and free its memory"),
        ("/key", "save an API key, typed hidden"),
        ("/key status", "which key is in use (its last 4 characters only)"),
        ("/key forget", "remove the saved key"),
    ]),
    ("", [
        ("/help", "this list"),
        ("/keys", "the keys you can use in the bar", VIM),
        ("/quit", "leave chitchat"),
    ]),
]


def help_lines(vim=False):
    """HELP as aligned lines, each command then what it does; with `vim`,
    Vim's own commands too."""
    groups = [(heading, [r[:2] for r in rows if vim or VIM not in r[2:]])
              for heading, rows in HELP]
    groups = [g for g in groups if g[1]]
    width = max(len(c) for _, rows in groups for c, _ in rows) + 2
    out = []
    for heading, rows in groups:
        if heading:
            out.append(heading + ":")
        out += [f"  {c:<{width}}{what}" for c, what in rows]
    return out


# --- LOCAL MLX SERVER ---
def ambiguous_model(name):
    """The 'publisher/repo' names `name` could mean, if it's a bare 'repo' that
    more than one publisher under MLX_MODELS_ROOT has; else []."""
    if any(os.path.isfile(os.path.join(d, "config.json")) for d in
           (os.path.expanduser(name), os.path.join(MLX_MODELS_ROOT, name))):
        return []
    hits = [os.path.relpath(os.path.dirname(c), MLX_MODELS_ROOT) for c in
            sorted(glob.glob(os.path.join(MLX_MODELS_ROOT, "*", name, "config.json")))]
    return hits if len(hits) > 1 else []


def find_model_dir(name):
    """A path, 'publisher/repo' or 'repo' under MLX_MODELS_ROOT."""
    for d in (os.path.expanduser(name), os.path.join(MLX_MODELS_ROOT, name),
              *glob.glob(os.path.join(MLX_MODELS_ROOT, "*", name))):
        if os.path.isfile(os.path.join(d, "config.json")):
            return os.path.abspath(d)
    return None


def similar_models(name):
    """Local MLX models whose name contains `name` (case aside, publisher
    dropped), for a 'did you mean' when there's no exact match."""
    want = os.path.basename(name.rstrip("/")).lower()
    return [m for m in local_models() if want and want in os.path.basename(m).lower()]


def did_you_mean(name):
    near = similar_models(name)
    return f"did you mean {' or '.join(near)}?" if near else "see /model"


def mlx_python():
    """MLX_PYTHON, else this interpreter if it has mlx-lm (install.sh --mlx puts
    it in .venv, at the tested version), else the one behind mlx_lm.server."""
    if MLX_PYTHON:
        check_config_trusted()
        return MLX_PYTHON
    if importlib.util.find_spec("mlx_lm"):
        return sys.executable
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
    except urllib.error.HTTPError:
        return True  # something answered (e.g. 401), so it's up
    except OSError:
        return False


def is_local(base_url):
    return urlparse(base_url).hostname in ("localhost", "127.0.0.1", "::1")


MLX_URL = f"http://127.0.0.1:{MLX_PORT}/v1"


def is_encoder(config):
    """Whether config.json at `config` is a text encoder (memory's), not a chat model."""
    try:
        with open(config) as f:
            c = json.load(f)
        return c.get("chitchat") == "embedder" or "embed" in str(c.get("model_type", ""))
    except (OSError, ValueError):
        return False


def local_models():
    """Short names of the MLX chat models under MLX_MODELS_ROOT: 'repo', or
    'publisher/repo' where two publishers have the same repo."""
    dirs = sorted(
        os.path.relpath(os.path.dirname(c), MLX_MODELS_ROOT)
        for c in glob.glob(os.path.join(MLX_MODELS_ROOT, "*", "config.json"))
        + glob.glob(os.path.join(MLX_MODELS_ROOT, "*", "*", "config.json"))
        if glob.glob(os.path.join(os.path.dirname(c), "*.safetensors")) and not is_encoder(c)
    )
    repos = [os.path.basename(d) for d in dirs]
    return sorted((r if repos.count(r) == 1 else d for d, r in zip(dirs, repos)), key=str.lower)


def ignore_ctrl_c():
    """For servers we start. Ctrl-C goes to the whole process group (the
    terminal's, or Vim's job's); it's meant for the reply, so they ignore it,
    and we stop them ourselves."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def start_server(command, url, notify=lambda text: None, wait=lambda: None, timeout=120):
    """Run SERVER_START's `command` and wait for `url` to answer. Returns the
    process (it may already have exited, if the command starts a daemon).
    Raises RuntimeError if the server doesn't come up."""
    check_config_trusted()
    log = private_open(SERVER_LOG)
    proc = subprocess.Popen(["/bin/sh", "-c", "exec " + command], stdin=subprocess.DEVNULL,
                            stdout=log, stderr=subprocess.STDOUT, preexec_fn=ignore_ctrl_c)
    notify(f"Starting the server ({command})...")

    def failed(why):
        log.close()
        with open(SERVER_LOG) as f:
            tail = "".join(f.readlines()[-20:])
        return RuntimeError(f"{why}: {command} (log: {SERVER_LOG})" + (f"\n{tail}" if tail.strip() else ""))

    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if server_up(url):
                return proc
            if proc.poll() not in (None, 0):  # 0: it may have started a daemon
                raise failed(f"The server command failed (exit {proc.returncode})")
            wait()
            time.sleep(0.1)
    except BaseException:  # including Ctrl-C while it starts
        stop_mlx(proc)
        raise
    stop_mlx(proc)
    raise failed(f"No server at {url} after {timeout}s")


def start_mlx(name=None, notify=lambda text: None, wait=lambda: None):
    """Start mlx_serve.py for model `name` (default MLX_MODEL) unless a server is
    already up. Returns (base_url, process), process being None if it was already
    running. Raises RuntimeError if the server can't be started."""
    url = MLX_URL
    if server_up(url):
        notify(f"MLX server already up on :{MLX_PORT}")
        return url, None
    name = name or MLX_MODEL
    model = find_model_dir(name)
    if not model:
        raise RuntimeError(f"MLX model not found: {name} (looked in {MLX_MODELS_ROOT})")
    template_args = os.getenv("MLX_TEMPLATE_ARGS", '{"enable_thinking":false}')
    where = ["--model", model, "--host", "127.0.0.1", "--port", str(MLX_PORT)]
    if MLX_SERVER == "mlx_lm":
        command = [mlx_python(), os.path.join(HERE, "mlx_serve.py"), *where,
                   "--prompt-cache-size", "2", "--prompt-cache-bytes", "6GB",
                   "--chat-template-args", template_args]
    else:
        command = [mlx_python(), os.path.join(HERE, "chitchat_serve.py"), *where,
                   "--idle", f"{MLX_IDLE:g}", "--chat-template-args", template_args,
                   "--embed-model", encoder_dir()]
    log = private_open(MLX_LOG)
    proc = subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
        preexec_fn=ignore_ctrl_c,
        # A shared server outlives the session that started it, so it gets its
        # own session: closing the terminal or Vim doesn't take it down.
        start_new_session=shared_server(),
        env={**os.environ, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"},
    )
    notify(f"Loading {os.path.basename(model)} (log: {MLX_LOG})...")
    try:
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            if server_up(url):
                if shared_server():
                    notify(f"It stays loaded for all chitchat sessions until it's been idle"
                           f" {MLX_IDLE:g} min (MLX_IDLE); /server shows it, /server stop frees it.")
                return url, proc
            if proc.poll() is not None:
                log.close()
                with open(MLX_LOG) as f:
                    tail = "".join(f.readlines()[-20:])
                raise RuntimeError(f"MLX server exited:\n{tail}")
            wait()
            time.sleep(0.1)
    except BaseException:  # including Ctrl-C while it loads
        stop_mlx(proc)
        raise
    stop_mlx(proc)
    raise RuntimeError(f"MLX server not ready after 300s, see {MLX_LOG}")


def encoder_dir():
    """Where memory's text encoder is, or would be once fetched."""
    return find_model_dir(EMBED_MODEL) or os.path.join(MLX_MODELS_ROOT, EMBED_MODEL)


def shared_server():
    """Whether the MLX server we start stays up for other sessions."""
    return MLX_SERVER != "mlx_lm" and MLX_IDLE > 0


def mlx_status():
    """chitchat_serve.py's /v1/status, or None (down, or another server)."""
    try:
        with urllib.request.urlopen(f"{MLX_URL}/status", timeout=2) as r:
            status = json.load(r)
        return status if status.get("server") == "chitchat" else None
    except (OSError, ValueError):
        return None


def shutdown_mlx():
    """Ask chitchat_serve.py to stop, whoever started it. True if it was up."""
    try:
        req = urllib.request.Request(f"{MLX_URL}/shutdown", b"{}", method="POST")
        urllib.request.urlopen(req, timeout=5).close()
    except OSError:
        return False
    for _ in range(50):
        if not server_up(MLX_URL):
            break
        time.sleep(0.1)
    return True


def describe_mlx(status):
    """One line about chitchat_serve.py, from its status."""
    model = os.path.basename((status.get("model") or "").rstrip("/")) or "a model (loading)"
    left = status.get("unloads_in_s")
    when = ("stays loaded" if not status.get("idle_minutes") else
            "busy" if status.get("busy") or left is None else
            f"unloads after {status['idle_minutes']:g} min idle (in {max(1, round(left / 60))} min)")
    return (f"MLX server on :{MLX_PORT} (pid {status['pid']}): {model}, "
            f"{status.get('memory_gb', 0):g} GB, {when}. Shared by all chitchat sessions;"
            " /server stop frees the memory now.")


def stop_mlx(proc):
    """Stop a server process we started. Returns True if one was stopped."""
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        return True
    return False


# --- API KEYS ---
# Keys live only in the macOS Keychain: service "chitchat", account = the API's
# host (e.g. openrouter.ai), so one key per provider.
def key_account(base_url=None):
    return urlparse(base_url or BASE_URL).hostname or "api"


def keychain_key(account):
    if not shutil.which("security"):
        return None
    r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE,
                        "-a", account, "-w"], capture_output=True, text=True)
    return r.stdout.strip() or None if r.returncode == 0 else None


def insecure(base_url=None):
    """True if requests to `base_url` would cross the network unencrypted."""
    url = urlparse(base_url or BASE_URL)
    return url.scheme != "https" and not is_local(base_url or BASE_URL)


def api_key(base_url=None):
    """(key, where it came from). Local servers accept any key, hence 'none'.
    A key is never sent over plain http to another machine."""
    key = keychain_key(key_account(base_url))
    if key and insecure(base_url):
        return "none", (f"nowhere: the Keychain has one for {key_account(base_url)}, but it's"
                        f" not sent because {base_url or BASE_URL} isn't https")
    if key:
        return key, f"Keychain ({KEYCHAIN_SERVICE} / {key_account(base_url)})"
    return "none", "nowhere"


def save_key(key, base_url=None):
    """Store an API key in the Keychain. The key goes to `security` on stdin, so
    it never appears in a command line (visible to ps) or shell history."""
    key = key.strip()
    if not re.fullmatch(r"[A-Za-z0-9._~+/=:-]{8,512}", key):
        raise ValueError("that doesn't look like an API key (nothing saved)")
    if not shutil.which("security"):
        raise ValueError("no macOS Keychain here (chitchat keeps keys only there)")
    account = key_account(base_url)
    # `security -i` parses this line itself, so the host must be plain too.
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,253}", account):
        raise ValueError(f"BASE_URL's host doesn't look right ({account!r}); nothing saved")
    r = subprocess.run(["security", "-i"], capture_output=True, text=True,
                       input=f'add-generic-password -U -s {KEYCHAIN_SERVICE} -a "{account}"'
                             f' -w "{key}"\n')
    if r.returncode != 0 or keychain_key(account) != key:
        why = (r.stderr or r.stdout).strip().replace(key, masked(key))  # never echo the key
        raise ValueError(f"Keychain refused the key: {why}")
    return account


def forget_key(base_url=None):
    account = key_account(base_url)
    r = subprocess.run(["security", "delete-generic-password", "-s", KEYCHAIN_SERVICE,
                        "-a", account], capture_output=True, text=True)
    return account, r.returncode == 0


# Values people put in API_KEY for local servers, which take any key.
PLACEHOLDERS = {"", "n/a", "na", "none", "null", "nil", "dummy", "test", "changeme", "xxx",
                "lm-studio", "lmstudio", "ollama", "mlx", "local", "sk-", "your-key-here"}
_KEY_LINE = re.compile(r"^\s*(export\s+)?API_KEY\s*=")


def plaintext_keys():
    """API_KEY lines in the config files, which chitchat never uses: a list of
    (file, value, kind), kind being 'key' for what looks like a real key,
    'placeholder' for a value a local server would accept, or 'unknown' for a
    real-looking key while BASE_URL is local (we can't tell whose it is)."""
    found = []
    for path in dict.fromkeys((CONFIG_FILE, LEGACY_ENV)):
        if os.path.isfile(path):
            value = dotenv_values(path).get("API_KEY")
            if value is None:
                continue
            value = value.strip()
            if value.lower() in PLACEHOLDERS or not re.fullmatch(r"[A-Za-z0-9._~+/=:-]{8,512}", value):
                kind = "placeholder"
            else:
                kind = "unknown" if is_local(BASE_URL) else "key"
            found.append((path, value, kind))
    return found


def remove_key_lines(path):
    """Take the API_KEY lines out of a config file, keeping its permissions."""
    with open(path) as f:
        lines = f.readlines()
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, os.stat(path).st_mode & 0o777)
    with os.fdopen(fd, "w") as f:
        f.writelines(line for line in lines if not _KEY_LINE.match(line))
    os.replace(tmp, path)


def tidy_plaintext_keys():
    """Move real keys from the config files into the Keychain, and drop
    placeholders. Returns a list of (level, text). Only call it with the
    user's say-so."""
    out = []
    for path, value, kind in plaintext_keys():
        if kind == "unknown":
            out.append(("warn", key_advice(path, kind)))
            continue
        if kind == "key":
            try:
                account = save_key(value)
            except ValueError as e:
                out.append(("error", f"Left {path} as it was: {e}"))
                continue
            out.append(("ok", f"Moved the key for {account} into the Keychain ({masked(value)})."))
        remove_key_lines(path)
        out.append(("ok", f"Removed the API_KEY line from {path}."))
    return out


def key_advice(path, kind, asking=False):
    """What to say about an API_KEY line: with `asking`, just what it is, as
    the user is about to be offered the fix; else also how to fix it."""
    if kind == "key" and asking:
        return (f"{path} has an API key in plain text. chitchat only uses keys from"
                " your Keychain, so it isn't being used.")
    if kind == "placeholder":
        return (f"{path} has an API_KEY line that chitchat doesn't use"
                " (local servers need no key). You can delete it.")
    if kind == "unknown":
        return (f"{path} has an API key in plain text, which chitchat doesn't use. To keep"
                " it, set BASE_URL to its provider and run /key; then delete the line.")
    return (f"{path} has an API key in plain text, which chitchat doesn't use. Run"
            " chitchat in a terminal to move it into the Keychain, or run /key with it,"
            " then delete the line.")


def masked(key):
    if key == "none":
        return "none"
    return f"…{key[-4:]} ({len(key)} chars)" if len(key) >= 16 else f"set ({len(key)} chars)"


# --- MODEL AND SERVER ---
class Backend:
    """Which model the chat uses: a local MLX model (served by mlx_serve.py,
    started on demand) or a model id on BASE_URL."""

    def __init__(self, notify=lambda text: None, wait=lambda: None):
        self.notify, self.wait = notify, wait
        self.proc = None    # the MLX server, if we started it
        self.api_proc = None  # SERVER_START's process, if we ran it
        self.api_started = False  # we started the server on BASE_URL
        self.mlx = None     # model folder (or MLX_MODEL) when using MLX
        self.model = None   # model name sent with each request
        self.client = None

    @property
    def label(self):
        return os.path.basename(self.mlx.rstrip("/")) if self.mlx else self.model

    @property
    def local(self):
        """Whether the model runs on this Mac (so memory can be used with it)."""
        return bool(self.mlx) or is_local(BASE_URL)

    @property
    def encoder_url(self):
        """Where memory's text encoder is served: chitchat's own MLX server."""
        return MLX_URL if self.mlx and MLX_SERVER != "mlx_lm" else None

    def open(self):
        """The model from the config: MLX_MODEL if set, else MODEL_NAME on
        BASE_URL. Starts its server if chitchat can (MLX, or SERVER_START);
        raises RuntimeError if that fails."""
        if MLX_MODEL:
            folder = find_model_dir(MLX_MODEL)
            self.mlx = folder or MLX_MODEL
            # Ask for it by name, so a server that's already up (with another
            # model) switches to it; else whatever the server was started with.
            self.model = folder or "default_model"
            self.client = Client(base_url=MLX_URL, api_key="mlx")
            self.ensure()
        else:
            self.use_api(MODEL_NAME)
            if SERVER_START and is_local(BASE_URL):
                self.ensure()
        return self

    def use_api(self, model):
        self.mlx, self.model = None, model
        self.client = Client(base_url=BASE_URL, api_key=api_key()[0])

    def problem(self):
        """What's worth warning about: a local BASE_URL nobody is serving (requests
        will fail), or a remote one that isn't https."""
        return self.no_server() or self.http_warning()

    def http_warning(self):
        if not self.mlx and insecure():
            return (f"{BASE_URL} isn't https, so your messages (and the file you're editing)"
                    " cross the network unencrypted, and your key isn't sent."
                    " Use its https:// address if it has one.")
        return None

    def no_server(self):
        """Why requests will fail, if we can tell: a local BASE_URL nobody is serving."""
        if not self.mlx and is_local(BASE_URL) and not SERVER_START and not server_up(BASE_URL):
            return (f"No server is running at {BASE_URL} for {self.model}. Start it"
                    f" (or set SERVER_START in {CONFIG_FILE} and chitchat will),"
                    " or switch to a local MLX model: /model <name> (/model lists them).")
        return None

    def ensure(self):
        """Start the server if it's down and chitchat can: MLX, or SERVER_START
        for a local BASE_URL. Raises RuntimeError if it can't be started, or if
        a local BASE_URL isn't being served and there's no SERVER_START."""
        if self.mlx:
            if not server_up(MLX_URL):
                self.stop_mlx()
                _, self.proc = start_mlx(self.mlx, self.notify, self.wait)
        elif SERVER_START and is_local(BASE_URL):
            if not server_up(BASE_URL):
                self.api_proc = start_server(SERVER_START, BASE_URL, self.notify, self.wait)
                self.api_started = True
        elif self.no_server():
            raise RuntimeError(self.no_server())

    def stop_mlx(self):
        stopped = stop_mlx(self.proc)
        self.proc = None
        return stopped

    def stop_api(self):
        """Stop the BASE_URL server, if we started it."""
        if not self.api_started:
            return False
        if SERVER_STOP:
            check_config_trusted()
            subprocess.run(["/bin/sh", "-c", SERVER_STOP], capture_output=True, timeout=60)
        stop_mlx(self.api_proc)
        self.api_proc, self.api_started = None, False
        return True

    def stop(self):
        """When the session ends: stop the servers we started, except a shared
        MLX server, which stays up for other sessions until it's idle. True if
        one was stopped."""
        if shared_server():
            self.proc = None  # it carries on; its idle timer stops it
            return self.stop_api()
        return any([self.stop_mlx(), self.stop_api()])

    def command(self, cmd, arg):
        """Handle /model, /models, /server and /key status|forget; None if `cmd`
        isn't one of them. Returns a list of (level, text)."""
        if cmd == "/model":
            if not arg:
                where = f"local MLX, :{MLX_PORT}" if self.mlx else BASE_URL
                names = local_models()
                return [("info", f"Model: {self.label} ({where})"),
                        ("info", "Local MLX models: " + (", ".join(names) or f"none in {MLX_MODELS_ROOT}")),
                        ("info", "/model <name> switches: a local name uses MLX, anything else "
                                 f"is a model id on {BASE_URL} (/models lists them).")]
            several = ambiguous_model(arg)
            if several:
                return [("warn", f"{arg} could be {' or '.join(several)}; say which.")]
            folder = find_model_dir(arg)
            if folder:
                self.mlx, self.model = folder, folder
                self.client = Client(base_url=MLX_URL, api_key="mlx")
                up = server_up(MLX_URL)
                return [("ok", f"Model: {self.label} (local MLX). " + (
                    "It loads on your next message." if up else
                    "The server starts with your next message, or /server start now."))]
            self.use_api(arg)
            out = [("ok", f"Model: {arg} on {BASE_URL}")]
            near = similar_models(arg)
            if near:
                out.append(("info", f"For local MLX, /model {' or '.join(near)}."))
            return out

        if cmd == "/models":
            client = Client(base_url=BASE_URL, api_key=api_key()[0])
            ids = sorted(m.id for m in client.models.list())
            hits = [i for i in ids if arg.lower() in i.lower()]
            more = f" (first 60; narrow with /models <filter>)" if len(hits) > 60 else ""
            return [("info", f"{len(hits)} models on {BASE_URL}{more}:")] + [
                ("info", "  " + i) for i in hits[:60]]

        if cmd == "/server" and not self.mlx and not arg.startswith("start "):
            return self.api_server(arg)

        if cmd == "/server":
            if arg.startswith("start"):
                name = arg[5:].strip()
                if name:
                    # Only a local name: /model would take anything else as a model id on BASE_URL.
                    out = (self.command("/model", name) if find_model_dir(name) else
                           [("error", f"No local MLX model called {name}; {did_you_mean(name)}")])
                    if out[0][0] != "ok":
                        return out
                elif not self.mlx:
                    return [("warn", "Not using a local model: /server start <name>, see /model")]
                if server_up(MLX_URL):
                    return [("info", f"MLX server already up on :{MLX_PORT}.")]
                self.ensure()
                return [("ok", f"MLX server up on :{MLX_PORT} with {self.label}.")]
            if arg == "stop":
                if mlx_status() and shutdown_mlx():
                    self.proc = None
                    return [("ok", "MLX server stopped, and its memory freed" + (
                        "; your next message starts it again." if self.mlx else "."))]
                if self.stop_mlx():
                    return [("ok", "MLX server stopped" + (
                        "; your next message starts it again." if self.mlx else "."))]
                if server_up(MLX_URL):
                    return [("warn", f"The MLX server on :{MLX_PORT} wasn't started by "
                                     "chitchat, so it's left running.")]
                return [("info", "MLX server isn't running.")]
            if arg:
                return [("warn", "Usage: /server [start [model]|stop]")]
            status = mlx_status()
            if status:
                return [("info", describe_mlx(status))]
            up = server_up(MLX_URL)
            state = ("down" if not up else
                     f"up, started by chitchat (pid {self.proc.pid})" if self.proc and self.proc.poll() is None
                     else "up, started elsewhere")
            return [("info", f"MLX server on :{MLX_PORT}: {state}. Model: {self.label}"
                             + (" (local MLX)" if self.mlx else f" on {BASE_URL}"))]

        if cmd == "/key":
            if arg == "forget":
                account, ok = forget_key()
                if not self.mlx:
                    self.use_api(self.model)
                return [("ok" if ok else "info",
                         f"Key for {account} {'removed from' if ok else 'not in'} the Keychain.")]
            if arg in ("", "status"):
                key, where = api_key()
                if key == "none":
                    return [("info", f"No key for {key_account()}. /key adds one, typed hidden.")]
                return [("info", f"Key for {key_account()}: {masked(key)}, from {where}.")]
            return [("warn", "Usage: /key (asks for it, hidden), /key status, /key forget")]

        return None

    def api_server(self, arg):
        """/server [start|stop] for the server on BASE_URL."""
        up = server_up(BASE_URL)
        ours = self.api_started and (up or (self.api_proc and self.api_proc.poll() is None))
        if arg == "start":
            if up:
                return [("info", f"The server at {BASE_URL} is already up.")]
            if not (SERVER_START and is_local(BASE_URL)):
                return [("warn", f"chitchat can't start the server at {BASE_URL}: set SERVER_START"
                                 f" in {CONFIG_FILE} (e.g. ollama serve), or /server start"
                                 " <local model> for MLX.")]
            self.ensure()
            return [("ok", f"Server up at {BASE_URL}.")]
        if arg == "stop":
            if self.stop_api():
                return [("ok", f"Server at {BASE_URL} stopped" + (
                    "; your next message starts it again." if SERVER_START else "."))]
            if up:
                return [("warn", f"The server at {BASE_URL} wasn't started by chitchat,"
                                 " so it's left running.")]
            return [("info", f"No server is running at {BASE_URL}.")]
        if arg:
            return [("warn", "Usage: /server [start [model]|stop]")]
        state = ("down" if not up else "up, started by chitchat" if ours else "up, started elsewhere")
        auto = (f" Your next message starts it ({SERVER_START})." if not up and SERVER_START
                and is_local(BASE_URL) else "")
        return [("info", f"Server at {BASE_URL}: {state}. Model: {self.model}.{auto}")]

    def set_key(self, key):
        """Save a key for BASE_URL's host; returns a list of (level, text)."""
        try:
            account = save_key(key)
        except ValueError as e:
            return [("error", f"Key not saved: {e}")]
        out = [("ok", f"Key for {account} saved in the Keychain ({masked(key)}).")]
        if not self.mlx:
            self.use_api(self.model)
        return out


# --- STORAGE ---
def init_db():
    """Create the tables if they don't exist (threads, and memory's)."""
    folder = os.path.dirname(DB_FILE)
    if os.path.abspath(folder) == os.path.abspath(DATA_DIR):
        private_dir(folder)  # ours; not a folder of yours that holds an older db
    else:
        os.makedirs(folder, exist_ok=True)
    conn = sqlite3.connect(DB_FILE)
    os.chmod(DB_FILE, 0o600)  # SQLite gives its journal files the same
    conn.execute("""CREATE TABLE IF NOT EXISTS threads
                    (id INTEGER PRIMARY KEY AUTOINCREMENT,
                     name TEXT,
                     summary TEXT,
                     buffer TEXT,
                     updated TEXT)""")
    # auto: the name was made by chitchat (from the first message, then a title)
    if "auto" not in [r[1] for r in conn.execute("PRAGMA table_info(threads)")]:
        conn.execute("ALTER TABLE threads ADD COLUMN auto INTEGER DEFAULT 0")
    memory.tables(conn)
    conn.commit()
    conn.close()


def save_thread(thread_id, name, summary, buffer, auto=False):
    """Save or update a thread."""
    conn = sqlite3.connect(DB_FILE)
    if thread_id is None:
        conn.execute(
            "INSERT INTO threads (name, summary, buffer, updated, auto) VALUES (?, ?, ?, ?, ?)",
            (name, summary, json.dumps(buffer), datetime.now().isoformat(), int(auto)),
        )
        thread_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    else:
        conn.execute(
            "UPDATE threads SET name=?, summary=?, buffer=?, updated=?, auto=? WHERE id=?",
            (name, summary, json.dumps(buffer), datetime.now().isoformat(), int(auto), thread_id),
        )
    conn.commit()
    conn.close()
    return thread_id


def load_thread(thread_id):
    """Load a thread by ID: (name, summary, buffer, auto)."""
    conn = sqlite3.connect(DB_FILE)
    row = conn.execute(
        "SELECT name, summary, buffer, auto FROM threads WHERE id=?", (thread_id,)
    ).fetchone()
    conn.close()
    if row:
        return row[0], row[1], json.loads(row[2]), bool(row[3])
    return None, EMPTY, [], False


def list_threads():
    """All threads, most recently updated first."""
    conn = sqlite3.connect(DB_FILE)
    rows = conn.execute(
        "SELECT id, name, updated FROM threads ORDER BY updated DESC"
    ).fetchall()
    conn.close()
    return rows


def threads_to_search():
    """Every thread as (id, updated, text), the text being its name, summary
    and your messages: what /resume <words> compares with."""
    conn = sqlite3.connect(DB_FILE)
    rows = conn.execute("SELECT id, updated, name, summary, buffer FROM threads").fetchall()
    conn.close()
    out = []
    for tid, updated, name, summary, buffer in rows:
        said = [plain(m["content"]) for m in json.loads(buffer or "[]")
                if m.get("role") == "user"]
        text = "\n".join([name or "", "" if summary == EMPTY else summary or "", *said])
        out.append((tid, updated, text[:2000]))
    return out


def delete_thread(thread_id):
    """Delete a thread by ID."""
    conn = sqlite3.connect(DB_FILE)
    deleted = conn.execute("DELETE FROM threads WHERE id=?", (thread_id,)).rowcount
    conn.execute("DELETE FROM thread_vecs WHERE thread_id=?", (thread_id,))
    conn.commit()
    conn.close()
    return deleted > 0


FILE_BLOCK = re.compile(r"<file>\n.*?\n</file>\n\n", re.S)


def plain(text):
    """A message as you typed it: without the memories or the file sent with it."""
    return FILE_BLOCK.sub("", memory.strip_block(text))


def auto_name(text):
    """A thread's name from its first message, until it gets a title."""
    line = next((s.strip() for s in text.splitlines() if s.strip()), "Chat")
    return line if len(line) <= 60 else line[:57].rstrip() + "..."


# --- CONVERSATION ---
class Chat:
    """One conversation: recent messages, a running summary of older ones, and
    long-term memory. With memory on or light, every conversation is saved
    (/resume brings one back); with it off, only those started with /new."""

    def __init__(self, backend, system_prompt="You are a helpful assistant.",
                 memory_mode=None, keep=True):
        self.backend = backend
        self.system_prompt = system_prompt
        self.keep = keep  # False for one-shot questions: nothing is saved
        self.memory = memory.Memory(DB_FILE, memory_mode or MEMORY)
        self.thread_id = None
        self.name = None
        self.auto = False
        self.summary = EMPTY
        self.buffer: list[ChatCompletionMessageParam] = []
        self.recalled = set()  # memories already brought up in this thread
        self.to_learn = None   # (assistant, you, reply) when you corrected it
        self.views = {}        # id(message): what the model knows of your file after it
        self.folded_to = 0     # the conversation's size after it was last compacted
        self.lessons = None    # the lessons as this conversation began (see lessons_block)

    @property
    def client(self):
        return self.backend.client

    @property
    def model(self):
        return self.backend.model

    @property
    def remembering(self):
        """Whether memory is used with this model (it stays on your Mac unless
        MEMORY_CLOUD=on)."""
        return (self.memory.mode != "off" and (self.backend.local or MEMORY_CLOUD)
                and os.path.exists(DB_FILE))

    def warm(self):
        """Load the text encoder in the background, so the first message doesn't wait."""
        if self.remembering and self.memory.mode == "on" and self.keep:
            self.memory.use_encoder(self.backend.encoder_url)
            if self.memory.encoder and server_up(self.memory.encoder.url):
                threading.Thread(target=self.memory.warm, daemon=True).start()

    def lessons_block(self):
        """The lessons for the system prompt. They're read once per conversation
        (and again when it's compacted, or you add one), so learning one mid-chat
        doesn't change the system prompt and make the server read it all again.
        The model has just been corrected anyway."""
        if self.lessons is None:
            self.lessons = self.memory.lessons_block() if self.remembering else ""
        return self.lessons

    def reset(self, name=None):
        self.thread_id, self.name, self.auto = None, name, False
        self.summary, self.buffer = EMPTY, []
        self.recalled, self.to_learn = set(), None
        self.views, self.lessons, self.folded_to = {}, None, 0

    def known_view(self):
        """What the model last saw of your file, as the caller described it
        (see stream's `view`), or None."""
        for m in reversed(self.buffer):
            if id(m) in self.views:
                return self.views[id(m)]
        return None

    def save(self):
        """Save the thread: any with memory on or light, else only those started
        with /new or loaded with /load."""
        if not self.keep or not (self.buffer or self.thread_id):
            return
        if self.memory.mode == "off" and (self.auto or not self.name):
            return
        if not self.name:
            first = next((m["content"] for m in self.buffer if m["role"] == "user"), "")
            self.name, self.auto = auto_name(plain(first)), True
        self.thread_id = save_thread(self.thread_id, self.name, self.summary, self.buffer, self.auto)

    def open_thread(self, tid):
        """Switch to thread `tid`. Returns a list of (level, text)."""
        name, summary, buffer, auto = load_thread(tid)
        if not name:
            return [("error", "Thread not found.")]
        self.save()
        self.reset(name)
        self.thread_id, self.auto = tid, auto
        self.summary, self.buffer = summary, buffer
        last = next((plain(m["content"]) for m in reversed(buffer)
                     if m["role"] == "user"), "")
        out = [("ok", f"Loaded [{tid}] {name}")]
        if last and auto_name(last) != name:
            out.append(("info", f"Last you said: {auto_name(last)}"))
        return out

    def as_markdown(self):
        """The current thread as Markdown: summary of older messages, then recent ones."""
        parts = [f"# {self.name or 'Unsaved chat'}"]
        if self.summary != EMPTY:
            parts.append(f"## Earlier (summary)\n\n{self.summary}")
        for m in self.buffer:
            parts.append(f"## {m['role'].title()}\n\n{plain(m['content'])}")
        return "\n\n".join(parts) + "\n"

    def command(self, line):
        """Run a slash command other than /quit. Returns a list of (level, text)
        with level one of info, ok, warn, error, markdown."""
        cmd, _, arg = line.partition(" ")
        cmd, arg = cmd.lower(), arg.strip()

        if cmd in ("/help", "/?"):
            return [("info", line) for line in help_lines()]

        try:
            out = self.backend.command(cmd, arg)
        except Exception as e:
            return [("error", f"{cmd}: {e}")]
        if out is not None:
            return out

        if cmd == "/new":
            self.save()
            self.reset(arg or f"Thread {datetime.now().strftime('%Y-%m-%d %H:%M')}")
            return [("ok", f"Started new thread: {self.name}")]

        if cmd in ("/load", "/rm"):
            try:
                tid = int(arg)
            except ValueError:
                return [("warn", f"Usage: {cmd} <thread_id>")]
            if cmd == "/rm":
                if not delete_thread(tid):
                    return [("error", f"No thread {tid}; /list shows them.")]
                if self.thread_id == tid:
                    self.reset()
                return [("warn", f"Thread {tid} deleted.")]
            return self.open_thread(tid)

        if cmd == "/resume":
            return self.resume(arg)

        if cmd == "/list":
            threads = list_threads()
            if not threads:
                return [("info", "No threads saved.")]
            shown = threads if arg == "all" else threads[:20]
            more = ([("info", f"  ...and {len(threads) - 20} more: /list all")]
                    if len(threads) > len(shown) else [])
            return [("info", "Threads:")] + [
                ("info", f" {'*' if tid == self.thread_id else ' '}[{tid}] {name}"
                         f"  (updated: {updated[:16]})")
                for tid, name, updated in shown
            ] + more

        if cmd == "/history":
            if self.buffer or self.summary != EMPTY:
                return [("markdown", self.as_markdown())]
            return [("info", "Nothing yet.")]

        if cmd == "/export":
            path = arg or (self.name or "chat").replace("/", "-") + ".md"
            try:
                with open(os.path.expanduser(path), "w") as f:
                    f.write(self.as_markdown())
                return [("ok", f"Exported to {path}")]
            except OSError as e:
                return [("error", f"Export failed: {e}")]

        if cmd == "/clear":
            # A saved thread is kept as it was; the fresh start is saved too,
            # as a new thread with the same name (or a new name of its own).
            old_id, name = self.thread_id, None if self.auto else self.name
            self.save()
            self.reset(name)
            kept = " What chitchat remembers (/memories) is kept."
            if old_id:
                return [("warn", f"Started afresh. [{old_id}] {self.name or 'That thread'} is kept"
                                 " as it was; from here on is saved as a new thread." + kept)]
            return [("warn", "Started afresh." + kept)]

        if cmd in ("/remember", "/lesson", "/memories", "/forget", "/memory"):
            return self.memory_command(cmd, arg)

        return [("warn", f"Unknown command {cmd}; /help lists them.")]

    def resume(self, words):
        """/resume: back to your last thread, or the one that best matches `words`."""
        others = [t for t in list_threads() if t[0] != self.thread_id]
        if not others:
            return [("info", "No other threads saved yet.")]
        if not words:
            return self.open_thread(others[0][0])
        self.memory.use_encoder(self.backend.encoder_url)
        names = {tid: name for tid, name, _ in others}
        tid, near = self.memory.find_thread(words, [t for t in threads_to_search() if t[0] in names])
        near = ", ".join(f"[{t}] {names[t]}" for t in near)
        if tid is None:
            return [("info", f"No thread clearly matches “{words}”"
                             + (f". The closest: {near} (/load <id>)." if near else "; /list shows them all."))]
        out = self.open_thread(tid)
        if near:
            out.append(("info", f"Or perhaps {near} (/load <id>)."))
        return out

    def memory_command(self, cmd, arg):
        mem = self.memory
        if cmd == "/memory":
            if arg in memory.MODES:
                mem.mode, self.lessons = arg, None
                return [("ok", {
                    "on": "Memory on: lessons apply, relevant facts come back, and new ones are learned.",
                    "light": "Memory light: lessons apply; nothing is searched or learned.",
                    "off": "Memory off: none is used, and this conversation isn't saved from here on.",
                }[arg])]
            if arg:
                return [("warn", "Usage: /memory [on|light|off]")]
            lessons, facts = mem.counts()
            out = [("info", f"Memory: {mem.mode}. {lessons} lesson{'s' * (lessons != 1)}, "
                            f"{facts} fact{'s' * (facts != 1)} (/memories lists them).")]
            if mem.mode != "off" and not self.remembering:
                out.append(("info", f"Not used with {self.backend.label} on {BASE_URL}, so what it"
                                    " knows stays on your Mac. MEMORY_CLOUD=on allows it."))
            elif mem.mode == "on":
                mem.use_encoder(self.backend.encoder_url)
                if mem.encoder and mem.embed(["status"], "query") is not None:
                    out.append(("info", f"Facts are found by meaning ({mem.encoder.model})."))
                else:
                    out.append(("info", f"Facts are found by the words they share: {mem.why_not}."))
            return out

        if cmd in ("/remember", "/lesson"):
            if not arg:
                return [("warn", "Usage: /remember <a fact about you or your work>, or"
                                 " /lesson <how you want things done>")]
            if mem.mode == "off":
                return [("warn", "Memory is off, so nothing's kept: /memory on (or light) first.")]
            mem.use_encoder(self.backend.encoder_url)
            mid, how = mem.remember(arg, "fact" if cmd == "/remember" else "lesson", self.thread_id)
            if cmd == "/lesson":
                self.lessons = None  # you asked for it: it applies from your next message
            what = "Remembered" if cmd == "/remember" else "Lesson noted"
            return [("ok", f"{what} [{mid}]" + (", in place of a similar one" if how == "replaced" else "")
                           + (": it comes up when it's relevant." if cmd == "/remember"
                              else ": it applies in every chat."))]

        if cmd == "/forget":
            try:
                mid = int(arg)
            except ValueError:
                return [("warn", "Usage: /forget <id> (/memories shows them)")]
            if mem.forget(mid):
                self.lessons = None
                return [("ok", f"Forgotten [{mid}].")]
            return [("error", f"No memory {mid}; /memories shows them.")]

        rows = mem.listing(arg)
        if not rows:
            return [("info", "Nothing remembered yet. /remember and /lesson add to it, and with"
                             " memory on it learns as you chat." if not arg
                     else f"Nothing remembered about “{arg}”.")]
        out = []
        for kind, title in (("lesson", "Lessons, followed in every chat:"),
                            ("fact", "Facts, brought up when they're relevant:")):
            some = [r for r in rows if r[1] == kind]
            if some:
                out.append(("info", title))
                out += [("info", f"  [{mid}] {text}") for mid, _, text in some[:60]]
                if len(some) > 60:
                    out.append(("info", f"  ...and {len(some) - 60} more: /memories <words> narrows it."))
        return out + [("info", "/forget <id> removes one.")]

    def stream(self, user_text, note="", said=None, view=None):
        """Yield the reply in pieces. `note` goes before your message (the file
        you're editing, in a <file> block); `view` is what the model then knows
        of that file (known_view returns it, and compact carries it on). `said`
        is what you typed, if user_text adds more (a selection, say): memory
        uses it. The exchange is kept only if the reply completes; close the
        generator to abandon it.

        Everything that changes goes into the messages, which are only ever
        added to: the server keeps the conversation so far, and only has to
        read what's new (see chitchat_serve.py)."""
        said = said if said is not None else user_text
        hits = []
        if self.remembering:
            self.memory.use_encoder(self.backend.encoder_url)
            hits = self.memory.recall(said, self.recalled)
        self.recalled |= {i for i, _ in hits}
        # Memories go at the start of your message, and stay in the history,
        # so the start of the conversation (which the server keeps) never changes.
        before = self.buffer[-1]["content"] if self.buffer and self.buffer[-1]["role"] == "assistant" else ""
        asked = {"role": "user", "content": memory.block([t for _, t in hits]) + note + user_text}
        self.buffer.append(asked)
        if view is not None:
            self.views[id(asked)] = view
        try:
            text = ""
            for piece in self.stream_once(self.payload(self.buffer)):
                text += piece
                yield piece
        except BaseException:
            self.buffer.pop()  # don't keep a question that never got an answer
            self.views.pop(id(asked), None)
            raise
        self.buffer.append({"role": "assistant", "content": text})
        if self.remembering and self.memory.mode == "on" and self.keep and memory.CORRECTION.match(said):
            self.to_learn = (before, said, text)
        self.save()

    def payload(self, messages) -> list[ChatCompletionMessageParam]:
        """The system prompt, then `messages`. The system prompt only changes
        when the conversation is compacted."""
        return [{"role": "system",
                 "content": f"{self.system_prompt}{self.lessons_block()}"
                            f"\n\nKey facts from past: {self.summary}"}] + list(messages)

    def stream_once(self, messages):
        """Yield the reply to `messages` in pieces, without keeping anything in
        the conversation. Close the generator to stop it early."""
        response = self.client.chat.completions.create(
            model=self.model, messages=messages, temperature=MODEL_TEMP, stream=True
        )
        try:
            for chunk in response:
                if chunk.choices and chunk.choices[0].delta.content:
                    yield chunk.choices[0].delta.content
        finally:
            response.close()  # stops generation on the server if we bail early

    def ask(self, system, user):
        """One quick, non-streamed answer, for memory's housekeeping."""
        response = self.client.chat.completions.create(
            model=self.model, temperature=0,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}])
        return response.choices[0].message.content or ""

    def recent(self, limit=6000):
        """The latest messages as plain text, newest kept, up to `limit` characters."""
        parts, used = [], 0
        for m in reversed(self.buffer):
            part = f"{m['role'].title()}: {plain(m['content'])}"
            if used + len(part) > limit:
                break
            parts.append(part)
            used += len(part)
        return "\n\n".join(reversed(parts))

    def size(self):
        return sum(len(m["content"]) for m in self.buffer)

    def needs_compact(self):
        """Over HISTORY_CHARS, and grown by a quarter of it since last time (a
        big file can keep it over: then it waits for more to fold away)."""
        return (len(self.buffer) >= 4 and self.size() > HISTORY_CHARS
                and self.size() > self.folded_to + HISTORY_CHARS / 4)

    def after_reply(self):
        """Memory's housekeeping after a reply: learn from a correction, fold old
        messages into the summary (and learn from them). Returns what's worth
        saying, as a list of (level, text)."""
        out = []
        if self.to_learn:
            out += self.learn(*self.to_learn)
            self.to_learn = None
        if self.needs_compact():
            out += self.compact()
            self.prewarm()
        out += self.memory.notices
        self.memory.notices = []
        return out

    def carry_view(self, old, kept):
        """The file the model saw in the messages being folded away goes with
        the first one kept, as the model knew it then, so the diffs after it
        still make sense."""
        carried = next((self.views[id(m)] for m in reversed(old) if id(m) in self.views), None)
        for m in old:
            self.views.pop(id(m), None)
        if not carried or not kept:
            return
        first = kept[0]
        own = self.views.get(id(first))
        if own is not None and own.full:
            return  # it has the whole file already
        head = memory.BLOCK.match(first["content"])
        at = head.end() if head else 0
        first["content"] = first["content"][:at] + carried.render() + first["content"][at:]
        if own is None:
            self.views[id(first)] = carried

    def prewarm(self):
        """After compacting, have chitchat's MLX server read the new start of the
        conversation now, in the background, rather than with your next message.
        It reads up to your last message: the reply after it is laid out
        differently once it's no longer the last one."""
        if not self.backend.encoder_url or not self.keep:
            return
        asked = [i for i, m in enumerate(self.buffer) if m["role"] == "user"]
        if not asked:
            return
        messages = self.payload(self.buffer[:asked[-1] + 1])

        def read():
            try:
                self.client.chat.completions.create(model=self.model, messages=messages,
                                                    max_tokens=1, temperature=0)
            except Exception:
                pass  # it was only to save time later
        self.warming = threading.Thread(target=read, daemon=True)
        self.warming.start()

    def learn(self, before, said, reply):
        """You corrected the assistant, or said how you like things: keep it as a lesson."""
        talk = (f"Assistant said:\n{plain(before)[-1500:]}\n\n" if before else "")
        talk += f"User said:\n{said}\n\nAssistant replied:\n{reply[:800]}"
        try:
            lesson = self.ask(memory.LEARN_PROMPT, talk).strip().strip('"')
        except Exception:
            return []
        if not lesson or lesson.upper().startswith("NONE") or len(lesson) > 300:
            return []
        mid, _ = self.memory.remember(lesson, "lesson", self.thread_id, source="correction")
        return [("ok", f"Noted for next time [{mid}]: {lesson} (/forget {mid} if not)")]

    def compact(self):
        """Fold the oldest messages into the running summary so no facts are
        lost; with memory on, also pick out facts and lessons to keep, and a
        title. Returns a list of (level, text)."""
        # Fold whole exchanges, oldest first, until what's left (with the file,
        # which goes with it) is at most half of HISTORY_CHARS; keep the last.
        k = 2
        while k < len(self.buffer) - 2:
            view = next((self.views[id(m)] for m in reversed(self.buffer[:k]) if id(m) in self.views), None)
            left = sum(len(m["content"]) for m in self.buffer[k:]) + (len(view.render()) if view else 0)
            if left <= HISTORY_CHARS / 2:
                break
            k += 2
        old = self.buffer[:k]
        combined = "\n".join(f"{m['role']}: {plain(m['content'])}" for m in old)
        mining = self.remembering and self.memory.mode == "on" and self.keep
        system = ("Merge the existing summary and the new messages into "
                  "concise bullet points of facts.")
        user = f"Existing summary:\n{self.summary}\n\nNew messages:\n{combined}"
        if mining:
            system = memory.MINE_PROMPT
            known = self.memory.lessons() + self.memory.texts(self.recalled)
            if known:
                user += ("\n\nAlready remembered (don't repeat these under FACTS or LESSONS):\n"
                         + "\n".join(f"- {t}" for t in known)[:3000])
        # Drop the messages only once their summary is in, so an error or
        # Ctrl-C here loses nothing; we just try again after the next reply.
        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                temperature=MODEL_TEMP if not mining else 0.2,
            )
            summary = response.choices[0].message.content
        except Exception:
            return []  # keep what we had rather than losing it
        if not summary:
            return []
        found = memory.parse_mined(summary) if mining else None
        if found:
            summary = found["summary"]
        self.carry_view(old, self.buffer[len(old):])
        self.summary, self.buffer = summary, self.buffer[len(old):]
        self.folded_to = self.size()
        self.lessons = None  # the system prompt changes now anyway
        out = []
        if found:
            kept = {"fact": 0, "lesson": 0}
            for kind in ("fact", "lesson"):
                for text in found[kind + "s"]:
                    try:
                        mid, how = self.memory.remember(text, kind, self.thread_id, source="summary")
                    except ValueError:
                        continue
                    kept[kind] += how != "kept"
                    if kind == "fact":
                        self.recalled.add(mid)  # it's in the summary, so no need to bring it up
            if self.auto and found["title"]:
                self.name = found["title"]
            said = [f"{n} {k}{'s' * (n != 1)}" for k, n in kept.items() if n]
            if said:
                out.append(("info", "Remembered " + " and ".join(said) + " from this chat (/memories)."))
        self.save()
        return out
