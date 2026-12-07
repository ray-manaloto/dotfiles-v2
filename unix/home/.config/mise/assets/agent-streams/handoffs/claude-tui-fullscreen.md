# claude-tui-fullscreen

Owner decision 2026-12-06 (verbatim option): "Declare fullscreen everywhere (Recommended)".
Seen: in sync run 1796604294442415000-f091c87fdbc9, proj-knowledge-base-v2 failed harness-config-drift with `FAIL unowned ~/.claude/settings.json: tui`.
The KB guest has `"tui": "fullscreen"`, set by a manual "Yes, try it" click. Mac, pc dotfiles-v2 and the other proj guests have none.
Work: declare `"tui": "fullscreen"` in the managed Claude settings fragment (unix/home/.config/mise/assets/claude/settings-common.json), so it's
governed by harness-config.json, and make sure the renderer prompt no longer appears in a fresh guest. Red-first: harness-config-drift fails on
an unowned `tui` key (today's state) and passes once the fragment renders it. Small change, so ship it alone and fast: KB goes red on every sync until it lands.
