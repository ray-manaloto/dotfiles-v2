#!/usr/bin/env python3
"""Minimal DAP stdio client probing lldb-dap breakpoints, locals, and exit."""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
import time
from typing import Any


def main() -> int:
    """Connect to lldb-dap, verify breakpoint and locals, and print PASS."""
    try:
        dap = sys.argv[1]
        prog = sys.argv[2]
        src = sys.argv[3]
        line = int(sys.argv[4])
        proc = subprocess.Popen([dap], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    except (IndexError, ValueError, OSError) as exc:
        sys.stderr.write(f"FAIL: {type(exc).__name__}: {exc}\n")
        return 1

    seq = 0
    pending: list[dict[str, Any]] = []
    inbox: queue.Queue[dict[str, Any] | str] = queue.Queue()

    def send(cmd: str, args: dict[str, Any] | None = None) -> int:
        nonlocal seq
        seq += 1
        body = json.dumps(
            {"seq": seq, "type": "request", "command": cmd, "arguments": args or {}}
        ).encode("utf-8")
        assert proc.stdin is not None
        proc.stdin.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        proc.stdin.flush()
        return seq

    def reader() -> None:
        assert proc.stdout is not None
        try:
            while True:
                hdr = b""
                while not hdr.endswith(b"\r\n\r\n"):
                    ch = proc.stdout.read(1)
                    if not ch:
                        inbox.put("lldb-dap exited")
                        return
                    hdr += ch
                n = int(
                    hdr.decode("utf-8")
                    .lower()
                    .split("content-length:")[1]
                    .split("\r\n")[0]
                )
                inbox.put(json.loads(proc.stdout.read(n)))
        except Exception as exc:
            inbox.put(f"bad message from lldb-dap: {exc!r}")

    threading.Thread(target=reader, daemon=True).start()

    def wait(pred: Any, timeout: float = 60.0) -> dict[str, Any]:
        for idx, msg in enumerate(pending):
            if pred(msg):
                return pending.pop(idx)
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError(
                    f"lldb-dap sent nothing the probe was waiting for in {timeout}s"
                )
            try:
                msg = inbox.get(timeout=left)
            except queue.Empty as exc:
                raise TimeoutError(
                    f"lldb-dap sent nothing the probe was waiting for in {timeout}s"
                ) from exc
            if isinstance(msg, str):
                raise RuntimeError(msg)
            if pred(msg):
                return msg
            pending.append(msg)

    def req(cmd: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        req_seq = send(cmd, args)
        resp = wait(
            lambda m: m.get("type") == "response" and m.get("request_seq") == req_seq
        )
        if not resp.get("success"):
            err = (resp.get("body") or {}).get("error", {}).get("format")
            raise RuntimeError(f"{cmd}: {resp.get('message') or err}")
        return resp.get("body") or {}

    def event(*names: str) -> Any:
        return lambda m: m.get("type") == "event" and m.get("event") in names

    try:
        req(
            "initialize",
            {
                "clientID": "probe",
                "adapterID": "lldb-dap",
                "linesStartAt1": True,
                "columnsStartAt1": True,
                "pathFormat": "path",
            },
        )
        launch_seq = send("launch", {"program": prog})
        launch_resp: dict[str, Any] | None = None
        while True:
            msg = wait(
                lambda m: (
                    (m.get("type") == "event" and m.get("event") == "initialized")
                    or (
                        m.get("type") == "response"
                        and m.get("request_seq") == launch_seq
                    )
                )
            )
            if msg.get("type") == "response":
                launch_resp = msg
                if not launch_resp.get("success"):
                    err = (launch_resp.get("body") or {}).get("error", {}).get("format")
                    raise RuntimeError(f"launch: {launch_resp.get('message') or err}")
            else:
                break
        bp = req(
            "setBreakpoints",
            {"source": {"path": src}, "breakpoints": [{"line": line}]},
        )["breakpoints"][0]
        req("configurationDone")
        if launch_resp is None:
            launch_resp = wait(
                lambda m: (
                    m.get("type") == "response" and m.get("request_seq") == launch_seq
                )
            )
            if not launch_resp.get("success"):
                err = (launch_resp.get("body") or {}).get("error", {}).get("format")
                raise RuntimeError(f"launch: {launch_resp.get('message') or err}")
        stop = wait(event("stopped", "exited", "terminated"))
        reason = stop.get("body", {}).get("reason")
        if stop["event"] != "stopped":
            raise RuntimeError(
                f"program {stop['event']} without stopping at line {line}"
            )
        tid = stop["body"]["threadId"]
        frame = req("stackTrace", {"threadId": tid, "levels": 1})["stackFrames"][0]
        scopes = req("scopes", {"frameId": frame["id"]})["scopes"]
        local_scope = next(s for s in scopes if s["name"].lower().startswith("local"))
        vars_map = {
            v["name"]: v
            for v in req(
                "variables", {"variablesReference": local_scope["variablesReference"]}
            )["variables"]
        }
        kids = [
            k["value"]
            for k in req(
                "variables", {"variablesReference": vars_map["v"]["variablesReference"]}
            )["variables"]
        ]
        s_val = vars_map["s"]["value"]
        req("continue", {"threadId": tid})
        end_ev = wait(event("exited", "stopped", "terminated"))
        if end_ev["event"] != "exited":
            raise RuntimeError(f"program {end_ev['event']} after continue, not exited")
        exit_code = end_ev["body"]["exitCode"]
        req("disconnect", {"terminateDebuggee": True})
        proc.wait(timeout=20)
        failed = [
            name
            for name, ok in (
                ("breakpoint not verified", bp.get("verified")),
                (f"stop reason {reason!r}", reason == "breakpoint"),
                (f"v children {kids}", kids == ["1", "2", "3"]),
                (f"s is {s_val}", s_val == '"p2996"'),
                (f"exit code {exit_code}", exit_code == 0),
            )
            if not ok
        ]
        if failed:
            sys.stdout.write("FAIL: " + "; ".join(failed) + "\n")
            return 1
        sys.stdout.write("PASS\n")
        return 0
    except Exception as exc:
        sys.stdout.write(f"FAIL: {type(exc).__name__}: {exc}\n")
        return 1
    finally:
        if proc.poll() is None:
            proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
