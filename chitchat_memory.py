"""
chitchat's long-term memory: what you've told it, and the corrections you've
made, kept in chitchat.db and brought back when they matter.

How much it does is up to you (MEMORY in config.env, --light or --no-memory,
g:chitchat_memory in Vim, or /memory at any time):

  on     the default. Lessons apply in every chat, facts come back when
         they're relevant, and new ones are learned as you go.
  light  lessons only: nothing is searched or learned, and the text encoder
         isn't loaded (it saves about 290 MB and a little time each turn).
  off    no memory at all, and the conversation isn't saved.

Memory is only used with models on your Mac, unless MEMORY_CLOUD=on, so what
it knows doesn't leave it.

There are two kinds of memory:

  lesson  how you want things done, or a correction ("on macOS, use sed -i ''").
          Always in the system prompt. That stays the same from turn to turn,
          so the server's cache of the conversation stays valid: one learned
          mid-chat joins it in your next conversation (the model has just
          been corrected, so it knows already).
  fact    something about you or your work. Each message is compared with
          them by meaning (with chitchat's MLX server and its text encoder, see
          chitchat_embed.py), or else by the words they share. The few that
          match go at the start of your message, and stay there in the
          history, again so the cache stays valid.

New memories come from the rolling summary (see Chat.compact), from replies
to a message that corrects the assistant, and from /remember and /lesson.

Author: Jim Morrish
License: MIT
"""

import json
import math
import re
import sqlite3
import threading
import urllib.error
import urllib.request
from datetime import datetime

np = None  # numpy, loaded when meaning is first needed (see numpy_ok)


def numpy_ok():
    """Import numpy on first use, so start-up and runs that never search by
    meaning (--light, --no-memory, cloud models) don't wait for it. False if
    it isn't installed: then only the word-matching search."""
    global np
    if np is None:
        try:
            import numpy
        except ImportError:
            return False
        np = numpy
    return True


MODES = ("on", "light", "off")
TOP = 3                # facts brought up per message, at most
LESSON_CHARS = 2000    # lessons in the system prompt, at most (about 500 tokens)
# How alike two memories must be to count as the same one, by where the new
# one comes from (measured: rewordings of one fact score 0.81-0.96, different
# facts up to 0.82, and opposites like "prefers A to B" / "B to A" 0.99):
SAME = 0.92            # /remember and /lesson: it replaces the old one
CLOSE = 0.85           # a correction replaces anything this close; the summary's
                       # picks are skipped (they tend to restate what's known)
# /resume <words>: the best thread must score this, and beat the next by
# MARGIN (measured: right matches 0.67-0.77, the rest up to 0.65).
THREAD_MATCH, MARGIN = 0.65, 0.03
BLOCK = re.compile(r"\A<memories>\n.*?\n</memories>\n\n", re.S)

# A message that corrects the assistant, or says how things should be done.
CORRECTION = re.compile(
    r"^\W*(no\b|nope\b|wrong\b|incorrect\b|not quite\b|actually\b|that'?s (not|wrong|incorrect)"
    r"|that is (not|wrong)|it'?s not\b|you'?re wrong|you are wrong|don'?t\b|do not\b|never\b"
    r"|always\b|stop\b|please don'?t|i (said|told you|meant|prefer)\b|instead\b"
    r"|from now on|remember\b|in future|next time)", re.I)

STOP = set("""a an the is are was were be been being do does did i me my mine you your yours
what which who whom when where why how to of in on for at by with from and or not no this that
these those it its can could should would will shall may might must give tell about any some
please want need make let get our we us there here up out so if than then just also into over
more most very really thing things something have has had am i'm it's that's don't""".split())
WORD = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+/-]*[A-Za-z0-9_+]|[A-Za-z0-9]")


def now():
    return datetime.now().isoformat(timespec="seconds")


def strip_block(text):
    """A message without the memories put at its start."""
    return BLOCK.sub("", text, count=1)


