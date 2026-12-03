"""Exercise fresh Beszel account setup through the alerts task."""

import json
import os
import subprocess
from pathlib import Path


def test_fresh_notification_settings_and_rerun(tmp_path: Path) -> None:
    ssh = tmp_path / "ssh"
    ssh.write_text(
        '#!/bin/sh\ncase "$*" in *ntfy-topic*) echo fixture-destination ;; *) echo hub.example ;; esac\n'
    )
    ssh.chmod(0o755)
    curl = tmp_path / "curl"
    curl.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
state = Path(os.environ["HUB_STATE"])
url = next(arg for arg in sys.argv if arg.startswith("https://"))
user, ident = "u" * 15, "s" * 15
if "/systems/records" in url:
    result = {"items": [{"id": ident, "name": "Mac"}]}
elif "/alerts/records" in url:
    result = {"items": [{"value":85, "min":10}]}
elif "/users/auth-refresh" in url:
    result = {"record":{"id":user}}
elif "/user_settings/records" in url:
    if "POST" in sys.argv:
        assert not state.exists() and json.load(sys.stdin) == {"user":user}
        result = {"id":ident, "user":user, "settings":{"emails":["owner@example.invalid"]}}
        state.write_text(json.dumps(result))
    elif "PATCH" in sys.argv:
        result = json.loads(state.read_text())
        result.update(json.load(sys.stdin))
        state.write_text(json.dumps(result))
        with state.with_suffix(".writes").open("a") as out: print("patch", file=out)
    else:
        items = [json.loads(state.read_text())] if state.exists() else []
        result = {"items":items,"totalItems":len(items)}
elif "/beszel/test-notification" in url:
    assert json.load(sys.stdin)["url"] in json.loads(state.read_text())["settings"]["webhooks"]
    result = {"err":False}
else:
    raise ValueError(url)
print(json.dumps(result))
""")
    curl.chmod(0o755)
    state = tmp_path / "settings"
    task = Path(__file__).resolve().parents[1] / "tasks/hub/alerts"
    env = dict(
        os.environ,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        HUB_STATE=str(state),
        usage_notify_from_pc="true",
        usage_apply="true",
    )
    for _ in range(2):
        run = subprocess.run(
            [task], capture_output=True, text=True, env=env, check=True
        )
        assert "fixture-destination" not in run.stdout + run.stderr
    assert state.with_suffix(".writes").read_text().splitlines() == ["patch"]
    assert json.loads(state.read_text())["settings"] == {
        "emails": ["owner@example.invalid"],
        "webhooks": ["ntfy://ntfy.sh/fixture-destination"],
    }
