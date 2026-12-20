---
name: agy-session-ops
description: >-
  Use when restarting or resuming an Antigravity CLI session or its Mac
  remote-control daemon cleanly,
  reloading settings.json or mcp_config.json, coordinating via hybrid native
  send_message and idle Herdr wake doorbells with peer agy sessions, or
  verifying host ~/.gemini/config/ sync.
metadata:
  upstream-kind: original
---

# Antigravity Session & Peer Coordination Checklist

## 1. Restart / Resume Antigravity (`agy`)

1. Check `hc get "$HC_TERMINAL_ID" --json` first to verify whether the tab
   wraps a login shell (`/bin/zsh -l`) and read `foreground.argv` for the active
   `--conversation` UUID.

2. Verify host `~/.gemini/config/` sync before telling the user to restart:

   ```sh
   mise run host:sync-gemini --check
   ```

   If drifted, run `mise run host:sync-gemini` first so updated hooks (including
   `agy-dcg-guard.py`), rules, and skills load when `agy` restarts.

3. Give exact manual resume steps: `/exit` in the session -> verify `pwd` ->
   `agy --conversation <id>` (reloads `~/.gemini/antigravity-cli/settings.json`
   without ephemeral whole-harness CA wrappers).

4. Verify after resume: run a blocked/allowed check such as `fnox --version` for
   `settings.json` and a live research query via scoped `fnox -c ~/.config/fnox/research.toml -P research --no-defaults proxy run` when Doppler tokens are needed.

5. Launch agy without `--effort`: the managed model is `Orchestrator (Neon)`,
   which rejects it (`--effort is not supported for the current model`, then
   ignored). To pick a level, pass `--model <id>` from `agy models` (for
   example `gemini-4-neon-xhigh`); xhigh is the highest level agy offers.

6. Restart the Mac host's `agy remote-control` daemon (for example onto a new
   agy binary) only through the guard, then confirm it:

   ```sh
   mise run host:agy-rc-guard --restart && mise run host:agy-rc-guard --check
   ```

   `--restart` stops the daemon, reseeds the OAuth token file when it is
   missing, starts it, and waits for `Authenticated as` in the daemon log. A
   bare `launchctl kickstart -k` brings it back signed out (#1401). The reseed's
   `agy --print /status` is a model turn on the agy subscription, not a status
   check, so never reuse it as a cheap probe.

## 2. Hybrid `agy <-> agy` Peer Messaging (Native + Idle/Done Doorbell)

1. Deliver the full structured payload (including your `conversationId` and an
   explicit receipt request) via native `send_message` to the peer's
   `conversationId`. Never send full payloads via `hc send`, and never touch or
   read `ANTIGRAVITY_CSRF_TOKEN`.

2. Discover the live peer tab dynamically by matching `--conversation <uuid>` via
   `hc ls --json` and `hc get <tab-id> --json` (do not reuse hardcoded pre-restart
   tab IDs after `agy` restarts). If `status.state` is `"idle"` or `"done"`, send a
   single 1-line Herdr wake doorbell (`<= 220` chars, omitting `--if idle` when
   `state == "done"`):

   ```sh
   hc send <tab-id> "Wake doorbell: check incoming native send_message from <sender> (<id>)."
   ```

   If `status.state` is `"working"` (or `"blocked"`), do not send `hc send`.

3. Verify delivery via explicit peer reply or a follow-up `hc get <tab-id> --json`
   turn transition.

4. When reporting to the owner, identify peer terminals as `tab-name (id)`,
   state the channel (`native send_message`, plus `hc send` wake doorbell if
   sent), and distinguish **dispatched (receipt pending)** from **receipt
   confirmed**.

### Lead and shepherd file delivery

Use `agent-send <tab-id> --file <path>`. Claude Code tabs are never typed into
(exit 66: a focused subagent view swallows the text); the file is deferred to
`agent-inbox` for the shepherd to relay with `SendMessage` (see
`docs/fleet-watch.md`). Codex takes a send when
idle, working or done (a finished turn; Herdr has no `--if done` condition,
[herdr-core #154](https://github.com/herdrdev/herdr-core/issues/154), so that
send is unconditional). Antigravity takes only a Wake doorbell, at idle or
done (also an unconditional send at done). Exit codes:
75 busy or the state changed before the paste (status_mismatch; nothing typed,
the file stays pending with the caller); 9 blocked on a person (nothing typed,
copied to `agent-inbox`); 69 error state (nothing typed). `--interrupt` stops a
working agent first and never touches a blocked one.

To avoid stranding a pending file, run `agent-send <tab-id> --file <path>
--when-idle --ttl 2h` in the harness background runner. It waits on `hc wait`,
sends once at idle (or done), and records a receipt (delivered, expired 124,
cancelled 125, file changed 65). `agent-send --cancel <id> --reason superseded`
withdraws it; `agent-send --report` lists pending, stranded (waiter gone) and
undelivered sends with their age and resend command. The foreground program can
still change between the app check and the paste
([herdr-core #526](https://github.com/herdrdev/herdr-core/issues/526)).

## 3. Hook Self-Checks Before Shipping Changes

- Run `mise doctor project` (`agy-hc-send-guard`, `agy-pwf-guard`,
  `agy-interactive-questions`, `post-task-learn`, `agy-skill-cutoff`,
  `host-gemini-sync`) after editing any managed `.gemini/config/` file.

## 4. Headless `agy --print` MCP Tool Calls

- Print mode cannot answer a permission prompt, so an MCP tool call needs a
  one-session allow rule in the exact `mcp(<server>/<tool>)` form:

  ```sh
  agy --print "Call the openwiki MCP tool openwiki_list_workspaces once" \
    --output-format text \
    --settings '{"permissions":{"allow":["mcp(openwiki/openwiki_list_workspaces)"]}}'
  ```

- `/mcp` and `/status` are interactive commands; use `agy mcp list` to see
  configured servers, and a model prompt that calls the tool to prove agy can
  spawn the server in its own environment.
