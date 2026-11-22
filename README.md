# chitchat

A chat bar for Vim that can see the file you're working on, and a small, friendly chat for your terminal, for quick questions.

Use a model on your own Mac (MLX), any OpenAI-compatible server such as Ollama, or a cloud service such as OpenRouter. Replies stream in as formatted Markdown, and conversations can be saved and picked up later.

Made for macOS and Python 3.12+.

## Install

```sh
git clone git@github.com:jimm-uk/chitchat.git ~/Projects/chitchat
cd ~/Projects/chitchat
./install.sh            # add --mlx for models on your Mac
```

The installer sets up a Python environment, a `chitchat` command and the Vim plugin. It's safe to run again after a `git pull`. Packages are pinned to the versions tested together; `./install.sh --update` moves them to the latest releases, so check `git diff` and give it a try before committing. Then type `chitchat`, ask a question and press Enter. Commands start with `/`. If you forget one, `/help` lists them all.

For a quick question, ask it straight from the shell. chitchat prints the answer and exits, and nothing is saved:

```sh
chitchat "what's the tar flag for gzip?"
git diff | chitchat "summarise this"
```

It uses the same model server as Vim, so if the model is already loaded, the answer starts in a fraction of a second. Piped into another command, chitchat prints plain text and sends its own messages to stderr.

Everything personal stays out of the repo:

| | |
|---|---|
| `~/.config/chitchat/config.env` | your settings |
| `~/.local/share/chitchat/chitchat.db` | saved conversations |
| `~/.local/state/chitchat/` | server logs |
| your Mac's Keychain | API keys |

Only you can read these, as they can hold your code and questions. If you used chitchat before, the installer moves your `.env` and conversations into place.

## Pick a model

Open `~/.config/chitchat/config.env` and uncomment one setup. You can always switch later with `/model`, without restarting. Each local option can run without a window to look after: chitchat starts the server when you need it.

**MLX, on your Mac (Apple silicon).** This is the simplest option and needs nothing else running. Put MLX models in `~/models` and name one:

```
MLX_MODEL=gemma-3-1b-it-qat-4bit
```

chitchat runs its own small server for this (`chitchat_serve.py`). The Vim bar, the terminal chat and quick questions all share it, so the model loads once, the first time you ask something. After that, answers start in about 0.2 seconds, even with a file attached, because each turn only processes what's new. The model stays loaded until nothing has used it for 15 minutes (`MLX_IDLE`). `/server` shows what's loaded and when it unloads. Need the memory back sooner? `/server stop` frees it, and your next message loads the model again.

