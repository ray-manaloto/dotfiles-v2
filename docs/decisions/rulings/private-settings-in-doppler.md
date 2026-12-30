---
type: Ruling
title: "Private machine settings live in Doppler, applied through fnox"
description: "Non-public settings (such as the PC LAN IP for pc-lan) are Doppler secrets, rendered at apply time."
tags: [ruling, secrets, dotfiles]
status: active
---

Owner instruction, 2026-11-11, given to dotfiles-lead (t2c5) and relayed to every lead and child by chief-of-staff.

Machine settings that should not be public live in Doppler, for example the PC LAN address of the `ssh pc-lan` break-glass host. They are read through a fnox profile at apply time:

- mise `[bootstrap.secrets]` names the env var.
- A `[dotfiles] mode=template` or `[bootstrap.files]` template uses `secret(name=...)`.
- The apply runs as `fnox exec -P <profile> --no-defaults -- mise dot apply`.

Values are written only through dotfiles-lead's `secret:set` path or the Doppler UI, never with `fnox set` on a doppler provider. See also [[universal-secrets-profiles]].
