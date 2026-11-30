"""
The text encoder for chitchat's long-term memory: EmbeddingGemma 2, text only.

chitchat_serve.py loads it the first time someone asks for embeddings, and keeps
it beside the chat model (about 290 MB). It turns a sentence into 768 numbers,
so memories can be found by meaning rather than by matching words.

To fetch it (once; about 1.2 GB downloads, 290 MB is kept):
    .venv/bin/python chitchat_embed.py fetch
That keeps only the text encoder, in MLX_MODELS_ROOT/embeddinggemma-2-text, and
leaves nothing in ~/.cache. With a copy already on disk, convert that instead:
    .venv/bin/python chitchat_embed.py fetch --from DIR

The model code is adapted from mlx-vlm's embedding_gemma2 (MIT, Prince Canuma
and contributors), cut down to text, so chitchat needs no extra packages.

Author: Jim Morrish
License: MIT
"""

import json
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

REPO = "mlx-community/embeddinggemma-2-8bit"
NAME = "embeddinggemma-2-text"
# How alike a memory must be to a message to be brought up: tuned on a
# labelled set in my tests (it told "something relevant is stored" from
# "nothing is" 91% of the time).
THRESHOLD = 0.68
TOKENIZER_FILES = ("tokenizer.json", "tokenizer_config.json", "special_tokens_map.json")


# --- the model --------------------------------------------------------------
@dataclass
class TextConfig:
    vocab_size: int = 262144
    hidden_size: int = 512
    intermediate_size: int = 2048
    num_hidden_layers: int = 24
    num_attention_heads: int = 4
    num_key_value_heads: int = 2
    head_dim: int = 256
    hidden_size_per_layer_input: int = 512
    embedding_dim: int = 768
    rms_norm_eps: float = 1e-6
    sliding_window: int = 512
    attention_bias: bool = False
    pad_token_id: int = 0
    layer_types: list = None
    per_layer_config: dict = field(default_factory=dict)
    rope_parameters: dict = None

    @classmethod
    def from_dict(cls, d):
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})

    def __post_init__(self):
        if self.layer_types is None:
            self.layer_types = ["full_attention" if (i + 1) % 6 == 0 else "sliding_attention"
                                for i in range(self.num_hidden_layers)]
        self.layer_types = list(self.layer_types)
        self.layer_types[-1] = "full_attention"
        if not self.per_layer_config:
            self.per_layer_config = {f"{i:02d}": {"head_dim": 512, "num_key_value_heads": 1}
                                     for i, t in enumerate(self.layer_types) if t == "full_attention"}
        self.per_layer_config = {f"{int(i):02d}": v for i, v in self.per_layer_config.items()}
        if self.rope_parameters is None:
            self.rope_parameters = {"full_attention": {"rope_theta": 1_000_000.0},
                                    "sliding_attention": {"rope_theta": 10_000.0}}


