# Review rules for dotfiles-v2

This repo is shell, Python and TOML that runs agents, gates and guests unattended on several machines.
A defect here usually shows up as a gate that passes when it should fail, or a command that hangs or acts on the wrong target.

## What Important means here

Report a finding as Important when a supported trigger leads to one of these:

- a gate, guard, check or parser passes, or reports success, when it could not decide;
- an unattended command hangs or acts on the wrong target;
- a secret or a private path leaks.

Report it as Important even when the trigger is an uncommon input.

Report everything else as a nit. That includes doc wording, naming, structure, and test coverage that adds no failure scenario.

## Do not report

- Style, formatting, or anything `hk check` (ruff, shellcheck, tombi, typos, betterleaks) or the test suite would catch.
- Speculative defects with no input or state that reaches them.
- Behaviour the diff does not introduce, expose or worsen.

## Always check

- **Fails open:** a check that cannot read its input must fail and say what it could not read. Watch for a missing tool, an empty list, a malformed file, a timeout, or a non-zero exit swallowed by `|| true`, a pipe, or a bare `except`.
- **Unbounded waits:** every subprocess, network call, lock or stdin read in an unattended path needs a timeout. Any read from stdin must first check that stdin is a pipe or a file, or the hook or task can block forever on a terminal.
- **Allowlists, never denylists:** a gate that decides whether something is safe (auto-merge, a push guard, a permission check, the targets of a kill, delete or prune) must name what it accepts and reject the rest. A denylist of known-bad shapes is Important.
- **Path guards:** a guard over file paths or a diff must resolve symlinks and normalise `..`. It must also handle git pathspec magic (`:(exclude)`, `:!`, `:/`, globs) and renames before it compares paths. A guard over the literal text can be bypassed.
- **Scoped permissions:** a permission rule, allow entry or token scope grants the narrowest subcommand that the task needs. `command(gh)`, `Bash(gh *)` or a whole-tool allow, where a scoped rule would do, is Important.
- **State before a fallible step:** don't truncate, move, delete or mark something done before a step that can fail. Write to a temporary file, then rename it.
- **Identity by heuristic:** deciding ownership or the target from `pgrep -f`, a name match, the first word of argv, or a guessed path. A different process, tab, branch or file can match.
- **Environment differences:** the same code behaves differently on macOS, the `pc` host, Linux containers and the macOS VM. Look for BSD vs GNU flags, PATH narrowed before the program is resolved, `$HOME` or XDG paths, and a missing tool.
- **Leaks:** error or log text that interpolates tokens, URLs with credentials, or environment values. Committed text that names a `/Users/` home path or a private hostname.
