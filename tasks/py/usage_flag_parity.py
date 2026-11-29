"""Flag mise file tasks whose #USAGE flags drift from the cyclopts CLI they wrap.

In PR #234, `api_ledger/cli.py` `run` gained `--group`, but the `tasks/api/run` wrapper
declared no `#USAGE flag "--group ..."` and never forwarded it. Every unit test called the CLI
directly and passed, while the option could not be reached through `mise run api:run`.

Scope (deliberately narrow, to stay precise): a task that invokes a repo cyclopts CLI by
`"${ledger_cli[@]}"` (api_ledger, via `api_ledger/task-env.sh`) or by the inline
`from <pkg>.cli import main` launcher, where `<pkg>/cli.py` lives in
`unix/home/.config/mise/lib/`. The CLI's options come from that file's
`@app.command(name="<sub>")` functions, read with `ast` (never imported): each keyword-only
parameter is `--<name-with-hyphens>`, or the name an `Annotated[..., Parameter(name="--x")]`
(directly or through a module-level alias such as `JsonFlag`) gives it.

* Facade (`<cli> "${args[@]}"`, with `args=(<sub> ...)` naming a command): every option of
  `<sub>` must appear in the task's shell code (forwarded from a `#USAGE` flag or passed
  literally, such as `--caps`), and every `#USAGE` flag that names an option must be forwarded.
* Fixed call (`<cli> <sub> --x ...`): every literal `--x` up to ` -- ` must be an option of `<sub>`.

Tasks whose subcommand is not a literal word (a default command, a computed `args`) are not
checked. Allow an option on purpose with `usage-parity-ok: --<option> <reason>` anywhere in the
task, or in the package's `cli.py` or `task-env.sh` to cover every task that wraps it; the reason
is required.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "unix/home/.config/mise/lib"
RULE = "usage-flag-parity"
ALLOW = re.compile(r"usage-parity-ok:\s*(--[A-Za-z0-9][\w-]*)\s+\w")
USAGE_FLAG = re.compile(r'^#USAGE\s+flag\s+"(?:-\w\s+)?(--[A-Za-z0-9][\w-]*)')
LAUNCH = re.compile(
    r'"\$\{ledger_cli\[@\]\}"|from\s+([a-z_][a-z0-9_]*)\.cli\s+import\s+main[^\n]*?\$\{lib_dir\}"'
)
ARGS_START = re.compile(r"(?<![\w+])args=\(\s*([a-z][\w-]*)")
OPTION = re.compile(r"(?<![\w-])--([A-Za-z0-9][\w-]*)")


def code_part(line: str) -> str:
    """Drop a trailing comment (a `#` at line start or after whitespace)."""
    if line.lstrip().startswith("#"):
        return ""
    m = re.search(r"\s#", line)
    return line[: m.start()] if m else line


def _ident(node: ast.expr) -> str:
    return getattr(node, "attr", getattr(node, "id", ""))


def _kw(call: ast.Call, name: str) -> object:
    for kw in call.keywords:
        if kw.arg == name and isinstance(kw.value, ast.Constant):
            return kw.value.value
    return None


def option_spec(node: ast.expr | None, aliases: dict[str, tuple]) -> tuple | None:
    """(name or None, is_bool, has_negative) from an annotation, directly or via a module alias."""
    if node is None:
        return None
    if isinstance(node, ast.Name):
        if node.id in aliases:
            return aliases[node.id]
        return (None, node.id == "bool", True)
    if not (isinstance(node, ast.Subscript) and _ident(node.value) == "Annotated"):
        return None
    elts = node.slice.elts if isinstance(node.slice, ast.Tuple) else []
    if not elts:
        return None
    is_bool = isinstance(elts[0], ast.Name) and elts[0].id == "bool"
    for meta in elts[1:]:
        if isinstance(meta, ast.Call) and _ident(meta.func) == "Parameter":
            name = _kw(meta, "name")
            return (
                name if isinstance(name, str) else None,
                is_bool,
                _kw(meta, "negative") != "",
            )
    return (None, is_bool, True)


def option_names(arg: ast.arg, aliases: dict[str, tuple]) -> frozenset[str]:
    """Every spelling that sets this keyword parameter: `--x`, plus `--no-x` for a bool flag."""
    name, is_bool, negative = option_spec(arg.annotation, aliases) or (
        None,
        False,
        True,
    )
    name = name or "--" + arg.arg.replace("_", "-")
    names = {name}
    if is_bool and negative:
        names.add("--no-" + name.removeprefix("--"))
    return frozenset(names)


def cli_commands(pkg: str, lib: Path = LIB) -> dict[str, list[frozenset[str]]] | None:
    """{subcommand: [spellings of each option]} for `<lib>/<pkg>/cli.py`, or None if absent."""
    path = lib / pkg / "cli.py"
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except OSError, SyntaxError:
        return None
    aliases: dict[str, tuple] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            spec = option_spec(node.value, {})
            if spec and spec[0]:
                aliases[node.targets[0].id] = spec
    commands: dict[str, list[frozenset[str]]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        for deco in node.decorator_list:
            if not (
                isinstance(deco, ast.Call)
                and getattr(deco.func, "attr", "") == "command"
            ):
                continue
            sub = next(
                (
                    kw.value.value
                    for kw in deco.keywords
                    if kw.arg == "name" and isinstance(kw.value, ast.Constant)
                ),
                node.name.removesuffix("_cmd").replace("_", "-"),
            )
            commands[str(sub)] = [
                option_names(arg, aliases) for arg in node.args.kwonlyargs
            ]
    return commands


def statement_after(code: str, start: int) -> str:
    """The rest of the statement from `start`, joining backslash-continued lines."""
    out = []
    for line in code[start:].split("\n"):
        out.append(line)
        if not line.rstrip().endswith("\\"):
            break
    return " ".join(out)


def package_allowed(pkg: str, lib: Path) -> set[str]:
    """Markers in `<pkg>/cli.py` or its shared wrapper env `<pkg>/task-env.sh` cover every task."""
    allowed: set[str] = set()
    for name in ("cli.py", "task-env.sh"):
        try:
            text = (lib / pkg / name).read_text(encoding="utf-8")
        except OSError:
            continue
        allowed |= {m.group(1) for m in ALLOW.finditer(text)}
    return allowed


def scan_text(text: str, lib: Path = LIB) -> list[tuple[int, str]]:
    """Return (line, message) for each drift between the task's flags and its CLI's options."""
    lines = text.splitlines()
    code = "\n".join(code_part(line) for line in lines)
    declared = {
        m.group(1): i + 1
        for i, line in enumerate(lines)
        if (m := USAGE_FLAG.match(line))
    }
    used = {"--" + m.group(1) for m in OPTION.finditer(code)}
    hits: set[tuple[int, str]] = set()
    for launch in LAUNCH.finditer(code):
        pkg = launch.group(1) or "api_ledger"
        commands = cli_commands(pkg, lib)
        if not commands:
            continue
        allowed = {m.group(1) for m in ALLOW.finditer(text)} | package_allowed(pkg, lib)
        line_no = code.count("\n", 0, launch.start()) + 1
        rest = statement_after(code, launch.end()).split(" -- ")[0]
        words = rest.split()
        first = words[0] if words else ""
        if first.lstrip('"').startswith("${args[@]"):
            subs = [
                m.group(1) for m in ARGS_START.finditer(code) if m.group(1) in commands
            ]
            for sub in dict.fromkeys(subs):
                for names in commands[sub]:
                    if not names & (used | allowed):
                        option = min(names, key=len)
                        hits.add(
                            (
                                line_no,
                                f"{pkg} `{sub}` option {option} is unreachable: no #USAGE flag forwards it",
                            )
                        )
                    for option in names & declared.keys():
                        if option not in used and option not in allowed:
                            hits.add(
                                (
                                    declared[option],
                                    f"#USAGE flag {option} is declared but never forwarded to `{sub}`",
                                )
                            )
        elif first in commands:
            known = set().union(*commands[first]) if commands[first] else set()
            for m in OPTION.finditer(rest):
                option = "--" + m.group(1)
                if option not in known and option not in allowed:
                    hits.add((line_no, f"{pkg} `{first}` has no option {option}"))
    first_line: dict[str, int] = {}
    for line_no, message in sorted(hits):
        first_line.setdefault(
            message, line_no
        )  # one report per drift, at its first launch
    return sorted((line_no, message) for message, line_no in first_line.items())


def read_text(path: Path) -> str | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data:
        return None  # binary
    return data.decode("utf-8", errors="replace")


def main(argv: list[str]) -> int:
    bad = 0
    for arg in argv:
        path = Path(arg)
        text = read_text(path)
        if text is None or not text.startswith("#!"):
            continue
        for line_no, message in scan_text(text):
            bad += 1
            sys.stderr.write(
                f"{path}:{line_no}: {RULE}: {message}\n"
                "  declare and forward the flag, or add `usage-parity-ok: --<option> <reason>`\n"
            )
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
