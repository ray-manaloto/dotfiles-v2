# Compare every mounted path before reusing or discarding a writable layer.
# --argjson extras: the guest's host-backed binds from guest-state.jq ([[src, dst, rw]], default []). They hold no
# writable-layer data, so a guest is accepted with any subset of them (none before its first recreate with them, some
# when an entry gains a bind).
def volume($suffix; $dst): ["volume", ($name + "-" + $suffix), $dst, true];
def bind($src; $dst; $rw): ["bind", $src, $dst, $rw];
($ARGS.named.extras // []) as $extras
| [
  volume("board"; "/home/dev/.config/board"),
  volume("build"; "/build"),
  volume("claude"; "/home/dev/.claude"),
  # A backed-up legacy default guest can lack this mount. A present mount must still match exactly.
  (if $project or $ARGS.named.codex_backed_up != true or any(.[]; .Destination == "/home/dev/.codex")
   then volume("codex"; "/home/dev/.codex") else empty end),
  volume("opencode"; "/home/dev/.local/share/opencode"),
  volume("zcode"; "/home/dev/.zcode"),
  volume("tailscale"; "/home/dev/.local/state/tailscale"),
  bind($keys; "/run/agent-secrets"; false),
  (if $project then volume("workspace"; "/workspace"), volume("project"; "/project"), volume("agy"; "/home/dev/.gemini/antigravity-cli")
   else bind($workspace; "/workspace"; true) end)
] as $expected
# The host kernel filesystems hold no guest data; host-equivalent.jq checks them
# per target. Any other bind under /sys is still unexpected.
| map(select(.Type != "bind" or .Source != .Destination
    or (.Destination | IN("/sys/fs/bpf", "/sys/kernel/btf", "/sys/kernel/debug", "/sys/kernel/tracing") | not)))
| map([.Type, (if .Type == "volume" then .Name
               elif .Type == "bind" and $ARGS.named.desktop == true and (.Source | startswith("/host_mnt/"))
               then (.Source | ltrimstr("/host_mnt"))
               else .Source end), .Destination, .RW])
| map(select(.[0] != "bind" or (.[1:] as $b | any($extras[]; . == $b) | not))) | sort
# The dotfiles-v2 guest gained its agy volume later: one created before that keeps agy state in its
# writable layer, so it is accepted without the volume until its next recreate adds it.
| . == ($expected | sort)
  or ($project | not) and . == ([$expected[], volume("agy"; "/home/dev/.gemini/antigravity-cli")] | sort)
