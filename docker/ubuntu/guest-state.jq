# Per-guest host-backed state for project guests (docker/ubuntu/guest-state.json), keyed by guest name.
# Input: guest-state.json. Args: --arg guest <name> ("" validates only), --arg home <Docker host $HOME>,
# --argjson ports <that guest's guest-ports.json entry, or null>.
# Output for a guest: {binds: [[src, dst, rw]], env: {NAME: value}, mkdirs: [host dirs], tools: [...], daemons: [...]};
# a guest with no entry gets empty lists, so its launch flags stay exactly as before.
# The host home is a private path: it is resolved at run time and never written to the repository.
def guest_state_dir: "/home/dev/.local/state/guest-state";
def guest_etc_dir: "/etc/dotfiles-v2-guest";
def rel: type == "string" and test("\\A[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*\\z") and (split("/") | all(. != ".." and . != "."));
def envname: test("\\A[A-Z_][A-Z0-9_]*\\z");
def abs: type == "string" and test("\\A/[A-Za-z0-9._/-]+\\z") and (split("/") | all(. != ".."));
def strmap(f): type == "object" and (to_entries | all(.key | envname) and all(.[]; .value | f));
# The env names render() sets itself: no declared env, state or guest-ports.json tcp name may reuse one.
def renderer_owned: . == "MISE_IGNORED_CONFIG_PATHS" or startswith("DOTFILES_GUEST_");
def valid:
  type == "array"
  and all(.[];
    type == "object"
    and ((keys - ["daemons", "env", "guest", "home_binds", "state_dirs", "state_files", "tools"]) == [])
    and (.guest | type == "string" and test("\\Aproj-[a-z0-9][a-z0-9-]*\\z"))
    and ((.home_binds // []) | type == "array" and all(.[]; rel))
    and ((.state_dirs // {}) | strmap(rel))
    and ((.state_files // {}) | strmap(rel))
    and ((.env // {}) | strmap(type == "string" and (explode | all(. >= 32))))
    and ((.tools // []) | type == "array" and all(.[]; type == "string" and test("\\A[a-z]+:[@A-Za-z0-9._/-]+\\z")))
    and ((.daemons // []) | type == "array" and all(.[];
      (keys == ["config", "daemon", "dir"]) and (.config | abs) and (.dir | abs)
      and (.daemon | type == "string" and test("\\A[A-Za-z0-9._-]+\\z"))))
    # Names render into one env: no name twice, none of the names render() sets itself.
    and ([(.env // {}), (.state_dirs // {}), (.state_files // {})] | map(keys[]) as $names
      | ($names | length) == ($names | unique | length)
      and all($names[]; renderer_owned | not)))
  and ((map(.guest) | length) == (map(.guest) | unique | length));

def render($guest; $home; $ports):
  (map(select(.guest == $guest)) | first) as $e
  | if $e == null then {binds: [], env: {}, mkdirs: [], tools: [], daemons: []}
    else
      ($home + "/.local/state/dotfiles-v2/guests/" + $guest) as $host_root
      | (($ports // {}).tcp // {}) as $tcp
      | [($e.home_binds // [])[] | $home + "/" + .] as $binds
      | ([($e.state_dirs // {}), ($e.state_files // {})] | add) as $state
      | ([$tcp | keys[] | select(. as $k | (($state | has($k)) or (($e.env // {}) | has($k)) or ($k | renderer_owned)))]) as $clash
      | if ($clash | length) > 0 then error("guest-state: \($guest) reuses the guest-ports.json tcp name(s) \($clash | join(", ")), which env, state or guest-state.jq itself (MISE_IGNORED_CONFIG_PATHS, DOTFILES_GUEST_*) already sets") else . end
      | {
          binds: ([[$host_root + "/state", guest_state_dir, true], [$host_root + "/etc", guest_etc_dir, false]]
            + [$binds[] | [., ., true]]),
          env: (
            ($state | with_entries(.value = guest_state_dir + "/" + .value))
            + ($tcp | with_entries(.value |= tostring))
            + (($e.env // {}) | with_entries(.value |= (
                reduce ([scan("\\{([A-Z_][A-Z0-9_]*)\\}")[0]] | unique[]) as $p (.;
                  gsub("\\{" + $p + "\\}"; ($tcp[$p] // error("guest-state: \($guest) env uses {\($p)}, which guest-ports.json does not reserve")) | tostring)))))
            + {
                MISE_IGNORED_CONFIG_PATHS: ($binds | join(":")),
                DOTFILES_GUEST_NAME: $guest,
                DOTFILES_GUEST_BINDS: ($binds | join(":")),
                DOTFILES_GUEST_STATE_DIR: guest_state_dir,
                DOTFILES_GUEST_STATE_VARS: ($state | keys | join(" ")),
                DOTFILES_GUEST_TCP_VARS: ($tcp | keys | join(" ")),
                DOTFILES_GUEST_ENV_VARS: (($e.env // {}) | keys | join(" ")),
                DOTFILES_GUEST_TOOLS: (($e.tools // []) | join(" ")),
                DOTFILES_GUEST_DAEMONS: (($e.daemons // []) | map(.config + "|" + .dir + "|" + .daemon) | join(" "))
              }),
          mkdirs: ([$host_root + "/state", $host_root + "/etc"]
            + [($e.state_dirs // {})[] | $host_root + "/state/" + .]
            + [($e.state_files // {})[] | $host_root + "/state/" + (split("/") | .[:-1] | join("/"))]
            + $binds
            | map(rtrimstr("/")) | unique),
          tools: ($e.tools // []),
          daemons: ($e.daemons // [])
        }
    end;

if valid | not then error("invalid docker/ubuntu/guest-state.json")
elif $guest == "" then true
elif ($home | abs | not) then error("guest-state: the Docker host home must be an absolute path")
else render($guest; $home; $ARGS.named.ports)
end
