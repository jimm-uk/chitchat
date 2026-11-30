"""chitchat's model server: a lean, OpenAI-compatible MLX server for one person.

Shared by every chitchat session (the Vim bar, the terminal chat, one-shot
questions), so the model is loaded once and stays loaded until it has been
idle for --idle minutes. Compared with mlx_lm.server it:

  * generates about 19% faster: no per-request memory wiring, and all MLX work
    on one thread
  * reuses the conversation so far on each turn, including for models whose
    cache can't be cut back (Qwen3.6's linear attention), where mlx_lm.server
    reprocesses the whole conversation every turn: 0.2 s instead of 4 s
  * keeps a few conversations' caches (MLX_SLOTS, default 3), so a one-shot
    question doesn't throw away the Vim chat's
  * caps MLX's buffer pool (MLX_CACHE_LIMIT, default 2GB) and wires only the
    weights plus 2 GB (MLX_WIRED_LIMIT), and frees the old model before loading
    a new one
  * uses each model's generation_config.json sampling for anything a request
    leaves out
  * GET /v1/status says what's loaded and when it unloads; POST /v1/shutdown
    stops it
  * POST /v1/embeddings serves chitchat's long-term memory: the text encoder
    in --embed-model (see chitchat_embed.py) loads on the first request and
    stays beside the chat model (about 290 MB). Besides the usual "input", it
    takes "input_type": "query" or "document"

usage: chitchat_serve.py --model DIR [--host 127.0.0.1] [--port 8080]
                         [--idle MINUTES] [--chat-template-args JSON]
                         [--embed-model DIR]
Only chat completions and embeddings are served (no tools, images or
logprobs): for those, use mlx_lm.server (MLX_SERVER=mlx_lm).

Author: Jim Morrish
License: MIT
"""
import argparse
import gc
import json
import os
import queue
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import mlx.core as mx
import mlx_lm.generate as _generate
from mlx_lm import load, stream_generate
from mlx_lm.models.cache import make_prompt_cache
from mlx_lm.sample_utils import make_sampler
from mlx_lm.utils import _parse_size

GB = 1 << 30

ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
ap.add_argument("--model", required=True, help="model folder loaded at start")
ap.add_argument("--host", default="127.0.0.1")
ap.add_argument("--port", type=int, default=8080)
ap.add_argument("--idle", type=float, default=15, help="minutes idle before exiting (0: never)")
ap.add_argument("--chat-template-args", default='{"enable_thinking":false}')
ap.add_argument("--embed-model", default=os.path.expanduser("~/models/embeddinggemma-2-text"),
                help="text encoder for /v1/embeddings, loaded when first asked for")
args = ap.parse_args()
TEMPLATE_ARGS = json.loads(args.chat_template_args)
SLOTS = int(os.environ.get("MLX_SLOTS", "3"))

mx.set_cache_limit(_parse_size(os.environ.get("MLX_CACHE_LIMIT", "2GB")))


# stream_generate wires the model's memory and unwires it again on every call,
# walking every weight to size it. We wire once, when a model loads.
@contextmanager
def _wired_once(*_args, **_kwargs):
    yield


_generate.wired_limit = _wired_once


def log(text):
    print(f"{time.strftime('%H:%M:%S')} {text}", file=sys.stderr, flush=True)


# --- the model, and conversation caches ---
class Slot:
    """One conversation's cache. `tokens` are the prompt tokens it holds. For
    caches that can't be cut back, `mark` is a checkpoint at the end of the last
    request's messages (before the reply), to restore before the next turn."""

    def __init__(self, model):
        self.cache = make_prompt_cache(model)
        self.trimmable = all(c.is_trimmable() for c in self.cache)
        self.tokens, self.mark, self.used = [], None, time.monotonic()

    def checkpoint(self):
        # Offsets for trimmable layers; for the others, references to their state
        # arrays, which are replaced rather than written in place.
        self.mark = [c.offset if c.is_trimmable() else list(c.cache) for c in self.cache]

    def restore(self):
        for c, m in zip(self.cache, self.mark):
            if c.is_trimmable():
                c.trim(c.offset - m)
            else:
                c.cache = list(m)

    def reusable(self, full, base):
        """How many tokens of this prompt the slot already holds."""
        if self.trimmable:
            n = 0
            for a, b in zip(self.tokens, full[:-1]):  # feed at least one token
                if a != b:
                    break
                n += 1
            return n
        old = self.tokens
        return len(old) if self.mark is not None and old and base[:len(old)] == old else 0


