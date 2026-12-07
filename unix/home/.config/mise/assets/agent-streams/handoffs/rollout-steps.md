# rollout-steps

unblocks: none

Source: retro-2026-12-06-rollout-daemon-kill.md (checks 1-3). The owner asked for a pr:finish rollout step that stops leaked daemons
before the lock-step sync deploys a fix. Retro finding: a stop must run **after** the target syncs and before its next timer run, because
a stop before the deploy is undone by the old code (seen at 18:23 today).

Work:

1. A declared rollout file per PR (`rollout/<slug>.toml`: target, when = "after-sync", run = "<mise task>"). Pick the schema-first form
   with a JSON Schema.
2. pr:finish refuses a PR whose body carries rollout prose but declares no step (red-first: the #615 body).
3. The lock-step sync leaf runs each declared step once after its target syncs to a sha containing it, and records the step in the run receipt.
4. `agents:secrets-stop-leaked`: stops only `fnox --profile agents … daemon serve` pids whose fds point into ~/.local/state/agent-secrets,
   then starts dev.mise.agents-secrets.service once.
5. Writer self-heal in secrets-write: on lock_fd failure, name the holder. If it is an fnox agents daemon, stop it and retry once.
   Red-first: a pre-leaked daemon fixture.
Never kill other fnox daemons (gdrive, default, or ones inside containers under /opt/mise).
