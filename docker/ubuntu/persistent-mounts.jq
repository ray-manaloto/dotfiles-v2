# Compare every mounted path before reusing or discarding a writable layer.
def volume($suffix; $dst): ["volume", ($name + "-" + $suffix), $dst, true];
def bind($src; $dst; $rw): ["bind", $src, $dst, $rw];
[
  volume("board"; "/home/dev/.config/board"),
  volume("build"; "/build"),
  volume("claude"; "/home/dev/.claude"),
  volume("codex"; "/home/dev/.codex"),
  volume("opencode"; "/home/dev/.local/share/opencode"),
  volume("zcode"; "/home/dev/.zcode"),
  volume("tailscale"; "/home/dev/.local/state/tailscale"),
  bind($keys; "/run/agent-secrets"; false),
  (if $project then volume("workspace"; "/workspace"), volume("project"; "/project"), volume("agy"; "/home/dev/.gemini/antigravity-cli")
   else bind($workspace; "/workspace"; true) end)
] as $expected
| map([.Type, (if .Type == "volume" then .Name
               elif .Type == "bind" and $ARGS.named.desktop == true and (.Source | startswith("/host_mnt/"))
               then (.Source | ltrimstr("/host_mnt"))
               else .Source end), .Destination, .RW])
| sort == ($expected | sort)