class Model:
    def __init__(self):
        self.path = self.model = self.tok = None
        self.gen = {}
        self.slots = []

    def use(self, path):
        path = args.model if not path or path == "default_model" else str(Path(path).expanduser())
        if path == self.path:
            return
        if not (Path(path) / "config.json").is_file():
            raise ValueError(f"no model at {path}")
        self.unload()
        log(f"loading {path}")
        t0 = time.monotonic()
        self.model, self.tok = load(path)
        weights = sum(f.stat().st_size for f in Path(path).glob("*.safetensors"))
        wired = os.environ.get("MLX_WIRED_LIMIT")
        mx.set_wired_limit(min(_parse_size(wired) if wired else weights + 2 * GB,
                               mx.device_info()["max_recommended_working_set_size"]))
        try:
            gen = json.loads((Path(path) / "generation_config.json").read_text())
            self.gen = gen if gen.get("do_sample", True) else {}
        except (OSError, ValueError):
            self.gen = {}
        self.path = path
        log(f"loaded in {time.monotonic() - t0:.1f}s, {mx.get_active_memory() / GB:.1f} GB")

    def unload(self):
        if self.model is None:
            return
        # Free the old model before loading another, so both aren't resident at once.
        self.slots = []
        self.model = self.tok = self.path = None
        gc.collect()
        mx.clear_cache()

    def template(self, msgs, gen, extra):
        kwargs = {**TEMPLATE_ARGS, **(extra or {})}
        try:
            return self.tok.apply_chat_template(msgs, add_generation_prompt=gen, **kwargs)
        except TypeError:
            return self.tok.apply_chat_template(msgs, add_generation_prompt=gen)

    def prefill(self, cache, ids, step=2048):
        for i in range(0, len(ids), step):
            self.model(mx.array(ids[i:i + step])[None], cache=cache)
            mx.eval([c.state for c in cache])

    def prepare(self, msgs, extra):
        """Pick the slot that already holds most of this prompt and bring it up
        to date. Returns (slot, tokens still to feed, tokens reused)."""
        full = self.template(msgs, True, extra)
        base = self.template(msgs, False, extra)
        if full[:len(base)] != base:
            base = []  # an odd template: no checkpoint, so no reuse next time
        best, reused = None, 0
        for slot in self.slots:
            n = slot.reusable(full, base)
            if n > reused:
                best, reused = slot, n
        if best is None:
            if len(self.slots) >= SLOTS:
                self.slots.remove(min(self.slots, key=lambda s: s.used))
            best = Slot(self.model)
            self.slots.append(best)
        best.used = time.monotonic()
        if best.trimmable:
            held = best.cache[0].offset if best.cache else 0
            if reused < held:
                for c in best.cache:
                    c.trim(c.offset - reused)
            best.tokens = full[:reused]
            return best, full[reused:], reused
        if reused:
            best.restore()
        elif best.mark is not None:  # an old conversation: start afresh
            best.cache, best.tokens, best.mark = make_prompt_cache(self.model), [], None
        if not base:
            best.tokens, best.mark = [], None
            return best, full, 0
        self.prefill(best.cache, base[reused:])
        best.tokens = base
        best.checkpoint()
        return best, full[len(base):], reused


class Embedder:
    """The text encoder, loaded on first use (on the worker thread, like all MLX work)."""

    def __init__(self):
        self.encoder = None

    def embed(self, texts, kind):
        if self.encoder is None:
            if not (Path(args.embed_model) / "config.json").is_file():
                raise ValueError(f"no text encoder at {args.embed_model}; fetch it with: "
                                 f"{Path(__file__).parent / '.venv/bin/python'} "
                                 f"{Path(__file__).parent / 'chitchat_embed.py'} fetch")
            from chitchat_embed import Encoder
            t0 = time.monotonic()
            self.encoder = Encoder(args.embed_model)
            log(f"text encoder loaded in {time.monotonic() - t0:.1f}s")
        return self.encoder.embed(texts, kind)


