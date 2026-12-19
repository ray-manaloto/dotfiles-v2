# The standard pc and Mac instances use separate Docker engines.
# Each guest reserves a Tailscale UDP port and a loopback proxy port. A guest may also reserve loopback TCP service
# ports in "tcp", keyed by the env var the guest receives (guests share the host network, so a service binds
# 127.0.0.1:<port> on the Docker host itself). Every port in the file is distinct.
def port: type == "number" and floor == . and . >= 1024 and . <= 65535;
def distinct: length == (unique | length);
def all_ports: [.[] | .udp, .proxy, ((.tcp // {})[])];
if type != "array" or length == 0
  or (all(.[]; ((keys - ["tcp"]) == ["guest","proxy","udp"])
    and (.guest | test("\\A(dotfiles-v2|proj-[a-z0-9][a-z0-9-]*)\\z"))
    and (.udp | port and . != 41641) and (.proxy | port and . != 1055)
    and ((.tcp // {}) | type == "object"
      and (to_entries | all(.key | test("\\A[A-Z_][A-Z0-9_]*\\z")) and all(.[]; .value | port and . != 1055 and . != 41641)))) | not)
  or (map(.guest) | distinct | not)
  or (all_ports | distinct | not)
then error("invalid or conflicting Tailscale guest port reservations")
elif $guest == "" then true
else (map(select(.guest == $guest)) | first // error("reserve Tailscale ports for " + $guest))
end
