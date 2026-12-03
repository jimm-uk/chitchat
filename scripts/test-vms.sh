#!/bin/sh
# test-vms.sh: chitchat's tests on the Kylix test beds, as tester: the unit
# tests, with the Vim test, on macOS (mac1) and Debian (deb1) at the same time,
# in a Python 3.12 environment uv makes from requirements.txt and
# constraints.txt (with requirements-mlx.txt on macOS). Each test bed keeps
# the environment until the requirements change.
#
#   scripts/test-vms.sh          the unit tests
#   scripts/test-vms.sh -model   also ask a real model a question through MLX
#                                on mac1: MODEL (default gemma-3-1b-it-qat-4bit)
#                                from tester's ~/models; SKIP if it isn't there
#
# Run it in Kylix: it starts the test beds and stops the ones it started.
set -eu
cd "$(dirname "$0")/.."
MAC=${MAC:-mac1} DEB=${DEB:-deb1} MODEL=${MODEL:-gemma-3-1b-it-qat-4bit}
model=0
[ "${1:-}" = -model ] && model=1
out=$(mktemp -d)

# The working tree's files, but not ignored ones, and only files and links:
# Claude Code's sandbox puts device files over names such as .bashrc.
mkdir "$out/chitchat-test"
git ls-files -co --exclude-standard | while IFS= read -r f; do if [ -f "$f" ] || [ -L "$f" ]; then echo "$f"; fi; done |
	tar -cf - -T - | tar -C "$out/chitchat-test" -xf -
reqs=$(cat requirements.txt requirements-mlx.txt constraints.txt | sha256sum | cut -c1-12)

# up NAME starts a test bed unless it's running, and notes that we started it.
up() {
	state=$(kylix-testbed status | awk -v n="$1" '$1 == n {print $3}')
	[ -n "$state" ] || { echo "no test bed $1" >&2; return 1; }
	[ "$state" = Running ] && return 0
	kylix-testbed start "$1" >/dev/null || { echo "couldn't start $1 (at most two test beds run at once)" >&2; return 1; }
	echo "$1" >>"$out/started"
}
down() {
	if grep -qx "$1" "$out/started" 2>/dev/null; then kylix-testbed stop "$1" >/dev/null || true; fi
}
alias_of() { kylix-testbed status | awk -v n="$1" '$1 == n {print $4}'; }

# on NAME COMMAND copies the source to ~/in/chitchat-test on the test bed,
# runs COMMAND there as tester, and removes it again.
on() {
	up "$1"
	h=$(alias_of "$1")
	tar -C "$out/chitchat-test" -cf - . | ssh "$h" "rm -rf in/chitchat-test && mkdir -p in/chitchat-test && tar -C in/chitchat-test -xf -"
	rc=0
	ssh "$h" "cd in/chitchat-test && $2" || rc=$?
	ssh "$h" "rm -rf in/chitchat-test" || true
	return $rc
}

# venv EXTRA: the cached environment in $v, made if missing.
venv() {
	echo 'export PATH=/usr/local/bin:$PATH; c=$HOME/.cache/kylix-tests/chitchat; v=$c/'"$reqs"'; if [ ! -x $v/bin/python ]; then rm -rf $c && uv venv -q -p 3.12 $v && uv pip install -q -p $v/bin/python -r requirements.txt '"$1"' -c constraints.txt; fi'
}
unit='$v/bin/python -m unittest discover tests'
# A real model: its own settings and chat store in a temporary folder.
ask='if ! find "$HOME/models" -maxdepth 2 -type d -name "'"$MODEL"'" 2>/dev/null | grep -q .; then echo "SKIP model: no '"$MODEL"' in ~/models"; else (t=$(mktemp -d); XDG_CONFIG_HOME=$t/c XDG_DATA_HOME=$t/d XDG_STATE_HOME=$t/s CHITCHAT_CONFIG=$t/config.env CHITCHAT_DB=$t/chitchat.db MLX_MODEL='"$MODEL"' MLX_IDLE=0 MLX_MODELS_ROOT=$HOME/models $v/bin/python chitchat.py "Reply with one word: the capital of France?" </dev/null >$t/answer 2>&1; rc=$?; cat $t/answer; grep -qi paris $t/answer || rc=1; rm -rf $t; exit $rc); fi'

names=
job() {
	name=$1
	shift
	("$@") >"$out/$name.log" 2>&1 &
	eval "pid_$name=$!"
	names="$names $name"
}
failed=0
result() {
	pid=
	eval "pid=\$pid_$1"
	if wait "$pid"; then
		echo "PASS $1"
	else
		echo "FAIL $1: see $out/$1.log"
		failed=1
	fi
	grep -h '^SKIP' "$out/$1.log" || true
}

mac="$(venv '-r requirements-mlx.txt') && $unit"
[ $model = 0 ] || mac="$mac && $ask"
job macos on "$MAC" "$mac"
job debian on "$DEB" "$(venv '') && $unit"
result macos
result debian
down "$MAC"
down "$DEB"

if [ $failed = 0 ]; then
	rm -rf "$out" # keep the logs only when something failed
fi
exit $failed