MODEL = Model()
EMBED = Embedder()
JOBS = queue.Queue()
BUSY = threading.Event()
LAST_USED = [time.monotonic()]


def worker():
    """All MLX work happens on this one thread, and so on one GPU stream."""
    try:
        MODEL.use(args.model)
    except Exception as e:
        log(f"couldn't load {args.model}: {e}")
        os._exit(1)
    while True:
        job = JOBS.get()
        BUSY.set()
        body, out = job["body"], job["out"]
        if job.get("kind") == "embed":
            try:
                out.put(("done", EMBED.embed(body["texts"], body["kind"])))
            except Exception as e:
                log(f"embeddings: {type(e).__name__}: {e}")
                out.put(("error", str(e)))
            finally:
                LAST_USED[0] = time.monotonic()
                BUSY.clear()
            continue
        try:
            MODEL.use(body.get("model"))
            g = MODEL.gen
            sampler = make_sampler(
                temp=body.get("temperature", g.get("temperature", 0.7)),
                top_p=body.get("top_p", g.get("top_p", 1.0)),
                top_k=body.get("top_k", g.get("top_k", 0)),
                min_p=body.get("min_p", g.get("min_p", 0.0)))
            slot, rest, reused = MODEL.prepare(body["messages"], body.get("chat_template_kwargs"))
            prompt_tokens = len(slot.tokens) + len(rest)
            made, finish = [], "length"
            for r in stream_generate(MODEL.model, MODEL.tok, rest,
                                     max_tokens=body.get("max_tokens") or 8192,
                                     sampler=sampler, prompt_cache=slot.cache):
                if job["cancel"]:
                    finish = "cancelled"
                    break
                made.append(r.token)
                if r.text:
                    out.put(("text", r.text))
                if r.finish_reason:
                    finish = r.finish_reason
            if slot.trimmable:  # the cache now holds these too
                slot.tokens = slot.tokens + list(rest) + made[:-1]
            out.put(("done", finish, {"prompt_tokens": prompt_tokens,
                                      "completion_tokens": len(made),
                                      "total_tokens": prompt_tokens + len(made),
                                      "prompt_tokens_reused": reused}))
            log(f"{prompt_tokens} prompt tokens ({reused} reused), {len(made)} generated, {finish}")
        except Exception as e:
            MODEL.slots = []  # a failed prefill can leave a cache half-updated
            log(f"error: {type(e).__name__}: {e}")
            out.put(("error", f"{type(e).__name__}: {e}"))
        finally:
            LAST_USED[0] = time.monotonic()
            BUSY.clear()


def idle_watch(server):
    """Exit once nothing has been asked for --idle minutes, freeing the memory."""
    limit = args.idle * 60
    while True:
        time.sleep(min(30, max(limit / 4, 1)))
        if not BUSY.is_set() and JOBS.empty() and time.monotonic() - LAST_USED[0] > limit:
            log(f"idle for {args.idle:g} min: exiting")
            server.shutdown()
            return


