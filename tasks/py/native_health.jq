# Filters for unix/home/.config/mise/assets/native-health.json. A verdict returns a list of findings; [] is good.
# A finding is a name and a status, never a value: tool messages can hold private paths or credentials.
# $declared is [reviewer-plugins.json]. Text output arrives as one string.

def when(condition; finding): if condition then [finding] else [] end;

# claude doctor exits 0 with an invalid settings file, so only its words count.
def claude_doctor:
  when(contains("Claude Code doctor") and contains("Running: ") | not; "unrecognised-output")
  + when(contains("Invalid settings"); "invalid-settings")
  + when(contains("No installation issues found") | not; "installation-issues");

def claude_marketplaces:
  . as $rows
  | [$declared[0].claude.marketplaces | keys[] as $n
    | {name: $n, path: ([$rows[] | select(.name == $n) | .installLocation][0])}];

def skill_file: (if (.file | type) == "string" then .file else "?" end) | split("/")[-2:] | join("/");

# Findings sit in .manifest, in .contents[] (one entry per skill) and in .directory.findings.
def claude_result_object:
  (type == "object")
  and (if has("file") and .file != null then (.file | type) == "string" else true end)
  and ((.errors | type) == "array")
  and ([.errors[] | type == "object"] | all)
  and (if has("warnings") and .warnings != null then
      ((.warnings | type) == "array") and ([.warnings[] | type == "object"] | all)
    else true end);

def claude_report($allow_null_manifest; $own_warnings):
  if (type != "object")
    or ((.success | type) != "boolean")
    or (has("manifest") | not)
    or (if .manifest == null then ($allow_null_manifest | not) else (.manifest | claude_result_object | not) end)
    or ((.contents | type) != "array")
    or ([.contents[] | claude_result_object] | all | not)
    or (if has("advice") and .advice != null then (.advice | type) != "array" else false end)
    or (if has("directory") and .directory != null then
        (.directory | type) != "object"
        or (.directory.findings | type) != "array"
        or ([.directory.findings[] | (type == "object") and (.severity | IN("error", "warning", "note", "info"))] | all | not)
      else false end)
  then ["unrecognised-output"]
  else
    [.manifest.errors[]?, (.contents[] | skill_file as $file | .errors[] | .path = "\($file): \(.path // "file")")] as $errors
    | [.directory.findings[]?] as $directory
    | [$directory[] | select(.blocking == true or .severity == "error")] as $blocking
    | [$errors[] | "\(.path // "file")=" + (if ((.message | type) == "string" and (.message | test("is reserved|reads as one of Anthropic's own"))) then "reserved-name" else "error" end)]
      + [$blocking[] | "\(.code // .title // "directory")=error"]
      + when(.success == false and ([$errors[], $directory[], ((.manifest, .contents[]) | objects | .warnings[]?), .advice[]?] | length) == 0; "unexplained-failure")
      + (if $own_warnings then [.contents[] | skill_file as $file | .warnings[]? | "\($file): \(.path // "file")=warning"] else [] end)
  end;

def claude_validate: claude_report(false; false);

# Our own skills: broken frontmatter is only a warning to Claude, but the skill is then unusable.
def claude_skills: claude_report(true; true);

# A capped rollout scan is only incomplete; a scan that counted a mismatch is a real one.
def codex_scan_capped:
  .value.details as $d
  | .key == "state.rollout_db_parity" and .value.status == "warning"
    and ($d | type) == "object" and $d["rollout DB scan cap reached"] == "true"
    and ([$d | to_entries[] | select(.key | test("mismatch|missing|duplicate|malformed")) | .value
      | select(. != "0" and . != "skipped (scan cap reached)")] | length) == 0;

# approval and sandbox: the values that config-common.toml sets (never, danger-full-access).
def codex_doctor:
  when(.schemaVersion != 1; "schemaVersion")
  + when(.overallStatus | IN("ok", "warning", "fail") | not; "overallStatus")
  + (if (.checks | type) != "object" or .checks == {} then ["checks"] else
      [.checks | to_entries[] | select(.value.status != "ok" or .value.id != .key)
        | "\(.value.category)/\(.key)=\(.value.status)" + (if codex_scan_capped then "(scan-capped)" else "" end)]
      + when(.overallStatus == "fail" and ([.checks[] | select(.status == "fail")] == []); "unexplained-failure")
      + when(.checks["sandbox.helpers"].details["approval policy"] != "Never"; "approval-policy")
      + when(.checks["sandbox.helpers"].details["filesystem sandbox"] != "unrestricted"; "filesystem-sandbox")
    end);

def agy_plugins:
  . as $rows
  | [$declared[0].agy.plugins | keys[] as $n
    | {name: $n, path: ([$rows[] | select(.name == $n and .enabled != false) | .path][0])}];

def agy_validate:
  if (.findings | type) != "array" or ((.name | type) != "string" and (any(.findings[]; .severity == "error") | not))
  then ["unrecognised-output"]
  else [.findings[] | select(.severity | IN("warning", "note") | not) | "\(.file // "plugin")=\(.severity)"] end;

# `agy plugin import claude` replaces a declared plugin with Claude's one of the same name.
# `skills` is our own repo, which agy itself lists as claude-code.
def agy_source:
  if (any(.[]; .source == "antigravity") | not) then ["unrecognised-output"]
  else [.[] | select(.source == "claude-code" and .name != "skills")
    | select(.name as $n | $declared[0].agy.plugins | has($n)) | "\(.name)=from-claude-code"] end;

# Never return the address from stdout: only judge whether agy reported a sign-in.
def agy_login:
  when(test("(?m)^Signed in as [^[:space:]]+( \\([^)]+\\))?\\.?$") | not; "unrecognised-output");

# With exit code 0, OpenCode leaves out a config file it cannot parse and shows one with wrong types as empty.
def opencode_config:
  [.[] | select(.type == "document" and (.path // "" | endswith("/opencode/opencode.json")))] as $managed
  | when($managed == []; "no-config-document") + when(any($managed[]; (.info // {}) == {}); "config-ignored");

def apm_doctor:
  when(test("(?m)^\\| network +\\| \\[") | not; "unrecognised-output")
  + [splits("\n") | select(test("^\\| [a-z]")) | capture("^\\| (?<name>[^|]*[^| ]) *\\| *(?<status>[^| ]+)")
    | select(.status | IN("[+]", "[i]", "Status") | not) | "\(.name)=\(.status)"];

# Only the OpenCode result: dcg does not recognise our wrappers for the other harnesses.
def dcg_opencode:
  ([.checks[] | select(.id == "opencode_plugin") | .status][0]) as $status
  | when($status != "ok"; "opencode_plugin=\($status)");

def aube_doctor:
  if (.errors | type) != "array" then ["unrecognised-output"] else when(.errors != []; "errors=\(.errors | length)") end;

def mbx_doctor:
  if (.checks | type) != "array" or .checks == [] then ["unrecognised-output"]
  else [.checks[] | select(.severity | IN("pass", "warn") | not) | "\(.name)=\(.severity)"] end;

def tailscale_status:
  when(.BackendState != "Running"; "BackendState=\(.BackendState)")
  + when(.Health != [] and .Health != null; "Health=\(.Health | length)");

def hermes_config:
  when(test("Config version: [0-9]+ ✓") | not; "config-version");
