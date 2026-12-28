# Shared gate slots

Heavy gates (`hk check --all`, `py:test`, `mise doctor project`, `pr:ship`, `pr:finish`) share the host with every other
agent, so each runs while holding a lane: `mise run gate:slot [--timeout N] [--label X] -- <cmd> [args...]`.
Do not write per-agent wrapper scripts. `gate:slot` is a thin facade (`tasks/gate/slot` maps the flags,
`tasks/py/gate_slot.py` does the work) over an inherited kernel `flock`, the building block the research chose over
home-built mkdir slots, `heavy`, `nlock`, `pueue` and mise lock pools (all of which admit a replacement while an orphaned
gate still runs after their launcher dies).

- **Lanes:** `s1.lock` to `s12.lock` under `$DOTFILES_GATE_SLOTS_DIR` (default `~/dev/tmp/gate-slots`, outside any
  checkout). The first gate creates the directory with mode 0700 on each host or guest. Status is read-only. Never unlink or
  recreate a lock file: the lock lives on the inode. Tests use a temp dir.
- **Capacity:** the worker budget is the Mac performance cores (physical cores on Intel) or half of Linux
  `nproc`, leaving room for the hub, embedding and runners. macOS allows one lane per two physical cores
  (efficiency cores included), at least one and at most five: five on the 8P+4E Mac, two on the 4-vCPU Tart VM.
  Linux allows one lane per two `nproc` threads (one per budgeted CPU), at most twelve. Pressure
  signals still govern ordinary lanes (D159). Focused runs and Mac suites target six workers alone,
  four with one busy sibling and two with more siblings.
  Each suite gets up to its share of the budget divided among the occupied lanes, with a minimum of one worker
  on macOS and two on Linux when the budget is at least two. A budget of one gives one worker.
  An explicit smaller `PYTEST_XDIST_AUTO_NUM_WORKERS` still wins. Outside a gate the project defaults to six.
  On the 24-thread remote host a focused run entering the twelfth lane gets two workers. Earlier suites keep their
  startup counts, so the total can exceed the budget. CPU and memory pressure still gate new starts.
  The runner containers in the organization's
  shared group have separate CPU and memory quotas and no host lane mount. The current lint job runs on hosted Ubuntu. Host-side wrappers <!-- env-policy: ok gate lanes are a host resource, a mechanism -->
  coordinate local gates. Runner provisioning and routing follow the separate runner decision in issue #395.
