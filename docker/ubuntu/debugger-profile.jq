# Docker stores a compacted copy of the profile in HostConfig.SecurityOpt.
def is_usable_debugger_profile:
  (type == "object")
  and (.defaultAction == "SCMP_ACT_ERRNO")
  and ((.syscalls | type) == "array")
  and ((.syscalls | length) > 0);

def matches_debugger_profile($profile):
  (($profile | type) == "array")
  and (($profile | length) == 1)
  and ($profile[0] | is_usable_debugger_profile)
  and ((.SecurityOpt | type) == "array")
  and ((.SecurityOpt | length) == 1)
  and ((.SecurityOpt[0] | type) == "string")
  and (.SecurityOpt[0] | startswith("seccomp="))
  and (
    (.SecurityOpt[0] | ltrimstr("seccomp=") | try fromjson catch null) as $recorded
    | ($recorded | is_usable_debugger_profile)
    and $recorded == $profile[0]
  );

def matches_debugger_runtime($profile):
  (.Privileged == false)
  and ((.CapAdd | type) == "array")
  and ((.CapAdd | map(ltrimstr("CAP_")) | sort) == ["PERFMON", "SYS_PTRACE"])
  and (
    .CapDrop == null
    or ((.CapDrop | type) == "array" and (.CapDrop | length) == 0)
  )
  and matches_debugger_profile($profile);

# Shared by container:up (HostConfig input), container:sync and the live doctor.
def matches_development_hostconfig($profile; $cuda):
  matches_debugger_runtime($profile)
  and ((.PidMode // "") == "" and (.UsernsMode // "") == "" and .IpcMode == "host" and .NetworkMode == "host" and .CgroupnsMode == "host")
  and ((.Ulimits // [] | map({key: .Name, value: [.Soft, .Hard]}) | from_entries) as $limits
    | $limits.memlock == [-1, -1] and $limits.nofile == [1048576, 1048576]
    and $limits.core == [-1, -1] and $limits.rtprio == [99, 99])
  and ((.Devices // []) == [] and (.DeviceCgroupRules // []) == [])
  and ((.DeviceRequests // []) |
    if $cuda then
      length == 1 and .[0].DeviceIDs == ["0"] and .[0].Count == 0
      and .[0].Driver == "" and (.[0].Options // {}) == {}
      and (.[0].Capabilities | map(sort)) == [["compute", "gpu", "utility"]]
    else length == 0 end);

# Input is {HostConfig, Config:{Labels}}; the CUDA choice is read from the
# image label and is only valid on pc.
def matches_development_container($profile; $is_pc):
  (((.Config.Labels // {})["io.dotfiles-v2.cuda"] // "false") as $label
   | ($label == "false" or ($label == "true" and $is_pc))
     and (.HostConfig | matches_development_hostconfig($profile; $label == "true")));
