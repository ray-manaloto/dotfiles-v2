# Handoff: apt-mirror-pull-auth (no slot, read-only diagnosis; lead, 2026-12-06 18:50)

unblocks: none
Symptom: pc pull of the ghcr apt-mirror digest fails "failed to fetch anonymous token" (ctr-pc.log:7). Seen on an earlier failed run too.
Do READ-ONLY, no gate slot: find why the anonymous-token fetch fails (package visibility, rate limit, proxy or Tailscale userspace proxy env, docker credential helper, pull path) with multi-sample evidence on pc. Research first (repo, issues, PRs, docker/ghcr docs); ask no preference questions. Do not change pc config or pull credentials; propose any fix.
Output: a report file in `~/dev/tmp/lead-2026-11-30/` with a Findings disposition table (acted on, filed as a stream, proposed to owner, or dropped with reason). If a fix is small and clear, say so and name the stream to file.
