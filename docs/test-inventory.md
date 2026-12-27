# Test inventory

This page has no per-test table, because such a table is out of date after a few merges. Read the current
numbers from CI, and use the rules below to decide what a test is for (#1299, D144).

## Which tests are slow

Every CI run publishes how long each test took. Pick a successful merge-queue or main run and download its times:

```sh
gh run list --workflow ci.yml --event merge_group --status success --limit 1
gh run download <run-id> --name pytest-durations --dir <new directory>
jq -r 'to_entries | sort_by(-.value)[:40][] | "\(.value)\t\(.key)"' <new directory>/durations.json
```

`durations.json` maps each pytest node ID to seconds, including setup and teardown. Subtests count toward their
parent. For pull requests and manual runs the artifact is called `pytest-durations-pr`.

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

Local `pr:ship-gates` runs pytest through hk. In `.github/workflows/ci.yml`, `Lint and gates` runs the other hk checks
and the project doctor once, and collects the full suite without executing it. Four GitHub-hosted jobs run pytest in
parallel, each using xdist with work stealing. The required `Lint, Gates, and Tests` job checks each result and
compares the combined node IDs with the full collection. A missing test fails even if a duplicate keeps the count
unchanged.

`Changes` selects one durations artifact from a successful main or merge-queue run for all four jobs. If the three most
recent candidates are unusable, the jobs use the slow tests listed in `.github/pytest-seed.json`. The CI-only
`pytest-split` plugin assigns the longest tests first to the lightest group and estimates unknown tests from the
average of known durations. To measure a change, take the whole path from the first lint or shard job starting until the
required job finishes. The required job alone measures only the final checks.
