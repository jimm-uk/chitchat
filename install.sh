#!/bin/sh
# Install chitchat for you: a Python environment, a `chitchat` command, your
# settings in ~/.config/chitchat, and the Vim plugin. Safe to run again: it
# only adds what's missing, and moves (never overwrites) older files.
#
#   ./install.sh           install, or update after a git pull
#   ./install.sh --mlx     also install mlx-lm, for models on your Mac
#   ./install.sh --memory  also fetch the text encoder memory uses to find
#                          things by meaning (with --mlx; 1.2 GB downloads,
#                          290 MB is kept in ~/models, no caches left behind)
#   ./install.sh --update  move every package to its latest release, and
#                          record the new versions (check git diff, then test)
#
# Packages are installed at the exact versions in requirements*.txt and
# constraints.txt, so what runs is what was tested.
# Author: Jim Morrish
# License: MIT

set -eu

ROOT=$(cd "$(dirname "$0")" && pwd)
case $ROOT in
  *'"'*|*'$'*|*'`'*|*'\'*)
    echo "Please move chitchat to a folder whose path has no \" \$ \` or \\ in it." >&2
    exit 1 ;;
esac
CONFIG_DIR=${XDG_CONFIG_HOME:-$HOME/.config}/chitchat
DATA_DIR=${XDG_DATA_HOME:-$HOME/.local/share}/chitchat
STATE_DIR=${XDG_STATE_HOME:-$HOME/.local/state}/chitchat
BIN_DIR=$HOME/.local/bin
VIM_PACK=$HOME/.vim/pack/plugins/start
PYTHON=${PYTHON:-python3}
MLX=0
MEMORY=0
UPDATE=0

for arg in "$@"; do
  case $arg in
    --mlx) MLX=1 ;;
    --memory) MLX=1; MEMORY=1 ;;
    --update) UPDATE=1 ;;
    -h|--help) sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Unknown option: $arg (try --help)" >&2; exit 2 ;;
  esac
done

say()  { printf '  %s\n' "$*"; }
step() { printf '\n%s\n' "$*"; }

# --- Python -----------------------------------------------------------------
step "Python"
if ! "$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; then
  echo "chitchat needs Python 3.12 or later; $PYTHON is $("$PYTHON" --version 2>&1)." >&2
  echo "Install a newer one (e.g. from python.org), or run: PYTHON=python3.13 ./install.sh" >&2
  exit 1
fi
if [ ! -x "$ROOT/.venv/bin/python" ]; then
  "$PYTHON" -m venv "$ROOT/.venv"
  say "made a virtual environment in .venv"
fi
VPY=$ROOT/.venv/bin/python
# mlx-lm too if asked for, or if it's already there (so updates keep it).
if "$VPY" -c 'import mlx_lm' 2>/dev/null; then MLX=1; fi
MLX_REQS=/dev/null
if [ "$MLX" = 1 ]; then MLX_REQS=$ROOT/requirements-mlx.txt; fi

if [ "$UPDATE" = 1 ]; then
  # Latest releases of what chitchat uses directly, then record every version.
  NAMES=$(sed -n 's/^\([A-Za-z0-9_.-]*\)==.*/\1/p' "$ROOT/requirements.txt" "$MLX_REQS")
  # shellcheck disable=SC2086  # package names: no spaces
  "$VPY" -m pip install --quiet --disable-pip-version-check --upgrade $NAMES
  "$VPY" -m pip check --disable-pip-version-check
  "$VPY" - "$ROOT" <<'EOF'
import re, subprocess, sys
from importlib.metadata import version
root = sys.argv[1]
for name in ("requirements.txt", "requirements-mlx.txt"):
    path = f"{root}/{name}"
    text = open(path).read()
    def pin(m):
        try:
            return f"{m[1]}=={version(m[1])}"
        except Exception:  # not installed (e.g. mlx-lm without --mlx)
            return m[0]
    open(path, "w").write(re.sub(r"^([A-Za-z0-9_.-]+)==\S+", pin, text, flags=re.M))
frozen = subprocess.run([sys.executable, "-m", "pip", "freeze", "--all"], text=True,
                        capture_output=True, check=True).stdout.splitlines()
keep = [l for l in frozen if not re.match(r"(pip|setuptools|wheel)==", l, re.I)]
head = [l for l in open(f"{root}/constraints.txt").read().splitlines() if l.startswith("#")]
open(f"{root}/constraints.txt", "w").write("\n".join(head + keep) + "\n")
EOF
  say "updated every package and recorded the versions: see git diff"
