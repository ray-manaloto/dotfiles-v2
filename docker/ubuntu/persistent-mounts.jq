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
# Host kernel filesystems hold no guest data; host-equivalent.jq checks them.
| map(select(.Type != "bind" or (.Destination | startswith("/sys/") | not)))
| map([.Type, (if .Type == "volume" then .Name else .Source end), .Destination, .RW])
| sort == ($expected | sort)
