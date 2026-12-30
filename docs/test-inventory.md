# Test inventory

This page has no per-test table, because such a table is out of date after a few merges. Read the current
numbers from CI, and use the rules below to decide what a test is for (#1299, D144).

## Which tests are slow

A merge-queue run stores how long each test took; a run on `main` normally reuses that result and stores nothing. Pick a
successful one and download its reports. If it has none, take the next older one:

```sh
gh run list --workflow ci.yml --event merge_group --status success --limit 5
gh run download <run-id> --pattern 'pytest-*' --dir <new directory>
grep -rhoE '<testcase [^>]*' <new directory> |
  sed -E 's/.* classname="([^"]*)" name="([^"]*)" time="([^"]*)".*/\3 \1 \2/' | sort -rn | head -40
```

Each of the four `pytest-<commit>-<run>-<attempt>-<index>` artifacts holds one `pytest.xml`. The time is in seconds and
includes setup and teardown. A skipped test includes its reason. The `-collection` artifact lists the expected tests.

## When a test can go

The `verification-altitude` skill decides between a unit test, a doctor check and an hk step. A unit test tests logic
in our own code. A fact about committed files belongs in a `[doctor.checks]` entry or an hk step.

Before removing a test because a check covers it:

1. Break the fact in a scratch copy. The test and the check must both fail, and both must pass again after the repair.
2. Confirm that the check runs where the test ran, at push time and over the whole tree in CI. A `[doctor.checks]` entry does,
   because the pre-push hook and CI both run `mise doctor project`, unless it checks the live host: such a check skips
   itself under `CI` or `DOTFILES_DOCTOR_SCOPE=repo`. An hk step does when it is also in
   `hooks["pre-push"]`, because CI runs `hk check --all`. A step that runs only in `pre-commit` does not count.
3. Never remove a test of our own logic or of a security rule.

## How CI splits the suite

Local `pr:ship-gates` runs pytest through hk. On GitHub, `Lint and gates` runs the other hk checks and the project
doctor, and lists all pytest node IDs without executing them. Each of the four matrix jobs runs
`mise run --shard i/4 ci:pytest`: mise deals the sorted test files across the jobs, and xdist uses work stealing within
a job. A blank file list is an error.

The required `Lint, Gates, and Tests` job checks the four reports against the independent list. Missing or duplicate
tests, unexpected skips and reports of another commit or run fail. After a restart of only the failed jobs, the newest
attempt of each shard counts, together with the reports kept from the jobs that had passed. To measure a change, take
the time from the first job starting until the required job finishes.
