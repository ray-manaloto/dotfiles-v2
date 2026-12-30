---
type: Ruling
title: "No fnox set against Doppler; new secrets go to dotfiles-lead"
status: stable
generated: {by: chief-of-staff, at: "2026-11-10T09:10:00-06:00"}
---

Relayed from the owner by windows-desktop-lead (t29r) on 2026-11-10.

- The only global fnox secret is a read-only Doppler service token (dotfiles/dev_personal). `fnox exec` can read Doppler refs; nothing can add secrets through it.
- `fnox set --provider doppler_*` does not write to Doppler. It writes the plaintext value into the local fnox.toml. Never run it.
- Until dotfiles-lead (t2b6) lands a write path (a write token plus a global mise task), send any new secret need to dotfiles-lead.
- PC_RUNNER_APP_KEY (runner App ray-manaloto-pc-runner) is for windows-desktop only.
- One open security item: [left out of this public copy].
