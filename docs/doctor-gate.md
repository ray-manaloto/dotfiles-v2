# Doctor gate and severity ledger (D138)

`mise doctor` itself only passes or fails a check; severity lives outside it.

## Severity ledger

`unix/home/.config/mise/assets/doctor-severity.json` maps every declared
`[doctor.checks.<name>]` (root `mise.toml`, `mise/conf.d/**` fragments, and the
global `config*.toml` files in this repo) to one entry:

```json
{"level": "warn|fail", "expiry": "YYYY-MM-DD", "d_id": "D138"}
```

The `doctor-config` meta-check (doctor check + hk step, with a known-bad
canary) enforces: every declared check has an entry, every entry names a
declared check, `level` is `warn` or `fail`, `expiry` is not past, and
`d_id` is a `D<id>`. Staging: a new check starts `warn` for one release,
then flips to `fail` (its expiry forces that review). Expired warn entries
are renewed or flipped, never silently dropped. `cpp-ready-table` keeps its
own policy file for flipping its probe; when that flips, its ledger level
flips with it.

### Bypass (wedged checks only)

The ledger `bypass` object is the only sanctioned silence:

```json
{"bypass": {"<check>": {"reason": "...", "d_id": "D138", "expiry": "YYYY-MM-DD", "approved_by": "owner"}}}
```

`doctor-config` requires a non-empty reason, a D-id, a future expiry and
`approved_by: "owner"`. The gate prints every applied bypass as a `BYPASS`
line; without approval the entry does nothing.

## JSON contract

Consumers use `mise doctor project --json` (mise 2026.12.5 shape, pinned by
`tests/test_doctor_json_contract.py` against `tests/fixtures/doctor/project.json`):

```json
{"errors": ["..."], "checks": [{"name": "...", "description": null, "source": "...", "status": "pass|fail|error|skipped|blocked", "message": null, "hint": null}]}
```

Every field except `name` is nullable and must be treated as such; `errors`
stays empty even when checks fail, so never gate on it alone. Severity is
never parsed from `description` prose (warn-only wording in descriptions is
the trap the ledger replaces). The one-line agent contract:

```sh
mise doctor project --json | jq '.checks[] | select(.status=="fail")'
```

## Gate semantics

`python3 -I -B tasks/py/doctor_gate.py --json <file>` (or stdin) applies the
ledger. Repo-scope PR runs are the same command after
`DOTFILES_DOCTOR_SCOPE=repo mise doctor project --json`, where host-wrapped
checks self-skip through `tasks/py/host_check.sh`.

Wired consumers: the CI "Run mise doctor project checks" step and the
gh-doctor pre-push hook both feed JSON through this gate with
`--retry-errors` (the lock diagnostic still prints on a CI block). A
corrupted ledger entry fails closed (exit 2 naming the entry). Local-only
escape: `DOTFILES_DOCTOR_GATE=advisory` prints the verdict but exits 0;
never set it in CI or pre-push.

- blocks (exit 1) ONLY on `status == "fail"` at ledger `level == "fail"`
  (and not bypassed);
- `status == "error"` (timeout): retried once with `--retry-errors`
  (re-runs that check's declared `run`), then advisory;
- `status == "blocked"`: one advisory line naming the blocked checks; the
  root cause is the failing dependency's own entry, reported once;
- `status == "skipped"`: info. A `fail` at `warn`, or with no ledger entry,
  is advisory.

## Modularity (hybrid)

Command-only checks are declarative `[doctor.checks.<name>]` entries:
logic-free one-liners in `mise/conf.d/doctor/mise.toml` fragments
(`deps-audit-offline` is the first), richer wiring stays in the root
`mise.toml`. Logic-heavy checks live in the one Python family registry
`tasks/py/doctor_families/` returning a normalized `CheckResult`
(`mise-version-parity` as the `pin-parity` family is the first moved;
`guest-path-order`, `stdlib-only` and `config-hygiene` are named future
families). Check names and behavior are unchanged by either move.

## Phase 2 (spec only)

Test retirement follows the mutation-table spec in the plan's `progress.md`:
per retired test, a mutant that fails both the unit test and its replacement
check on a scratch copy, overlap for one release, and refusal when the
replacement is pre-commit-only or pushed-range-only. Nothing is retired in
Phase 1.
