# The standard pc and Mac instances use separate Docker engines.
def port: type == "number" and floor == . and . >= 1024 and . <= 65535;
def distinct: length == (unique | length);
if type != "array" or length == 0
  or (all(.[]; (keys == ["guest","proxy","udp"])
    and (.guest | test("\\A(dotfiles-v2|proj-[a-z0-9][a-z0-9-]*)\\z"))
    and (.udp | port and . != 41641) and (.proxy | port and . != 1055)) | not)
  or (map(.guest) | distinct | not)
  or (map(.udp) | distinct | not)
  or (map(.proxy) | distinct | not)
then error("invalid or conflicting Tailscale guest port reservations")
elif $guest == "" then true
else (map(select(.guest == $guest)) | first // error("reserve Tailscale ports for " + $guest))
end