- **Full pytest runs on Linux** also take one of `admission.linux_full_suite_limit` locks (#1563).
  The registry allows two at once. Project guests share the host IPC namespace (D46), so the stable
  `full1.lock`, `full2.lock` files live in `/dev/shm/dotfiles-full-runs-<uid>/` (0700) across projects.
  Each full run gets the CPU budget divided by this limit, rounded down and bounded to one through six
  workers. On pc that gives each run six even with two busy focused lanes. Smaller explicit limits still win.
  This leaves agent admission unchanged (D152).
  The gate recognizes pytest without test paths, including `python -m pytest`, `uv run pytest`, `mise run py:test`
  and `hk check --all` with the pytest step. Options like `-k` or `-c` alone still scan the suite.
  Naming the test folder or a folder above it counts as full. So does `pytest` after a wrapper option that the
  gate doesn't know, such as `uv run --env-file x pytest`; end the options with `--` to be exact.
  For `hk check --all` it asks the code that picks the tests: a focused shipping gate (#1179) needs no full lock.
  If that code can't tell, the run counts as full. If the answer changes later, the suite takes the lock itself.
  The shipping receipt helper requests the locks after selecting the actual test modules and before locking
  the receipt. A fresh waiter releases any partial acquisition on each attempt. A nested gate keeps its
  outer lane and validates `DOTFILES_GATE_FULL_HELD` like `DOTFILES_GATE_HELD` before reusing a full lock.
- **Full-run priority** gives selected labels the next starts during a bounded window.
  The lead runs `mise run gate:slot --priority sync-helper,bundle-1 --ttl 900`. Use the same `--label`
  on the outer gate, or use the default plan ID. While the window is open, other full runs wait even if a
  slot is free. Repeat the command with `--ttl 0` to clear it early. The window expires automatically.
  A priority label changes only the order. Even a CPU grant still requires a free full lock.
  The status header and waiting messages show the full lock holders and active priority labels.
- **Admission** requires a free lane under the pressure limits (`flock(LOCK_EX | LOCK_NB)`).
  The 1-minute load average is no longer a gate: it counts runnable threads whatever their nice level or QoS, so a
  deprioritised multi-hour compiler build kept it near 130 on the 12-core Mac and starved every gate behind absolute
  thresholds (60/30/20) that were never normalised per core (the #320 merge waited over 20 minutes). The pressure
  check uses Linux PSI `some avg10` for CPU (`DOTFILES_GATE_PSI_CPU_MAX`) and
  memory (`DOTFILES_GATE_PSI_MEM_MAX`) from `/proc/pressure`, Linux available memory below `mem_available_min`
  percent of the total (`DOTFILES_GATE_MEM_AVAILABLE_MIN`; `/proc/meminfo` MemAvailable, or less under any finite cgroup
  v2 `memory.max` from the gate's own cgroup up, because PSI reports only once reclaim stalls and twelve suites beside swapless runners can
  exhaust memory first), and the macOS `kern.memorystatus_vm_pressure_level`
  (`DOTFILES_GATE_MEMLEVEL_MAX`; 4 = critical; level 2 "warn" is routine on a busy Mac). macOS also requires at
  least 8% idle plus nice CPU time (`DOTFILES_GATE_CPU_AVAILABLE_MIN`, sampled from Mach CPU ticks at 200 ms intervals for up to two seconds).
  The 8% floor reserves roughly one of the measured Mac's twelve cores. Linux PSI measures stalls across scheduling
  priorities, so a low-priority task can still contribute. After acquiring, the signals are read again and a tripped lane is closed at once, so a
  waiter never holds a lane while waiting. Retry after `DOTFILES_GATE_POLL` seconds (default 10) with 50% jitter.
- **Never wait blindly:** a waiter prints, at once and then every `DOTFILES_GATE_STATUS_EVERY` seconds (60), why it waits
  (the tripped signal or `all lanes busy`), the signal values, and what holds each lane with its age. The wait is bounded by
  `--timeout N`, else `DOTFILES_GATE_MAX_WAIT` (default 1800 s; `0` tries once): on expiry the command never runs,
  exit 75, and the message names the holders and the remediation.
- **Deprioritise background builds:** start a configured host compiler build with `mise run bg:heavy -- cmake --build <build-dir>`. On macOS the task uses
  `taskpolicy -b` plus nice 19. On Linux it requests a `systemd-run --user --scope` with minimal CPU/IO weight and a 25% soft memory limit.
  Without a user systemd scope it uses nice 19 and adds `ionice -c3` when available.
  Measured on the Mac host at load 117: `taskpolicy -b` (strict background QoS) did not run even `echo` within 100 s, so the
  lead can select `DOTFILES_BG_QOS=utility` for a build that needs to make progress during sustained foreground work.
- **Lead grant:** `mise run gate:slot --grant "<reason, 20+ chars>" --label "$PLAN_ID" --max-uses 1 --ttl 900` records a single-use, 15-minute grant for the matching label in
  `<slots dir>/bypass-grants.jsonl`. A grant may waive the CPU threshold. Each use still acquires a lane and obeys
  memory pressure limits and the worker budget. After admission checks pass, one ledger entry consumes the grant
  and records the lane, label, command, reason and expiry. A refused admission or failed append leaves the grant
  available until expiry. The gate prints successful use on stderr. Agents share a local OS account. Only the lead is authorized
  to issue a grant, and the lead reports each grant to the owner. The ledger records the OS account and reason.
  `--status` shows the active grant. `--revoke` appends a revocation and preserves history. The detached lock-step
  sync runner records failed admission in its normal receipt.
- **Hold:** the winner marks the descriptor inheritable and `exec`s the command, so no launcher stays alive and the gate
  process itself owns the lock. The kernel frees the lane when the last process holding that open file description exits,
  including after `SIGKILL`. There is no owner token, no pid check and no reaping. Killing the launcher while gate work
  is still running keeps the lane busy for exactly as long as any inheriting descendant lives.
  A directly gated `pr:ship` holds the lane through local gates and the Git pre-push hook, then explicitly unlocks it on
  successful push. Other worktrees can use the lane during the remote CI wait. A ship nested inside another gate keeps
  the outer command's lane for its usual lifetime. A standalone gated `pr:ship-gates` on the default remote path
  unlocks its lane once the Mac-local legs finish, since the remote legs only wait on the guest; under `pr:ship`
  (`DOTFILES_GATE_KEEP_LANE=1`) the lane stays for the push. The unlock frees the whole inherited lane, so gate
  `pr:ship-gates` on its own, never inside a wrapper that does more local work after it.
- **Disk guard (exit 73):** a gate never starts while the data volume is at or above the fleet registry's `disk_fail_percent`
  (95%), the threshold `fleet:status` and the `disk-pressure` doctor check use. Waiting frees nothing, so it refuses at once with the
  free GiB and the `host:reclaim` remediation; a lead grant does not waive it. `--status` shows the disk use. The
  `roll:start --apply` disk guard moved to `herdr-mods` with the roll tasks (2026-12-02 disk-full incident).
- **Fail closed (exit 70):** an unreadable operating-system pressure signal, a missing or inaccessible lock dir, or any open/flock error
  other than "busy". A command that is not found exits 127 before taking a lane (a late exec failure: 127 not found, 126 not executable);
  a usage error exits 64 and a timeout 75.
- **Thresholds and verdict:** every default limit above (and the launcher's load factor) is declared once in the fleet registry's `admission` block (`unix/home/.config/mise/assets/fleet-registry.json`); an env override applies to one invocation. `mise run gate:slot --status --json` prints the machine-readable admit/hold verdict (`admit`, `hold` naming the signal and its value, `signals`, `thresholds`) and exits 0 to admit, 1 to hold, 70 when the registry is unreadable; unlike a lane it also holds when the load average exceeds `load_factor` x cores; any launcher or dispatcher uses it, and a held task stays queued.
- **Status:** `mise run gate:slot --status` takes no lane and writes nothing (it never creates the lock dir): each lane is probed with a non-blocking shared `flock`, so
  busy/free is the kernel's answer. The one-line label in the lock file (pid, who, start time, command) is advisory: a busy
  lane without one prints `held, owner unknown`, a label on a free lane is ignored, and holder pids come from `lsof` (`--status` says so when `lsof` is missing or fails). A probe holds a shared lock for microseconds, so a concurrent acquirer can see a free lane as busy once; it falls to the next lane or retries after the poll, never over-admits.
- **Nested calls:** the outer holder exports `DOTFILES_GATE_HELD=<lane>:<fd>`. An inner `gate:slot` is admitted only when
  that fd is open on the lane's lock inode (same device and inode) and a non-blocking `flock` on it succeeds, so it
  really is the holder. An environment marker alone never admits a job; a stale marker is dropped and a lane is
  acquired normally.
- **Limits of the mechanism:** programs that close every extra descriptor (`close_fds=True` workers), detached or
  daemonised children, proxy exits, VM resets and remote disconnects can end ownership early; a long-lived child that
  inherits the descriptor can keep a lane busy longer than intended. One lock authority serves one physical host (the Mac
  host outside Docker and Tart; `pc` around its own container gates). Keep coordination on that host, including for jobs
  started elsewhere.

## Measured on the Mac host (2026-12-01)

- **`mise doctor project`, drained naturally:** the lane was free the moment the gate exited, also when doctor started its
  own pitchfork supervisor (isolated `PITCHFORK_STATE_DIR`). The supervisor daemonises without the descriptor, so pitchfork
  is not a lane holder and needs no exception. The unidentified post-doctor holder in the research kill trial was the
  doctor's orphaned check subprocesses (for example `shipkit worktree audit --doctor`, which `lsof` showed holding the lane
  for about one second after the doctor process was killed); that is the intended behaviour.
- **Cancel drains the pytest family:** `SIGINT` and `SIGTERM` sent to the outer `mise run gate:slot -- mise run py:test`
  (and `SIGINT` to its process group) ended the whole `uv run pytest -n auto` family; the lane freed at the moment the last
  descriptor holder (`mise`, `uv`, the pytest controller) exited, never before, after 0.06 s to 7.7 s depending on how
  long pytest took to unwind. Measured exception: xdist workers start with `close_fds=True`, so they do not hold the lane.
  Their final exit came 0.16 to 0.17 s after the lane freed in two of three runs; a gate admitted in that window overlaps
  dying workers that are already shutting down.
