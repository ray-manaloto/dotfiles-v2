# Host-equivalent development guest runtime (D46): the settings
# tasks/lib/guest-run-flags.sh launches with, checked on docker inspect output.
# Shared by container:up (HostConfig input), container:sync and the live doctor.

# Kernel filesystems bound into pc guests ([type, source, target, readonly]).
def kernel_fs_binds($is_pc):
  if $is_pc then
    [
      ["bind", "/sys/fs/bpf", "/sys/fs/bpf", false],
      ["bind", "/sys/kernel/btf", "/sys/kernel/btf", true],
      ["bind", "/sys/kernel/debug", "/sys/kernel/debug", false],
      ["bind", "/sys/kernel/tracing", "/sys/kernel/tracing", false]
    ]
  else [] end;

def matches_host_equivalent_runtime($is_pc):
  (.Privileged == true)
  and (.Init == true)
  # Docker records label=disable itself for every privileged container.
  and ((.SecurityOpt // []) - ["label=disable"] | sort) == ["apparmor=unconfined", "seccomp=unconfined"]
  and ((.CapAdd // []) == [] and (.CapDrop // []) == [])
  and (.PidMode == "host" and .IpcMode == "host" and .NetworkMode == "host" and .CgroupnsMode == "host")
  and ((.UsernsMode // "") == "")
  # Everything else stays at Docker's defaults: the guest keeps its own UTS
  # namespace and gets no read-only root, resource caps, sysctls or other runtime.
  and ((.UTSMode // "") == "" and (.ReadonlyRootfs // false) == false)
  and ((.PidsLimit // 0) <= 0 and (.Memory // 0) == 0 and (.NanoCpus // 0) == 0
    and (.CpusetCpus // "") == "" and (.CgroupParent // "") == "")
  and ((.Sysctls // {}) == {} and (.Tmpfs // {}) == {} and (.Runtime // "runc") == "runc")
  # -v binds land in Binds, not Mounts; none may reach /sys.
  and ((.Binds // []) | map(select(test(":/sys(/|:|$)"))) == [])
  and ((.Mounts // [])
    | map(select((.Target // "") | . == "/sys" or startswith("/sys/")))
    | map([.Type, .Source, .Target, (.ReadOnly // false)])
    | sort) == kernel_fs_binds($is_pc);

def matches_development_hostconfig($cuda; $is_pc):
  matches_host_equivalent_runtime($is_pc)
  and ((.Ulimits // []) | length == 4)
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

# Input is {HostConfig, Config:{Labels, Hostname}}; the CUDA choice is read from
# the image label and is only valid on pc. The guest's own hostname must resolve
# locally (guest-run-flags.sh adds <hostname>:127.0.1.1), or sudo stalls on DNS.
def matches_development_container($is_pc):
  (((.Config.Labels // {})["io.dotfiles-v2.cuda"] // "false") as $label
   | ($label == "false" or ($label == "true" and $is_pc))
     and (.HostConfig | matches_development_hostconfig($label == "true"; $is_pc)))
  and ((.Config.Hostname // "") as $h | $h != ""
    and ((.HostConfig.ExtraHosts // []) | index("\($h):127.0.1.1") != null));