def build(config):
    """The encoder for `config` (a TextConfig). MLX is imported here, so the
    rest of this file (fetching, converting) works without a GPU."""
    import mlx.core as mx
    import mlx.nn as nn

    class Rope(nn.Module):
        def __init__(self, dims, base):
            super().__init__()
            self._freq = 1.0 / (base ** (mx.arange(0, dims, 2, dtype=mx.float32) / dims))

        def __call__(self, x, pos):
            angles = pos.astype(mx.float32)[..., None] * self._freq
            angles = mx.concatenate([angles, angles], axis=-1)[:, None]
            cos, sin = mx.cos(angles).astype(x.dtype), mx.sin(angles).astype(x.dtype)
            half = x.shape[-1] // 2
            return x * cos + mx.concatenate([-x[..., half:], x[..., :half]], axis=-1) * sin

    class Attention(nn.Module):
        def __init__(self, i):
            super().__init__()
            o = config.per_layer_config.get(f"{i:02d}", {})
            self.head_dim = o.get("head_dim", config.head_dim)
            self.heads = o.get("num_attention_heads", config.num_attention_heads)
            self.kv_heads = o.get("num_key_value_heads", config.num_key_value_heads)
            h, b = config.hidden_size, config.attention_bias
            self.q_proj = nn.Linear(h, self.heads * self.head_dim, bias=b)
            self.k_proj = nn.Linear(h, self.kv_heads * self.head_dim, bias=b)
            self.v_proj = nn.Linear(h, self.kv_heads * self.head_dim, bias=b)
            self.o_proj = nn.Linear(self.heads * self.head_dim, h, bias=b)
            self.q_norm = nn.RMSNorm(self.head_dim, eps=config.rms_norm_eps)
            self.k_norm = nn.RMSNorm(self.head_dim, eps=config.rms_norm_eps)
            self.rope = Rope(self.head_dim, config.rope_parameters[config.layer_types[i]]["rope_theta"])

        def __call__(self, x, mask, pos):
            b, n, _ = x.shape
            q = self.q_norm(self.q_proj(x).reshape(b, n, self.heads, -1))
            k = self.k_norm(self.k_proj(x).reshape(b, n, self.kv_heads, -1))
            v = mx.fast.rms_norm(self.v_proj(x).reshape(b, n, self.kv_heads, -1), None,
                                 config.rms_norm_eps)
            q = self.rope(q.transpose(0, 2, 1, 3), pos)
            k = self.rope(k.transpose(0, 2, 1, 3), pos)
            out = mx.fast.scaled_dot_product_attention(q, k, v.transpose(0, 2, 1, 3),
                                                       scale=1.0, mask=mask)
            return self.o_proj(out.transpose(0, 2, 1, 3).reshape(b, n, -1))

    class MLP(nn.Module):
        def __init__(self):
            super().__init__()
            h, m = config.hidden_size, config.intermediate_size
            self.gate_proj = nn.Linear(h, m, bias=False)
            self.up_proj = nn.Linear(h, m, bias=False)
            self.down_proj = nn.Linear(m, h, bias=False)

        def __call__(self, x):
            return self.down_proj(nn.gelu_approx(self.gate_proj(x)) * self.up_proj(x))

    class PerLayerInputs(nn.Module):
        def __init__(self):
            super().__init__()
            self.n, self.w = config.num_hidden_layers, config.hidden_size_per_layer_input
            self.scale = config.hidden_size ** -0.5
            self.per_layer_model_projection = nn.Linear(config.hidden_size, self.n * self.w, bias=False)
            self.per_layer_projection_norm = nn.RMSNorm(self.w, eps=config.rms_norm_eps)

        def __call__(self, x):
            p = self.per_layer_model_projection(x) * self.scale
            return self.per_layer_projection_norm(p.reshape(*x.shape[:-1], self.n, self.w))

    class PerLayerBlock(nn.Module):
        def __init__(self):
            super().__init__()
            h, w = config.hidden_size, config.hidden_size_per_layer_input
            self.per_layer_input_gate = nn.Linear(h, w, bias=False)
            self.per_layer_projection = nn.Linear(w, h, bias=False)
            self.post_per_layer_input_norm = nn.RMSNorm(h, eps=config.rms_norm_eps)

        def __call__(self, x, inp):
            gate = nn.gelu_approx(self.per_layer_input_gate(x)) * inp
            return x + self.post_per_layer_input_norm(self.per_layer_projection(gate))

    class Layer(nn.Module):
        def __init__(self, i):
            super().__init__()
            h, eps = config.hidden_size, config.rms_norm_eps
            self.self_attn = Attention(i)
            self.mlp = MLP()
            self.input_layernorm = nn.RMSNorm(h, eps=eps)
            self.post_attention_layernorm = nn.RMSNorm(h, eps=eps)
            self.pre_feedforward_layernorm = nn.RMSNorm(h, eps=eps)
            self.post_feedforward_layernorm = nn.RMSNorm(h, eps=eps)
            self.ple_block = PerLayerBlock() if config.hidden_size_per_layer_input else None
            self.layer_scalar = mx.ones((1,))

        def __call__(self, x, mask, pos, per_layer):
            x = x + self.post_attention_layernorm(self.self_attn(self.input_layernorm(x), mask, pos))
            x = x + self.post_feedforward_layernorm(self.mlp(self.pre_feedforward_layernorm(x)))
            if self.ple_block is not None:
                x = self.ple_block(x, per_layer)
            return x * self.layer_scalar

    class TextModel(nn.Module):
        def __init__(self):
            super().__init__()
            self.embed_tokens = nn.Embedding(config.vocab_size, config.hidden_size)
            self.ple = PerLayerInputs() if config.hidden_size_per_layer_input else None
            self.layers = [Layer(i) for i in range(config.num_hidden_layers)]
            self.norm = nn.RMSNorm(config.hidden_size, eps=config.rms_norm_eps)
            self.embedding_projection = nn.Linear(config.hidden_size, config.embedding_dim, bias=False)

        def __call__(self, ids, attention_mask):
            x = self.embed_tokens(ids)
            x = x * mx.array(config.hidden_size ** 0.5, dtype=x.dtype)
            n = ids.shape[1]
            full = attention_mask[:, None, None, :].astype(mx.bool_)
            positions = mx.arange(n)
            sliding = full & (mx.abs(positions[:, None] - positions[None, :]) <= config.sliding_window)
            per_layer = self.ple(x) if self.ple is not None else None
            for i, layer in enumerate(self.layers):
                mask = sliding if config.layer_types[i] == "sliding_attention" else full
                x = layer(x, mask, positions[None], None if per_layer is None else per_layer[:, :, i])
            h = self.embedding_projection(self.norm(x))
            m = attention_mask[..., None].astype(mx.float32)
            pooled = (h.astype(mx.float32) * m).sum(axis=1) / mx.maximum(m.sum(axis=1), 1e-9)
            return pooled / mx.maximum(mx.linalg.norm(pooled, axis=-1, keepdims=True), 1e-9)

    return TextModel()