else
  "$VPY" -m pip install --quiet --disable-pip-version-check -r "$ROOT/requirements.txt" -r "$MLX_REQS" \
    -c "$ROOT/constraints.txt"
  say "installed the tested versions"
  if [ "$MLX" = 1 ]; then say "(with mlx-lm)"; fi
fi

# --- Memory's text encoder ----------------------------------------------------
if [ "$MLX" = 1 ]; then
  step "Memory"
  ENCODER=$(cd "$ROOT" && "$VPY" -c 'import chitchat_core as c; print(c.encoder_dir())' 2>/dev/null || true)
  if [ -n "$ENCODER" ] && [ -f "$ENCODER/config.json" ]; then
    say "the text encoder is in $ENCODER"
  elif [ "$MEMORY" = 1 ]; then
    say "fetching the text encoder (1.2 GB; 290 MB is kept)..."
    (cd "$ROOT" && "$VPY" chitchat_embed.py fetch) | sed 's/^/  /'
  else
    say "facts are matched by words for now. To find them by meaning (about 20 ms a"
    say "message, 290 MB beside your model): ./install.sh --memory"
  fi
fi

# --- Settings and conversations ---------------------------------------------
step "Settings"
# Only you can read these: settings, conversations (your code and questions)
# and logs.
mkdir -p "$CONFIG_DIR" "$DATA_DIR" "$STATE_DIR"
chmod 700 "$CONFIG_DIR" "$DATA_DIR" "$STATE_DIR"
CONFIG=$CONFIG_DIR/config.env
if [ -f "$CONFIG" ]; then
  say "keeping your settings in $CONFIG"
  if [ -f "$ROOT/.env" ]; then
    say "note: $ROOT/.env is still there too; $CONFIG wins. Delete .env when you're happy."
  fi
elif [ -f "$ROOT/.env" ]; then
  mv "$ROOT/.env" "$CONFIG"
  say "moved .env to $CONFIG"
else
  cp "$ROOT/config.example.env" "$CONFIG"
  say "made $CONFIG: open it and uncomment a setup"
fi
chmod 600 "$CONFIG"
if grep -Eq '^[[:space:]]*(export[[:space:]]+)?API_KEY[[:space:]]*=' "$CONFIG"; then
  say "your settings have an API_KEY line. Keys belong in your Keychain, so chitchat"
  say "won't use it; next time it starts, it offers to move it there for you."
fi

if [ -f "$ROOT/chitchat.db" ]; then
  if [ -f "$DATA_DIR/chitchat.db" ]; then
    say "note: conversations are in $DATA_DIR/chitchat.db; the older $ROOT/chitchat.db is left alone"
  else
    mv "$ROOT/chitchat.db" "$DATA_DIR/chitchat.db"
    say "moved your conversations to $DATA_DIR"
  fi
fi
for f in "$DATA_DIR"/chitchat.db*; do
  if [ -f "$f" ]; then chmod 600 "$f"; fi
done
rm -f "$ROOT/chitchat-mlx.log"  # logs live in $STATE_DIR now

# --- The chitchat command ----------------------------------------------------
step "Command"
mkdir -p "$BIN_DIR"
cat > "$BIN_DIR/chitchat" <<EOF
#!/bin/sh
# Made by $ROOT/install.sh
exec "$ROOT/.venv/bin/python" "$ROOT/chitchat.py" "\$@"
EOF
chmod 755 "$BIN_DIR/chitchat"
say "made $BIN_DIR/chitchat"
case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) say "add it to your PATH, e.g. in ~/.zshrc:  export PATH=\"\$HOME/.local/bin:\$PATH\"" ;;
esac

# --- Vim ---------------------------------------------------------------------
step "Vim"
if command -v vim >/dev/null 2>&1; then
  LINK=$VIM_PACK/chitchat
  if [ -L "$LINK" ] && [ "$(readlink "$LINK")" = "$ROOT" ]; then
    say "the plugin is already installed"
  elif [ -L "$LINK" ] && [ ! -e "$LINK" ]; then
    # A link to a copy that's gone (moved or deleted): point it here instead.
    OLD_TARGET=$(readlink "$LINK")
    rm -f "$LINK"
    ln -s "$ROOT" "$LINK"
    say "relinked the plugin to this copy ($OLD_TARGET is gone)"
  elif [ -e "$LINK" ] || [ -L "$LINK" ]; then
    say "$LINK already exists and isn't this copy, so it's left alone"
  else
    mkdir -p "$VIM_PACK"
    ln -s "$ROOT" "$LINK"
    say "linked the plugin into $VIM_PACK"
  fi
  vim -N -u NONE -i NONE -es -c "helptags $ROOT/doc" -c 'qa!' && say ":help chitchat is ready"
else
  say "no vim found, so skipped the plugin"
fi

step "Done. Start chatting with: chitchat"
