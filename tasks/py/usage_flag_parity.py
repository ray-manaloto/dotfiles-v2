"""Flag mise file tasks whose #USAGE flags drift from the cyclopts CLI they wrap.

In PR #234, `api_ledger/cli.py` `run` gained `--group`, but the `tasks/api/run` wrapper
declared no `#USAGE flag "--group ..."` and never forwarded it. Every unit test called the CLI
directly and passed, while the option could not be reached through `mise run api:run`.

Scope (deliberately narrow, to stay precise): a task that invokes a repo cyclopts CLI by
`"${ledger_cli[@]}"` (api_ledger, via `api_ledger/task-env.sh`), by the inline
`from <pkg>.cli import main` launcher, or by `<pkg>_exec` / `<pkg>_direct` from a sourced
`<pkg>/launch.sh`, where `<pkg>/cli.py` lives in `unix/home/.config/mise/lib/`.
The CLI's options come from that file's `@app.command` functions, read with `ast` (never
imported). An option is a keyword-only parameter, or a positional-or-keyword one
with a default or an explicit `--` name. Its name is
`--<name-with-hyphens>`, or what `Annotated[..., Parameter(name=...)]` gives it (directly or
through a module-level alias such as `JsonFlag`); a bool flag is also set by `--no-<name>`
unless `negative=""`.

* Facade (`<cli> "${args[@]}"`, with `args=(<sub> ...)` naming a command): every option of
  `<sub>` must be forwarded, that is, appear in an `*args=(...)` / `*args+=(...)` array or the
  launch statement (from a `#USAGE` flag or literally, such as `--caps`), and every `#USAGE` flag
  that names an option must be forwarded the same way.
* Fixed call (`<cli> <sub> --x ...`): every literal `--x` up to ` -- ` must be an option of `<sub>`.

Not checked: tasks whose subcommand is not a literal word (a default command, a computed `args`),
short-only `#USAGE` flags, and option strings built at run time. Allow an option on purpose with
`usage-parity-ok: --<option> <reason>` in the task, or in the package's shared wrapper env
`<pkg>/task-env.sh` to cover every task that sources it; the reason is required.

Runs under /usr/bin/python3 3.9 (py39-compat), like the other tasks/py lints.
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
    r"|(?<![^\s;&|])([a-z_][a-z0-9_]*)_(?:exec|direct)(?=\s)"
)
ARGS_START = re.compile(r"(?<![\w+])args=\(\s*([a-z][\w-]*)")
ARRAY = re.compile(r"(?<![\w])\w*args\+?=\(")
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
        if kw.arg == name:
            if isinstance(kw.value, ast.Constant):
                return kw.value.value
            if isinstance(kw.value, (ast.List, ast.Tuple)):
                return [e.value for e in kw.value.elts if isinstance(e, ast.Constant)]
    return None


def _long_names(value: object) -> list[str]:
    values = value if isinstance(value, list) else [value]
    return [v for v in values if isinstance(v, str) and v.startswith("--")]


def option_spec(node: ast.expr | None, aliases: dict[str, tuple]) -> tuple:
    """(explicit --names, is_bool, has_negative) from an annotation, directly or via an alias."""
    if isinstance(node, ast.Name):
        return aliases.get(node.id, ((), node.id == "bool", True))
    if not (isinstance(node, ast.Subscript) and _ident(node.value) == "Annotated"):
        return ((), False, True)
    elts = node.slice.elts if isinstance(node.slice, ast.Tuple) else []
    if not elts:
        return ((), False, True)
    is_bool = isinstance(elts[0], ast.Name) and elts[0].id == "bool"
    for meta in elts[1:]:
        if isinstance(meta, ast.Call) and _ident(meta.func) == "Parameter":
            return (
                tuple(_long_names(_kw(meta, "name"))),
                is_bool,
                _kw(meta, "negative") != "",
            )
    return ((), is_bool, True)


def option_names(arg: ast.arg, aliases: dict[str, tuple]) -> frozenset[str]:
    """Every spelling that sets this parameter: its --names, plus `--no-x` for a bool flag."""
    explicit, is_bool, negative = option_spec(arg.annotation, aliases)
    names = set(explicit) or {"--" + arg.arg.strip("_").replace("_", "-")}
    if is_bool and negative:
        names |= {"--no-" + name[2:] for name in names}
    return frozenset(names)


def command_name(deco: ast.expr, func: ast.FunctionDef) -> str | None:
    """The subcommand an `@app.command` decorator registers, or None if it is not one."""
    default = func.name.strip("_").replace("_", "-")
    if isinstance(deco, ast.Attribute) and deco.attr == "command":
        return default
    if not (isinstance(deco, ast.Call) and _ident(deco.func) == "command"):
        return None
    name = _kw(deco, "name")
    if name is None and deco.args and isinstance(deco.args[0], ast.Constant):
        name = deco.args[0].value
    if isinstance(name, list):
        name = name[0] if name else None
    return name if isinstance(name, str) else default


def cli_commands(pkg: str, lib: Path = LIB) -> dict[str, list[frozenset[str]]] | None:
    """{subcommand: [spellings of each option]} for `<lib>/<pkg>/cli.py`, or None if absent."""
    try:
        tree = ast.parse((lib / pkg / "cli.py").read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return None
    aliases: dict[str, tuple] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            spec = option_spec(node.value, {})
            if spec[0]:
                aliases[node.targets[0].id] = spec
    commands: dict[str, list[frozenset[str]]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        for deco in node.decorator_list:
            sub = command_name(deco, node)
            if sub is None:
                continue
            params = node.args
            # Positional-or-keyword parameters with a default (or an explicit --name) are options too.
            with_default = params.args[len(params.args) - len(params.defaults) :]
            options = [option_names(arg, aliases) for arg in params.kwonlyargs]
            for arg in params.args:
                names = option_names(arg, aliases)
                if arg in with_default or option_spec(arg.annotation, aliases)[0]:
                    options.append(names)
            commands[sub] = options
    return commands


def statement_after(code: str, start: int) -> str:
    """The rest of the statement from `start`, joining backslash-continued lines."""
    out = []
    for line in code[start:].split("\n"):
        out.append(line)
        if not line.rstrip().endswith("\\"):
            break
    return " ".join(out)


def array_body(code: str, start: int) -> str:
    """Text of a bash array literal opening just before `start`, up to its closing `)`."""
    depth, quote, i = 1, "", start
    while i < len(code) and depth:
        ch = code[i]
        if quote:
            if ch == quote:
                quote = ""
            elif ch == "\\" and quote == '"':
                i += 1
        elif ch in "\"'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        i += 1
    return code[start : i - 1]


def package_allowed(pkg: str, lib: Path) -> set[str]:
    """Markers in the shared wrapper env `<pkg>/task-env.sh` cover every task that sources it."""
    try:
        text = (lib / pkg / "task-env.sh").read_text(encoding="utf-8")
    except OSError:
        return set()
    return {m.group(1) for m in ALLOW.finditer(text)}


def scan_text(text: str, lib: Path = LIB) -> list[tuple[int, str]]:
    """Return (line, message) for each drift between the task's flags and its CLI's options."""
    lines = text.splitlines()
    code = "\n".join(code_part(line) for line in lines)
    declared = {}
    for i, line in enumerate(lines):
        m = USAGE_FLAG.match(line)
        if m:
            declared[m.group(1)] = i + 1
    launches = list(LAUNCH.finditer(code))
    # Only text that can reach the CLI counts as forwarding: argument arrays and launch statements.
    forwarding = [array_body(code, m.end()) for m in ARRAY.finditer(code)]
    forwarding += [statement_after(code, m.end()) for m in launches]
    used = {"--" + m.group(1) for part in forwarding for m in OPTION.finditer(part)}
    hits = set()
    for launch in launches:
        pkg = launch.group(1) or launch.group(2) or "api_ledger"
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
            known = set().union(*commands[first])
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