class Encoder:
    """Load once, then embed(texts, kind) -> a list of unit vectors. `kind` is
    'query' (something to look up) or 'document' (something to be found)."""

    def __init__(self, path):
        import mlx.core as mx
        import mlx.nn as nn
        from transformers import AutoTokenizer

        path = Path(path)
        cfg = json.loads((path / "config.json").read_text())
        self.mx = mx
        self.name = path.name
        self.prompts = cfg.get("prompts", {})
        self.threshold = cfg.get("threshold", THRESHOLD)
        self.model = build(TextConfig.from_dict(cfg["text_config"]))
        weights = mx.load(str(path / "model.safetensors"))
        q = cfg.get("quantization")
        if q:
            nn.quantize(self.model, group_size=q["group_size"], bits=q["bits"],
                        class_predicate=lambda p, _m: f"{p}.scales" in weights)
        self.model.load_weights(list(weights.items()))
        mx.eval(self.model.parameters())
        self.tok = AutoTokenizer.from_pretrained(str(path))

    def embed(self, texts, kind="document", batch=16, max_tokens=512):
        prefix = self.prompts.get(kind, "")
        out = []
        for i in range(0, len(texts), batch):
            enc = self.tok([prefix + t for t in texts[i:i + batch]], padding=True,
                           truncation=True, max_length=max_tokens, return_tensors="np")
            v = self.model(self.mx.array(enc["input_ids"]), self.mx.array(enc["attention_mask"]))
            self.mx.eval(v)
            out += v.tolist()
        return out


