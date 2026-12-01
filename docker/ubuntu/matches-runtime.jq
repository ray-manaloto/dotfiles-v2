include "debugger-profile";
.Privileged == false
and ((.PidMode // "") == "" and (.UsernsMode // "") == "" and ((.IpcMode // "") | . == "" or . == "private"))
and ((.CapAdd // [] | map(ltrimstr("CAP_")) | sort) == ["PERFMON", "SYS_PTRACE"])
and ((.CapDrop // []) == [] and (.Devices // []) == [] and (.DeviceCgroupRules // []) == [])
and matches_debugger_profile($profile)
and ((.DeviceRequests // []) |
  if $cuda then
    length == 1 and .[0].DeviceIDs == ["0"] and .[0].Count == 0
    and .[0].Driver == "" and (.[0].Options // {}) == {}
    and (.[0].Capabilities | map(sort)) == [["compute", "gpu", "utility"]]
  else length == 0 end)
