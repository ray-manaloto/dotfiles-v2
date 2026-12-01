# Docker stores a compacted copy of the profile in HostConfig.SecurityOpt.
def matches_debugger_profile($profile):
  (.SecurityOpt | length == 1)
  and ([.SecurityOpt[]? | select(startswith("seccomp=")) | ltrimstr("seccomp=") | try fromjson catch null] == $profile);
