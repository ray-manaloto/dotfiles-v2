# OpenWiki builds need a coverage gate (owner, 2026-11-13)

**Cause, found by free-models-lead.** The egm code wiki missed where `/egm-draft` saves the design
(`<DESIGN_DIR>/<FEATURE>.md` plus `SITEMAP.md`):

- Page planning was broad: 8 pages.
- `skills/egm-draft/SKILL.md` and `docs/getting_started.md` were never cited.
- The judge checks claim accuracy, not coverage, so a thin wiki passes every gate.

**Ruling.** Owner, verbatim: "option 1 / must fix the pipeline skills/workflow to correct this also".

- (A) A free coverage gate lists the tracked skill, command and doc files that no claim cites.
- (B) The build prompt carries a coverage rule: one page or section per user-facing skill or command, covering its
  inputs, its outputs and where it writes files.
- The pipeline skills and the workflow docs are updated to apply A and B.
- (C) A targeted update build of the egm code wiki follows, for about $2-4.
- After C, gate A runs on the jouet and agnix wikis. Rebuilding them needs the owner's OK.

Owner: free-models-lead.