# --- HTTP ---
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def send_json(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.rstrip("/")
        if path == "/v1/models":
            self.send_json({"object": "list", "data": [
                {"id": MODEL.path or args.model, "object": "model", "owned_by": "chitchat"}]})
        elif path == "/v1/status":
            left = None if not args.idle else max(0, args.idle * 60 - (time.monotonic() - LAST_USED[0]))
            self.send_json({"server": "chitchat", "pid": os.getpid(), "model": MODEL.path,
                            "loading": MODEL.path is None, "busy": BUSY.is_set(),
                            "idle_minutes": args.idle,
                            "unloads_in_s": None if BUSY.is_set() or left is None else round(left),
                            "memory_gb": round(mx.get_active_memory() / GB, 1),
                            "conversations": len(MODEL.slots),
                            "embedder": EMBED.encoder.name if EMBED.encoder else None})
        else:
            self.send_json({"error": {"message": "not found"}}, 404)

    def do_POST(self):
        path = self.path.rstrip("/")
        if path == "/v1/shutdown":
            self.send_json({"ok": True})
            log("asked to stop")
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if path == "/v1/embeddings":
            return self.embeddings()
        if path != "/v1/chat/completions":
            return self.send_json({"error": {"message": "not found"}}, 404)
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            assert isinstance(body.get("messages"), list) and body["messages"]
        except (ValueError, AssertionError):
            return self.send_json({"error": {"message": "expected JSON with messages"}}, 400)
        LAST_USED[0] = time.monotonic()
        job = {"body": body, "out": queue.Queue(), "cancel": False}
        JOBS.put(job)
        stream = body.get("stream", False)
        rid, created = "chatcmpl-" + uuid.uuid4().hex[:12], int(time.time())

        def event(delta, finish=None, usage=None):
            d = {"id": rid, "object": "chat.completion.chunk", "created": created,
                 "model": MODEL.path, "choices": [
                     {"index": 0, "delta": delta, "finish_reason": finish}]}
            if usage:
                d["usage"], d["choices"] = usage, []
            self.wfile.write(b"data: " + json.dumps(d).encode() + b"\n\n")
            self.wfile.flush()

        try:
            if stream:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                event({"role": "assistant", "content": ""})
            text = ""
            while True:
                kind, *val = job["out"].get()
                if kind == "text":
                    text += val[0]
                    if stream:
                        event({"content": val[0]})
                elif kind == "error":
                    if not stream:
                        return self.send_json({"error": {"message": val[0]}}, 500)
                    self.wfile.write(b"data: " + json.dumps({"error": {"message": val[0]}}).encode()
                                     + b"\n\n")
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.close_connection = True
                    return
                else:
                    finish, usage = val
                    break
            if stream:
                event({}, finish)
                if (body.get("stream_options") or {}).get("include_usage"):
                    event({}, usage=usage)
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                self.close_connection = True
            else:
                self.send_json({"id": rid, "object": "chat.completion", "created": created,
                                "model": MODEL.path, "usage": usage, "choices": [
                                    {"index": 0, "finish_reason": finish,
                                     "message": {"role": "assistant", "content": text}}]})
        except (BrokenPipeError, ConnectionResetError):
            job["cancel"] = True  # the client went away (Ctrl-C): stop generating


    def embeddings(self):
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            texts = body["input"]
            texts = [texts] if isinstance(texts, str) else texts
            assert texts and all(isinstance(t, str) for t in texts)
            kind = body.get("input_type", "document")
            assert kind in ("query", "document")
        except (ValueError, KeyError, AssertionError, TypeError):
            return self.send_json({"error": {"message": "expected JSON with input: a string or"
                                             " a list of them"}}, 400)
        LAST_USED[0] = time.monotonic()
        job = {"kind": "embed", "body": {"texts": texts, "kind": kind}, "out": queue.Queue()}
        JOBS.put(job)
        kind, val = job["out"].get()
        if kind == "error":
            return self.send_json({"error": {"message": val}}, 500)
        self.send_json({"object": "list", "model": EMBED.encoder.name,
                        "threshold": EMBED.encoder.threshold, "data": [
                            {"object": "embedding", "index": i, "embedding": v}
                            for i, v in enumerate(val)]})


class Server(ThreadingHTTPServer):
    daemon_threads = True


def main():
    server = Server((args.host, args.port), Handler)
    log(f"chitchat_serve on http://{args.host}:{args.port}/v1, pid {os.getpid()}"
        + (f", exits after {args.idle:g} min idle" if args.idle else ""))
    threading.Thread(target=worker, daemon=True).start()
    if args.idle:
        threading.Thread(target=idle_watch, args=(server,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    os._exit(0)  # don't wait for a reply that's still generating


if __name__ == "__main__":
    main()
