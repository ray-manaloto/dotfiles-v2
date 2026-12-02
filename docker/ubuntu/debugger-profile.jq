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
  and ((.CapAdd | sort) == ["CAP_PERFMON", "CAP_SYS_PTRACE"])
  and (
    .CapDrop == null
    or ((.CapDrop | type) == "array" and (.CapDrop | length) == 0)
  )
  and matches_debugger_profile($profile);
