#!/usr/bin/env python3
# Developer: Poomwat Jarussri
# GitHub: https://github.com/halochamp
"""Deterministic stand-in for codex / claude / agy that keeps sessions, for job (resume) tests.

FAKE_TARGET picks the event shape and the resume syntax (codex: ``exec resume ... -- ID PROMPT``;
claude: ``--resume ID``; antigravity: ``--conversation ID``); FAKE_SESSION_DIR holds one JSON file per
session plus the argv of every invocation. FAKE_FAIL_BEFORE_INIT=1 exits before reporting a session id.
"""
from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path

if "--version" in sys.argv:
    print("fake-session-cli 1.0")
    raise SystemExit(0)

target = os.environ["FAKE_TARGET"]
store = Path(os.environ["FAKE_SESSION_DIR"])
store.mkdir(parents=True, exist_ok=True)
argv = sys.argv[1:]

if os.environ.get("FAKE_FAIL_BEFORE_INIT") == "1":
    print("fake cli failed before starting a session", file=sys.stderr)
    raise SystemExit(1)

resume = None
if target == "codex" and argv[:2] == ["exec", "resume"]:
    resume = argv[argv.index("--") + 1]
elif target == "claude" and "--resume" in argv:
    resume = argv[argv.index("--resume") + 1]
elif target == "antigravity" and "--conversation" in argv:
    resume = argv[argv.index("--conversation") + 1]
prompt = argv[argv.index("-p") + 1] if target == "antigravity" else argv[-1]

if resume:
    path = store / f"{resume}.json"
    if not path.exists():
        print(f"session {resume} not found", file=sys.stderr)
        raise SystemExit(3)
    session_id = resume
    session = json.loads(path.read_text(encoding="utf-8"))
else:
    session_id = str(uuid.uuid4())
    session = {"prompts": []}
previous = list(session["prompts"])
session["prompts"].append(prompt)
turn = len(session["prompts"])
(store / f"{session_id}.json").write_text(json.dumps(session), encoding="utf-8")
(store / f"{session_id}.argv.{turn}.json").write_text(json.dumps(sys.argv), encoding="utf-8")
answer = f"turn={turn} remembered={';'.join(previous)}"

if target == "codex":
    events = [{"type": "thread.started", "thread_id": session_id},
              {"type": "item.completed", "item": {"type": "agent_message", "text": answer}}]
elif target == "claude":
    events = [{"type": "system", "subtype": "init", "session_id": session_id},
              {"type": "result", "subtype": "success", "session_id": session_id, "result": answer}]
else:
    events = [{"event": "init", "conversation_id": session_id},
              {"event": "result", "result": {"conversation_id": session_id, "status": "SUCCESS", "response": answer}}]
for event in events:
    print(json.dumps(event), flush=True)