This needs `./install.sh --mlx` and models in MLX format (GGUF won't load). For a model that's quick and light on memory, choose a mixture-of-experts one: "A3B" means only 3B of its parameters work on each word. On a 64 GB Mac, `Qwen3.6-35B-A3B-MLX-4bit` is a good everyday choice. It needs about 19 GB, was the fastest in my tests, and wrote code as well as the 6-bit version.

**Ollama, or LM Studio without its window.** Set `SERVER_START`, and chitchat runs it whenever the server isn't answering:

```
BASE_URL=http://localhost:11434/v1
MODEL_NAME=gemma3:1b
SERVER_START=ollama serve
```

For LM Studio, use `BASE_URL=http://localhost:1234/v1` with `SERVER_START=lms server start` and `SERVER_STOP=lms server stop`. A server you start yourself is used, and left running.

**A cloud service,** such as OpenRouter:

```
BASE_URL=https://openrouter.ai/api/v1
MODEL_NAME=<a model id: /models lists them>
```

Then save your key with `/key`, as described below.

### Your API key stays safe

Type `/key` (`:CCKey` in Vim), paste the key and press Enter. Nothing is shown as you type.

The key goes into your Mac's Keychain, the only place chitchat looks for one. It never goes into a file, your history, the screen or a model. `/key status` shows its last four characters and `/key forget` removes it. To use a new key, run `/key` again, then revoke the old one with your provider.

Found an old `API_KEY` line in a config file? chitchat won't use it. Next time you start it in the terminal, it offers to move the key into your Keychain and take it out of the file. It only does that if you say yes.

## In Vim

A chat bar opens along the bottom of the window. With every message, the model sees the file you're editing (with line numbers), so it can explain, review or fix it with you. Files that may hold secrets, such as `.env`, keys or anything in `~/.ssh`, are never sent whole; select lines to share just those.

`install.sh` sets it up for you. You need Vim 8.2 or later (not Neovim), and Vim 9 for the hints beside code blocks.

| | |
|---|---|
| `<Leader>ai` | go to the chat bar, or from the bar back to your file |
| `V` `j`, then `<Leader>ai` | ask about just the lines you selected |
| `<Leader>aa` | see the reply's code over those lines as a diff: `:w` accepts, `q` rejects |
| `<Leader>ae{motion}` | change those lines in place: say how, and the new code appears right there |
| `:CCModel` | show or change the model (Tab completes local ones) |
| `:CC /list` | run any `/` command from any window |

**In the bar,** type after `You:` and press Enter. Press Esc to read back through the chat, and `i` to type again. A hint at the right of the bar's status line suggests what you can do next.

| | |
|---|---|
| `yc` · `yr` | copy the code block or the reply under the cursor |
| `[[` · `]]` | previous or next reply |
| `Ctrl-W k` | back to your file (works while typing too) |
| Ctrl-C | stop a reply |
| `q` | close the bar |
| `g?` | show these keys |

Anything you copy also goes to the clipboard, ready for Cmd-V elsewhere.

**Changing code in place.** `<Leader>ae` works like any Vim operator: `<Leader>aeip` for a paragraph, `<Leader>aee` for the current line, or select lines first. Say what you'd like ("make it async", "add type hints") and the new code streams in beneath them. Once it's all there, it goes into your file as a single change. The new lines are tinted, with the old ones just above them.

| | |
|---|---|
| `u` · `Ctrl-R` | take the change back, or bring it back |
| `]c` · `[c` | next or previous part of the change |
| `do` | put back just the part under the cursor |
| `<Leader>aa` | keep it (or simply carry on editing) |
| `<Leader>ae` inside it | refine it: "shorter", "use f-strings"… `u` steps back through each version |
| `.` | the same instruction on another motion |
| `<Leader>ao` · `<Leader>aO` | new code below or above the cursor line |

It knows what you've been discussing in the bar, so "do what you suggested" works too. Ctrl-C stops it while it's writing.

`:help chitchat` has the full guide, including settings for your `.vimrc`.

## Command glossary

Everything in one place. In Vim, run a `/` command in the bar or from any window with `:CC /…`.

**Chat commands,** in the terminal and the Vim bar:

| | |
|---|---|
| `/model [name]` | show the model, or switch to another |
| `/models [filter]` | list the models on `BASE_URL`, e.g. `/models qwen` |
| `/server` | is the local server up, which model, and when it unloads |
| `/server start [name]` · `/server stop` | start it, optionally with a new model; stop it and free its memory |
| `/key` | save an API key, typed hidden |
| `/key status` · `/key forget` | which key is in use (last four characters); remove it |
| `/new <name>` | start a conversation that's saved |
| `/list` · `/load <id>` · `/rm <id>` | see, resume or delete saved conversations |
| `/history` · `/export [file]` | show the conversation, or save it as Markdown |
| `/clear` | start afresh (a saved conversation is kept as it was) |
| `/help` | list the commands |
| `/quit` | save and leave (Ctrl-D in the terminal) |

Conversations started with `/new` or `/load` are saved as you go. Long ones are summarised along the way, so the model keeps track.

**In the Vim bar only:**

| | |
|---|---|
| `/file on\|off` | send your file with each message, or don't |
| `/drop` | detach the lines you selected |
| `/apply` | same as `:CCApply` |
| `/yank` | copy the last reply's code (or the whole reply) |
| `/keys` | list the bar's keys |

**Vim commands.** Each has a short form (`:CC`, `:CCApply`…), and any unique start works, so `:CCM` is `:CCModel`.

| | |
|---|---|
| `:ChitChat` | go to the bar, opening it if needed; from the bar, back to your file |
| `:'<,'>ChitChat [question]` | attach the selected lines, or ask about them straight away |
| `:ChitChat /command` | run a chat command |
| `:[range]ChitChatApply[!]` | show the last reply's code over your lines as a diff (`!` skips the diff); keep a change made in place |
| `:[range]ChitChatEdit [how]` | change the lines in place (the cursor line without a range) |
| `:[range]ChitChatEdit! [how]` | add new code below them instead |
| `:ChitChatModel [name]` | show or switch the model (Tab completes local ones) |
| `:ChitChatServer [start [name]\|stop]` | check, start or stop the local server |
| `:ChitChatKey` | save an API key, typed hidden |
| `:ChitChatStop` | stop a reply, or a model that's loading |
| `:ChitChatQuit` | stop chitchat and close the bar (the server stays loaded until idle) |

**Vim keys:**

| | |
|---|---|
| `<Leader>ai` | switch between your file and the bar; with a selection, attach it |
| `<Leader>aa` | apply the last reply's code, or keep a change made in place |
| `<Leader>ae{motion}` | change those lines in place; also in Visual mode |
| `<Leader>aee` | change the current line (takes a count) |
| `<Leader>ao` · `<Leader>aO` | new code below or above the cursor line |
| `]c` · `[c` · `do` · `<Leader>ar` | while a change is on show: next, previous, put back the part under the cursor, reject it all |
| `yc` · `yr` · `[[` · `]]` | in the bar: copy the code block or reply; previous or next reply |
| `q` · Ctrl-C · `g?` | in the bar: close, stop, show the keys |

**From the shell:**

| | |
|---|---|
| `chitchat` | chat in the terminal |
| `chitchat "question"` | ask once, print the answer and exit |
| `… \| chitchat [question]` | ask about what's piped in |

Settings for your `.vimrc` are under `:help chitchat-options`; everything else goes in `config.env`, and `config.example.env` lists it all.

## If something goes wrong

- **"No server is running at …"**: start it, or add `SERVER_START` to your config so chitchat does. Or switch to a model on your Mac with `/model <name>`.
- **A model or server won't start**: the end of its log in `~/.local/state/chitchat/` usually says why.
- **"Not authorised" from a cloud service**: `/key status` shows which key is in use. `/key` replaces it.
- **The Vim bar can't start**: run `./install.sh` again, or set `g:chitchat_python` to a Python with the requirements.

After changing the core or the terminal tool, `.venv/bin/python -m unittest discover tests` checks that the basics still work, in about a second. It doesn't need a model and doesn't touch your settings or chats.

`config.example.env` lists every setting. How the MLX server handles memory is described at the top of `chitchat_serve.py`.

## Credits

`mlx_serve.py` comes unchanged from my hush project (`hush_sbx`). chitchat uses it only with `MLX_SERVER=mlx_lm`.

## License

[MIT](https://choosealicense.com/licenses/mit/)