def block(texts):
    return ("<memories>\nFrom earlier conversations with this user:\n"
            + "\n".join(f"- {t}" for t in texts) + "\n</memories>\n\n") if texts else ""


def words(text):
    """The words worth matching on, lower case."""
    return {w.lower() for w in WORD.findall(text)} - STOP


def identifier(word):
    return bool(re.search(r"[_./+]|\d", word))


def tables(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,          -- lesson | fact
            text TEXT NOT NULL,
            thread_id INTEGER,           -- where it was learned, if anywhere
            created TEXT, used TEXT, uses INTEGER DEFAULT 0,
            vec BLOB, vec_model TEXT);   -- float16, from the text encoder
        CREATE TABLE IF NOT EXISTS thread_vecs (
            thread_id INTEGER PRIMARY KEY, updated TEXT, vec_model TEXT, vec BLOB);""")


class Unavailable(Exception):
    pass


class Encoder:
    """chitchat_serve.py's /v1/embeddings, as unit vectors (numpy float32)."""

    def __init__(self, url):
        self.url, self.model, self.threshold = url, None, None

    def embed(self, texts, kind):
        body = json.dumps({"input": texts, "input_type": kind}).encode()
        req = urllib.request.Request(f"{self.url}/embeddings", body,
                                     {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                out = json.load(r)
        except urllib.error.HTTPError as e:
            try:
                why = json.load(e)["error"]["message"]
            except Exception:
                why = f"HTTP {e.code}"
            raise Unavailable(why) from None
        except (OSError, ValueError) as e:
            raise Unavailable(str(e)) from None
        self.model, self.threshold = out.get("model"), out.get("threshold", 0.68)
        return np.array([d["embedding"] for d in out["data"]], dtype=np.float32)


def pack(v):
    return v.astype(np.float16).tobytes()


def unpack(b):
    return np.frombuffer(b, dtype=np.float16).astype(np.float32)


class Memory:
    def __init__(self, db_file, mode="on"):
        self.db_file = db_file
        self.mode = mode if mode in MODES else "on"
        self.encoder = None       # an Encoder while chitchat's MLX server is in use
        self.why_not = None       # why facts are matched by words, if they are
        self.said = set()         # warnings already given
        self.notices = []         # (level, text) to show after the next reply
        self.lock = threading.Lock()
        self.index = None         # (key, ids, texts, matrix, encoder) for the facts
        self.match_rule = (THREAD_MATCH, THREAD_MATCH - 0.02)

    # --- plumbing ---
    def connect(self):
        conn = sqlite3.connect(self.db_file, timeout=10)
        tables(conn)
        return conn

    def use_encoder(self, url):
        """Find facts by meaning with the encoder at `url`, or by words (None)."""
        if (self.encoder.url if self.encoder else None) != url:
            self.encoder = Encoder(url) if url else None
            self.index, self.why_not = None, None if url else "chitchat's MLX server isn't in use"

    def embed(self, texts, kind):
        """Vectors for `texts`, or None (and a note why) if there's no encoder."""
        if self.mode != "on" or not self.encoder or not texts:
            return None
        try:
            if not numpy_ok():  # every vector starts here, so numpy is loaded for the rest
                raise Unavailable("numpy isn't installed (run ./install.sh again to add it)")
            v = self.encoder.embed(texts, kind)
            self.why_not = None
            return v
        except Unavailable as e:
            self.why_not = str(e)
            if self.why_not not in self.said:
                self.said.add(self.why_not)
                self.notices.append(("warn", f"Memory is matching words, not meaning: {e}"))
            return None

    def warm(self):
        """Load the encoder and bring the facts' vectors up to date. For a
        background thread at start-up, so the first message doesn't wait."""
        try:
            with self.lock:
                self._sync()
        except Exception:
            pass

    def _sync(self):
        """Keep `index` in step with the facts in the database, embedding any
        that have no vector from the current encoder."""
        conn = self.connect()
        try:
            key = conn.execute("SELECT count(*), max(id) FROM memories WHERE kind='fact'").fetchone()
            if self.index and self.index[0] == key and self.encoder and self.index[4] == self.encoder.model:
                return
            rows = conn.execute("SELECT id, text, vec, vec_model FROM memories WHERE kind='fact'"
                                " ORDER BY id").fetchall()
            probe = self.embed(["warm up"], "query")
            if probe is None:
                self.index = None
                return
            model = self.encoder.model
            stale = [r for r in rows if r[2] is None or r[3] != model]
            for i in range(0, len(stale), 64):
                part = stale[i:i + 64]
                vecs = self.embed([r[1] for r in part], "document")
                if vecs is None:
                    self.index = None
                    return
                conn.executemany("UPDATE memories SET vec=?, vec_model=? WHERE id=?",
                                 [(pack(v), model, r[0]) for v, r in zip(vecs, part)])
            conn.commit()
            rows = conn.execute("SELECT id, text, vec FROM memories WHERE kind='fact'"
                                " AND vec_model=? ORDER BY id", (model,)).fetchall()
            matrix = (np.stack([unpack(r[2]) for r in rows]) if rows
                      else np.zeros((0, len(probe[0])), dtype=np.float32))
            self.index = (key, [r[0] for r in rows], [r[1] for r in rows], matrix, model)
        finally:
            conn.close()

    # --- reading ---
    def lessons(self):
        """The lessons for the system prompt: newest first, up to LESSON_CHARS."""
        conn = self.connect()
        try:
            rows = conn.execute("SELECT text FROM memories WHERE kind='lesson'"
                                " ORDER BY id DESC").fetchall()
        finally:
            conn.close()
        out, used = [], 0
        for (text,) in rows:
            if used + len(text) > LESSON_CHARS:
                break
            out.append(text)
            used += len(text) + 3
        return out[::-1]  # oldest first, so new ones add to the end

    def lessons_block(self):
        lessons = self.lessons() if self.mode != "off" else []
        if not lessons:
            return ""
        return ("\n\nHow this user wants things done, from earlier conversations; follow it:\n"
                + "\n".join(f"- {t}" for t in lessons))

    def recall(self, text, skip=()):
        """Up to TOP facts relevant to `text`, as [(id, text)], leaving out ids in `skip`."""
        if self.mode != "on" or not text.strip():
            return []
        hits = None
        if self.encoder:
            with self.lock:
                self._sync()
                index = self.index
            if index and len(index[1]):
                q = self.embed([text], "query")
                if q is not None:
                    scores = index[3] @ q[0]
                    order = np.argsort(-scores)
                    hits = [(index[1][i], index[2][i]) for i in order[:TOP + len(skip)]
                            if scores[i] >= self.encoder.threshold and index[1][i] not in skip][:TOP]
            elif index:
                hits = []
        if hits is None:
            hits = self.by_words(text, skip)
        if hits:
            conn = self.connect()
            conn.executemany("UPDATE memories SET used=?, uses=uses+1 WHERE id=?",
                             [(now(), i) for i, _ in hits])
            conn.commit()
            conn.close()
        return hits

    def by_words(self, text, skip=()):
        """Facts sharing at least two uncommon words with `text`, or a name like
        MLX_SLOTS or 8080: the fallback when facts can't be matched by meaning."""
        want = words(text)
        if not want:
            return []
        conn = self.connect()
        rows = conn.execute("SELECT id, text FROM memories WHERE kind='fact'").fetchall()
        conn.close()
        bags = [(i, t, words(t)) for i, t in rows if i not in skip]
        df = {}
        for _, _, bag in bags:
            for w in bag & want:
                df[w] = df.get(w, 0) + 1
        scored = []
        for i, t, bag in bags:
            shared = bag & want
            if len(shared) >= 2 or any(identifier(w) for w in shared):
                scored.append((sum(math.log(1 + len(bags) / df[w]) for w in shared), i, t))
        return [(i, t) for _, i, t in sorted(scored, reverse=True)[:TOP]]

    def texts(self, ids):
        """The texts of memories `ids`."""
        if not ids:
            return []
        conn = self.connect()
        rows = conn.execute(f"SELECT text FROM memories WHERE id IN ({','.join('?' * len(ids))})",
                            list(ids)).fetchall()
        conn.close()
        return [r[0] for r in rows]

    def listing(self, needle=""):
        conn = self.connect()
        rows = conn.execute("SELECT id, kind, text FROM memories ORDER BY kind DESC, id").fetchall()
        conn.close()
        needle = needle.lower()
        return [r for r in rows if needle in r[2].lower()]

    def counts(self):
        conn = self.connect()
        rows = dict(conn.execute("SELECT kind, count(*) FROM memories GROUP BY kind").fetchall())
        conn.close()
        return rows.get("lesson", 0), rows.get("fact", 0)

    # --- writing ---
    def remember(self, text, kind, thread_id=None, source="you"):
        """Keep `text`, from `source`: "you" (/remember, /lesson), "correction"
        or "summary". A memory saying much the same thing is replaced instead,
        or for the summary's picks, kept as it is (unless the new wording is
        fuller). Returns (id, what happened: "new", "replaced" or "kept")."""
        text = " ".join(text.split()).strip(" -•*")
        if not text:
            raise ValueError("nothing to remember")
        conn = self.connect()
        try:
            rows = conn.execute("SELECT id, text, vec, vec_model FROM memories WHERE kind=?",
                                (kind,)).fetchall()
            same = next((r[0] for r in rows if r[1].lower() == text.lower()), None)
            if same is not None and source == "summary":
                return same, "kept"
            vec = self.embed([text], "document")
            model = self.encoder.model if vec is not None else None
            if same is None and vec is not None:
                best = max(((float(unpack(r[2]) @ vec[0]), r[0], r[1]) for r in rows
                            if r[2] is not None and r[3] == model), default=(0, None, ""))
                if source == "summary" and (best[0] >= CLOSE and not (
                        best[0] >= SAME and len(text) >= len(best[2]))):
                    return best[1], "kept"
                if best[0] >= (CLOSE if source in ("correction", "summary") else SAME):
                    same = best[1]
            if same is not None:
                conn.execute("UPDATE memories SET text=?, created=?, vec=?, vec_model=? WHERE id=?",
                             (text, now(), pack(vec[0]) if vec is not None else None, model, same))
                mid = same
            else:
                mid = conn.execute(
                    "INSERT INTO memories (kind, text, thread_id, created, vec, vec_model)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (kind, text, thread_id, now(), pack(vec[0]) if vec is not None else None,
                     model)).lastrowid
            conn.commit()
            self.index = None  # rebuilt on the next search
            return mid, "replaced" if same is not None else "new"
        finally:
            conn.close()

    def forget(self, mid):
        conn = self.connect()
        gone = conn.execute("DELETE FROM memories WHERE id=?", (mid,)).rowcount
        conn.commit()
        conn.close()
        self.index = None
        return gone > 0

    # --- threads, for /resume ---
    def find_thread(self, query, threads):
        """The thread in `threads` ([(id, updated, text)]) that `query` means,
        as (id or None, [ids of the closest others])."""
        ranked = self.rank_threads(query, threads)
        if not ranked:
            return None, []
        (best, tid), rest = ranked[0], ranked[1:]
        sure, close = self.match_rule
        if best >= sure and (not rest or best - rest[0][0] >= MARGIN):
            return tid, [i for s, i in rest[:2] if s >= best - 0.05 and s >= close]
        return None, [i for s, i in ranked[:3] if s >= close]

    def rank_threads(self, query, threads):
        """`threads` as [(id, updated, text)], best match for `query` first, as
        [(score, id)]."""
        if not threads:
            return []
        q = self.embed([query], "query") if self.encoder and self.mode == "on" else None
        if q is None:
            self.match_rule = (0.5, 0.34)  # the share of your words a thread has
            want = words(query)
            return sorted(((len(want & words(t)) / max(1, len(want)), i) for i, _, t in threads),
                          reverse=True)
        conn = self.connect()
        try:
            have = {r[0]: r[1:] for r in conn.execute(
                "SELECT thread_id, updated, vec_model, vec FROM thread_vecs")}
            stale = [t for t in threads if have.get(t[0], (None, None))[:2] != (t[1], self.encoder.model)]
            for i in range(0, len(stale), 32):
                part = stale[i:i + 32]
                vecs = self.embed([t[2] for t in part], "document")
                if vecs is None:
                    return []
                conn.executemany("REPLACE INTO thread_vecs VALUES (?, ?, ?, ?)",
                                 [(t[0], t[1], self.encoder.model, pack(v)) for v, t in zip(vecs, part)])
                for v, t in zip(vecs, part):
                    have[t[0]] = (t[1], self.encoder.model, pack(v))
            conn.commit()
        finally:
            conn.close()
        self.match_rule = (THREAD_MATCH, THREAD_MATCH - 0.02)
        return sorted(((float(unpack(have[i][2]) @ q[0]), i) for i, _, _ in threads), reverse=True)

    def drop_thread(self, thread_id):
        conn = self.connect()
        conn.execute("DELETE FROM thread_vecs WHERE thread_id=?", (thread_id,))
        conn.commit()
        conn.close()


# --- learning ---
MINE_PROMPT = """You keep the long-term memory of a chat between a user and an assistant.
From the existing summary and the new messages, write exactly these four sections:

SUMMARY:
Concise bullet points of the facts in the conversation so far. Merge in the existing
summary, and lose nothing important.
FACTS:
Bullet points of lasting facts about the user, their work, projects, people, tools or
plans that would help in a separate conversation later. Each one standalone and
specific (names, numbers, paths). Not general knowledge, and not what the assistant
said. Write "- none" if there are none.
LESSONS:
Bullet points of corrections the user made to the assistant, or of how they asked for
things to be done, each as a short instruction. Write "- none" if there are none.
TITLE:
A title for the conversation, under eight words."""

LEARN_PROMPT = """You keep notes for an assistant. The user has just corrected the
assistant, or said how they want things done. Write what's worth remembering for
future conversations as one short instruction (under 30 words) that makes sense on
its own, for example: On macOS, use sed -i '' rather than sed -i.
If there's nothing lasting (a one-off request, or a question), reply with just NONE."""

SECTION = re.compile(r"^\s*\**\s*(SUMMARY|FACTS|LESSONS|TITLE)\s*\**\s*:\s*\**\s*(.*)$", re.I)
ITEM = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+(.*\S)")


def parse_mined(text):
    """MINE_PROMPT's answer as {summary, facts, lessons, title}; None if it
    doesn't have the sections."""
    parts, current = {}, None
    for line in text.splitlines():
        m = SECTION.match(line)
        if m:
            current = m[1].lower()
            parts[current] = [m[2]] if m[2].strip() else []
        elif current:
            parts[current].append(line)
    if "summary" not in parts or not "\n".join(parts["summary"]).strip():
        return None

    def items(name):
        out = []
        for line in parts.get(name, []):
            m = ITEM.match(line)
            item = (m[1] if m else line).strip().strip("*").strip()
            if item and item.lower().rstrip(".") not in ("none", "n/a", "nothing"):
                out.append(item)
        return out

    title = " ".join(" ".join(parts.get("title", [])).split()).strip("*\"' ")
    return {"summary": "\n".join(parts["summary"]).strip(), "facts": items("facts"),
            "lessons": items("lessons"), "title": title[:80]}
