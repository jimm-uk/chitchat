"""A stand-in for chitchat_vim.py, for the Vim tests: speaks the same JSON, but
answers each edit from its instruction, with no model.

    upper   the lines in capitals         lower   ...in lower case
    drop2   the lines without the second  add     two new lines
    talk    words, no code                slow    upper, but slowly (to stop)

Each code block is followed by chatter, as models do, which Vim should ignore.
"""

import json
import signal
import sys
import time


def send(**msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def stream(text, delay=0.0):
    send(type="start")
    for i in range(0, len(text), 7):
        send(type="chunk", text=text[i:i + 7])
        time.sleep(delay)


def answer(msg):
    sel, lines = msg["selection"], msg["file"]["lines"]
    picked = lines[sel["start"] - 1:sel["end"]] if sel["end"] >= sel["start"] else []
    how = msg["text"].split()[0]
    if how == "talk":
        return "I would rather talk about it.", 0
    code = {"upper": [s.upper() for s in picked],
            "slow": [s.upper() for s in picked],
            "lower": [s.lower() for s in picked],
            "drop2": picked[:1] + picked[2:],
            "add": ["new one", "new two"]}[how]
    body = "Here you are:\n```\n" + "\n".join(code) + "\n```\n" + "Some chatter after. " * 5
    return body, 0.2 if how == "slow" else 0.002


def main():
    signal.signal(signal.SIGINT, signal.default_int_handler)
    send(type="ready", model="fake", models=[], memory="light")
    while True:
        # Ctrl-C may come just as a reply ends: like chitchat_vim.py, shrug
        # off an interrupt with nothing to interrupt.
        try:
            line = sys.stdin.readline()
            if not line:
                break
            msg = json.loads(line)
            if msg["cmd"] != "edit":
                continue
            ended = False
            try:
                body, delay = answer(msg)
                stream(body, delay)
                send(type="done", interrupted=False)
                ended = True
            finally:
                if not ended:  # always end with done, as chitchat_vim.py does
                    send(type="done", interrupted=True)
        except KeyboardInterrupt:
            continue


if __name__ == "__main__":
    main()
