include "debugger-profile";
matches_debugger_runtime($profile)
and ((.PidMode // "") == "" and (.UsernsMode // "") == "" and ((.IpcMode // "") | . == "" or . == "private"))
and ((.Devices // []) == [] and (.DeviceCgroupRules // []) == [])
and ((.DeviceRequests // []) |
  if $cuda then
    length == 1 and .[0].DeviceIDs == ["0"] and .[0].Count == 0
    and .[0].Driver == "" and (.[0].Options // {}) == {}
    and (.[0].Capabilities | map(sort)) == [["compute", "gpu", "utility"]]
  else length == 0 end)
