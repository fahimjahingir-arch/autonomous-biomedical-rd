#!/usr/bin/env python3
"""Stand-in for the `claude` and `codex` CLIs. Behaviour is driven by FAKE_MODE (env) and the
program name (fake_claude / fake_codex symlinks). Records argv/env facts to FAKE_RECORD if set."""

import json
import os
import subprocess
import sys
import time

mode = os.environ.get("FAKE_MODE", "ok")
is_codex = "codex" in os.path.basename(sys.argv[0])
prompt = sys.stdin.read() if not sys.stdin.isatty() else ""
record = os.environ.get("FAKE_RECORD")
if record:
    with open(record, "a") as f:
        f.write(
            json.dumps(
                {
                    "argv": sys.argv[1:],
                    "has_anthropic_key": "ANTHROPIC_API_KEY" in os.environ,
                    "has_openai_key": "OPENAI_API_KEY" in os.environ,
                    "has_telegram": "TELEGRAM_BOT_TOKEN" in os.environ,
                    "prompt_len": len(prompt),
                    "cwd": os.getcwd(),
                }
            )
            + "\n"
        )
reply = os.environ.get("FAKE_REPLY", '{"ok": true}')

if mode == "timeout_stubborn":
    # grandchild ignores SIGTERM; leader exits on SIGTERM -> only a group SIGKILL removes the grandchild
    child = subprocess.Popen(
        [sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)"]
    )
    open(os.environ["FAKE_PIDFILE"], "w").write(str(child.pid))
    time.sleep(120)
    sys.exit(0)

if mode == "plain_limit":
    print("Claude AI usage limit reached. Your limit will reset at 5pm.")
    sys.exit(0)

if mode == "timeout":
    # spawn a grandchild to verify the whole process group is killed
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    pidfile = os.environ.get("FAKE_PIDFILE")
    if pidfile:
        open(pidfile, "w").write(str(child.pid))
    time.sleep(120)
    sys.exit(0)

if is_codex:
    out_path = sys.argv[sys.argv.index("-o") + 1]
    if mode == "ok":
        open(out_path, "w").write(reply)
        print("codex\n" + reply, file=sys.stderr)
        sys.exit(0)
    if mode == "usage_limit":
        print("ERROR: You've hit your usage limit. Try again in 3 hours.", file=sys.stderr)
        sys.exit(1)
    if mode == "auth":
        print("Error: Not logged in. Run `codex login`.", file=sys.stderr)
        sys.exit(1)
    if mode == "empty":
        sys.exit(0)
    if mode == "crash":
        print("panic: something broke", file=sys.stderr)
        sys.exit(101)
    sys.exit(3)


# claude
def emit(obj, rc=0):
    print(json.dumps(obj))
    sys.exit(rc)


if mode == "ok":
    structured = None
    if "--json-schema" in sys.argv:
        try:
            structured = json.loads(reply)
        except ValueError:
            structured = None
    emit(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": reply,
            "structured_output": structured,
            "session_id": "s1",
            "num_turns": 1,
            "usage": {
                "input_tokens": 5,
                "cache_read_input_tokens": 100,
                "cache_creation_input_tokens": 20,
                "output_tokens": 3,
            },
            "modelUsage": {"fake-model": {}},
        }
    )
if mode == "usage_limit":
    emit(
        {
            "type": "result",
            "is_error": True,
            "result": "Claude AI usage limit reached|1765500000",
            "api_error_status": 429,
        },
        1,
    )
if mode == "auth":
    emit(
        {"type": "result", "is_error": True, "result": "Invalid API key · Please run /login", "api_error_status": 401},
        1,
    )
if mode == "malformed":
    print("this is not json at all")
    sys.exit(0)
if mode == "crash":
    print("Segmentation fault", file=sys.stderr)
    sys.exit(139)
sys.exit(3)
