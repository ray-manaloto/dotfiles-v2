"""Replay Codex 0.179.0 with the anonymized parent event from a loopback review."""

import json
import os
import sys
import uuid
from pathlib import Path

FIXTURE = Path(__file__).with_name("fixtures") / "prepush_review_codex.jsonl"
EVENT = json.loads(FIXTURE.read_text())
EXAMPLE = EVENT["payload"]["item"]["review_output"]
P1 = EXAMPLE["findings"][0]
CLEAN = dict(EXAMPLE, findings=[], overall_correctness="patch is correct")


def emit(kind, **fields):
    sys.stdout.write(json.dumps(dict(type=kind, **fields)) + "\n")


def review(result):
    thread = str(uuid.uuid4())
    emit("thread.started", thread_id=thread)
    emit("turn.started")
    if isinstance(result, list):
        code, message = result
        emit("error", message=message)
        emit("turn.failed", error={"message": message})
        if code < 0:
            sys.stdout.flush()
            os.kill(os.getpid(), -code)
        return code

    mode = result.pop("_mode", "")
    sessions = Path(os.environ["CODEX_HOME"]) / "sessions/2026/12/20"
    sessions.mkdir(parents=True, exist_ok=True)
    path = sessions / f"rollout-fixture-{thread}.jsonl"
    cwd = Path.cwd().parent if mode == "wrong-repo" else Path.cwd()
    meta = dict(id=thread, source="exec", cwd=str(cwd))
    EVENT["payload"]["thread_id"] = "wrong-id" if mode == "wrong-thread" else thread
    EVENT["payload"]["item"]["review_output"] = result
    rows = json.dumps(dict(type="session_meta", payload=meta)) + "\n"
    if mode != "missing":
        rows += (json.dumps(EVENT) + "\n") * (2 if mode == "duplicate" else 1)
    rows = rows.replace('"/fixture/tax.py"', json.dumps(str(cwd / "tax.py")))
    path.write_text(rows + ("{" if mode == "bad-session" else ""))
    if mode == "rerouted":
        emit("item.completed", item=dict(type="error", message="model rerouted: a"))
    emit("item.completed", item=dict(type="agent_message", text="No issues."))
    if mode != "incomplete":
        emit("turn.completed", usage={})
    if mode == "bad-stdout":
        sys.stdout.write("{")
    return int(mode == "nonzero")