# --- fetching ---------------------------------------------------------------
def convert(src, dst):
    """Keep the text encoder of an embeddinggemma-2 MLX folder `src`, in `dst`."""
    src, dst = Path(src), Path(dst)
    cfg = json.loads((src / "config.json").read_text())
    st = json.loads((src / "config_sentence_transformers.json").read_text())
    weights = {}
    for f in sorted(src.glob("*.safetensors")):
        # MLX writes bf16 tensors that numpy can't hold, so copy their raw bytes.
        with open(f, "rb") as fh:
            header_len = int.from_bytes(fh.read(8), "little")
            header = json.loads(fh.read(header_len))
            base = 8 + header_len
            for key, meta in header.items():
                if key == "__metadata__":
                    continue
                name = key.removeprefix("model.")
                if not name.startswith("language_model."):
                    continue
                lo, hi = meta["data_offsets"]
                fh.seek(base + lo)
                weights[name.removeprefix("language_model.")] = (meta, fh.read(hi - lo))
    if not weights:
        raise RuntimeError(f"no text encoder weights in {src}")
    tmp = Path(tempfile.mkdtemp(prefix=".embed-", dir=dst.parent))
    tmp.chmod(0o755)
    try:
        _write_safetensors(tmp / "model.safetensors", weights)
        for name in TOKENIZER_FILES:
            if (src / name).exists():
                shutil.copyfile(src / name, tmp / name)
        (tmp / "config.json").write_text(json.dumps({
            "model_type": "embedding_gemma2_text",
            "chitchat": "embedder",
            "source": REPO,
            "text_config": cfg["text_config"],
            "quantization": cfg.get("quantization"),
            "prompts": {"query": st["prompts"]["query"], "document": st["prompts"]["document"]},
            "threshold": THRESHOLD,
        }, indent=1))
        if dst.exists():
            shutil.rmtree(dst)
        tmp.rename(dst)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return dst


def _write_safetensors(path, tensors):
    """Write {name: (meta, raw bytes)} as a safetensors file, unchanged."""
    header, offset, blobs = {}, 0, []
    for name in sorted(tensors):
        meta, data = tensors[name]
        header[name] = {"dtype": meta["dtype"], "shape": meta["shape"],
                        "data_offsets": [offset, offset + len(data)]}
        offset += len(data)
        blobs.append(data)
    raw = json.dumps(header, separators=(",", ":")).encode()
    raw += b" " * (-len(raw) % 8)
    with open(path, "wb") as f:
        f.write(len(raw).to_bytes(8, "little"))
        f.write(raw)
        for b in blobs:
            f.write(b)


def fetch(models_root, src=None):
    """Download (unless `src` is given) and convert into models_root/NAME.
    Downloads go to a temporary folder, caches and all, which is then deleted."""
    dst = Path(models_root).expanduser() / NAME
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src:
        return convert(src, dst)
    tmp = tempfile.mkdtemp(prefix="chitchat-embed-")
    try:
        os.environ["HF_HOME"] = os.path.join(tmp, "hf")  # no cache left in ~/.cache
        os.environ.pop("HF_HUB_OFFLINE", None)
        from huggingface_hub import snapshot_download
        got = snapshot_download(REPO, local_dir=os.path.join(tmp, "model"), allow_patterns=[
            "config.json", "config_sentence_transformers.json", "*.safetensors", *TOKENIZER_FILES])
        return convert(got, dst)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    args = sys.argv[1:]
    if not args or args[0] != "fetch" or len(args) not in (1, 3) or (len(args) == 3 and args[1] != "--from"):
        sys.exit("usage: chitchat_embed.py fetch [--from DIR]")
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    root = os.path.expanduser(os.getenv("MLX_MODELS_ROOT", "~/models"))
    try:
        import chitchat_core
        root = chitchat_core.MLX_MODELS_ROOT  # the one in your config
    except Exception:
        pass
    where = fetch(root, args[2] if len(args) == 3 else None)
    size = sum(f.stat().st_size for f in where.iterdir()) / 1e6
    print(f"Memory's text encoder is ready in {where} ({size:.0f} MB).")


if __name__ == "__main__":
    main()
