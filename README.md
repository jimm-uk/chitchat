# chitchat

A small, colourful terminal chat for any OpenAI-compatible API (LM Studio, Ollama, OpenAI…), or a local MLX model it serves itself.
Replies stream in as rendered Markdown via [Rich](https://github.com/Textualize/rich); threads are saved in SQLite.

Tested on macOS, Python 3.12+.

## Setup

```sh
pip install -r requirements.txt
python chitchat.py
```

Optional `.env`:

```
BASE_URL=http://localhost:1234/v1
MODEL_NAME=google/gemma-3-1b
API_KEY=lm-studio
MODEL_TEMP=0.8
# MLX_MODEL=gemma-3-1b-it-qat-4bit   # serve a local MLX model instead (below)
```

### Local MLX models (Apple silicon)

Set `MLX_MODEL` and chitchat starts its own `mlx_lm.server` (via `mlx_serve.py`), waits for the model to load, and stops the server when you quit. If a server is already running on the port it's reused and left running, with whatever model it already has loaded.

Models must be in MLX format (a folder with `config.json` and `*.safetensors`); GGUF folders won't load. The server runs offline and never contacts Hugging Face.

```sh
pip install mlx-lm   # into the Python that will run the server (see MLX_PYTHON)
MLX_MODEL=gemma-3-1b-it-qat-4bit python chitchat.py
```

| | |
|---|---|
| `MLX_MODEL` | model folder path, or a folder name under `MLX_MODELS_ROOT` (`repo` or `publisher/repo`) |
| `MLX_MODELS_ROOT` | default `~/models` |
| `MLX_PORT` | default `8080` |
| `MLX_PYTHON` | interpreter with mlx-lm; default is the one behind `mlx_lm.server` |
| `MLX_TEMPLATE_ARGS` | default `{"enable_thinking":false}` |

`mlx_serve.py` caps MLX's buffer pool and wired memory (`MLX_CACHE_LIMIT`, `MLX_WIRED_LIMIT`) and fills in each model's own sampling defaults. The server log is `chitchat-mlx.log`; check its last lines if a model fails to load. `BASE_URL`, `MODEL_NAME` and `API_KEY` are ignored while `MLX_MODEL` is set.

### Cloud models

Point `BASE_URL` at any OpenAI-compatible aggregator (e.g. `https://openrouter.ai/api/v1`). Keep the key out of plain text with the macOS Keychain; shell variables override `.env`:

```sh
security add-generic-password -s chitchat -a api -w   # prompts for the key
API_KEY=$(security find-generic-password -s chitchat -w) python chitchat.py
```

## Commands

| | |
|---|---|
| `/new <name>` | start a saved thread |
| `/load <id>` | resume a thread |
| `/list` | list threads |
| `/rm <id>` | delete a thread |
| `/history` | show the current thread |
| `/export [file]` | save the current thread as Markdown |
| `/clear` | forget the current conversation |
| `/help` | show commands |
| `/quit` | save and exit (Ctrl-D works too) |

Chats without `/new` or `/load` aren't saved. Older messages are folded into a running summary so long chats keep their context.

## Credits

`mlx_serve.py` is copied unchanged from my hush project (`hush_sbx`).

## License

[MIT](https://choosealicense.com/licenses/mit/)
