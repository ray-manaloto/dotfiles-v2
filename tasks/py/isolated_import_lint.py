"""Flag `python3 -I` invocations whose script cannot import its siblings (ledger prop-1d1e06e26a7a).

`python3 -I script.py` drops the script's directory from `sys.path`, so a script that does
`import sibling` raises ModuleNotFoundError. `python3 -I -m unittest test_x` fails the same way
because `-I` also drops the current directory. The repo runs `-I` everywhere, so the fix is an
explicit `sys.path.insert(0, str(Path(__file__).resolve().parent))` bootstrap before the import
(or a runpy wrapper), and `-m unittest discover -s <dir> -p 'test_*.py'` for tests.

What it scans (tracked files only): task files, mise/hk/workflow configs, hook manifests, docs
and the shebang line of every tracked `.py`. An invocation is `python[3] <flags with I> <script.py>`
or `... -m unittest|pytest`; shell line continuations and hk argv lists
(`"python3", "-I", "-B", "x.py"`) are joined first. A script path is resolved from the repo
root; `${VAR}/rest`, `~/rest` and `$VAR/rest` fall back to a unique tracked file ending in `rest`
(unresolvable or ambiguous paths, e.g. `"${helper}"` or `$(dirname "$0")/x.py`, are skipped: this gate does not see them).

Rules:
- `isolated-sibling-import`: the target script imports a top-level module that resolves only to a
  sibling file or package in the script's own directory (stdlib names are ignored) and no
  `sys.path` mutation precedes the import. An import guarded by `try/except ImportError` is
  optional and ignored. An installed package that a sibling shadows is not detected (kept
  deterministic across hosts).
- `isolated-unittest-cwd`: `-I ... -m unittest <name>` names a module/test, which needs the
  current directory on `sys.path`; use `-m unittest discover -s <dir> -p 'test_*.py'`.
- `isolated-pytest-cwd`: `-I ... -m pytest --pyargs ...` imports by module name through the
  current directory; pass file paths instead.

A bootstrap counts when it is a plain `sys.path.insert/append/extend(...)` statement (or `sys.path = ...`)
textually before the import in the same or an enclosing scope; aliases (`from sys import path`) and
a bootstrap placed after a function that imports are not credited: use `isolated-ok:` for those.

Allow a reviewed invocation with `isolated-ok: <reason>` on its line. Exits 1 on any violation.
With no arguments it scans the whole tracked tree from the repository root; `--root DIR FILE...`
scans explicit files (tests).
"""

from __future__ import annotations

import ast
import bisect
import functools
import re
import subprocess
import sys
from pathlib import Path

ALLOW = re.compile(r"isolated-ok:\s*\w")
SCAN_PREFIXES = (
    "mise.toml",
    "mise/",
    "hk.pkl",
    "tasks/",
    "docs/",
    ".github/",
    "unix/home/.config/mise/",
    "unix/home/.gemini/config/",
    "unix/home/.claude/",
    "unix/home/.codex/",
    "unix/home/.agents/",
)
SKIP_PREFIXES = ("tests/", ".planning/")
TEXT_SUFFIXES = {
    "",
    ".toml",
    ".pkl",
    ".yml",
    ".yaml",
    ".json",
    ".md",
    ".sh",
    ".zsh",
    ".bash",
    ".py",
}
# `.py` files are scanned only for their shebang, never for strings mentioning an invocation.
SEP = re.compile(r'\\\n|"\s*,\s*"|\\"')
PY = re.compile(r"""(?:^|(?<=[\s"'`(;|&=]))(?:\S*/)?python(?:3(?:\.\d+)?)?(?=[\s"'])""")
TOKEN = re.compile(r"""[ \t]+("[^"\n]*"|'[^'\n]*'|[^\s"';|&)<>`,]+)""")


def normalize(text: str) -> tuple[str, list[int], list[int]]:
    """Join continuations/argv lists to spaces; return text plus an offset map to original lines."""
    out: list[str] = []
    marks: list[int] = []  # normalized offset where a segment starts
    origs: list[int] = []  # original offset of that segment start
    pos = 0
    n = 0
    for m in SEP.finditer(text):
        seg = text[pos : m.start()]
        join = '"' if m.group() == '\\"' else " "
        marks.append(n)
        origs.append(pos)
        out.append(seg + join)
        n += len(seg) + 1
        pos = m.end()
    marks.append(n)
    origs.append(pos)
    out.append(text[pos:])
    return "".join(out), marks, origs


def orig_offset(marks: list[int], origs: list[int], off: int) -> int:
    i = bisect.bisect_right(marks, off) - 1
    return origs[i] + (off - marks[i])


def unquote(tok: str) -> str:
    return tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in "\"'" else tok


def parse_invocation(
    norm: str, end: int, shebang: bool = False
) -> tuple[str, list[str]] | None:
    """After `python`: return ('script', [path]) | ('module', [mod, args...]) for an `-I` call."""
    pos = end
    isolated = False
    while True:
        m = TOKEN.match(norm, pos)
        if m is None:
            # A shebang names no script: the interpreter runs the file itself.
            return ("script", [""]) if shebang and isolated else None
        tok = unquote(m.group(1))
        pos = m.end()
        cluster = tok[1:] if tok.startswith("-") and not tok.startswith("--") else ""
        if cluster.endswith("m"):
            isolated = isolated or "I" in cluster
            tok = "-m"
        elif cluster.endswith("c") and tok not in ("-c",):
            isolated = isolated or "I" in cluster
            tok = "-c"
        if tok == "-m":
            args: list[str] = []
            while True:
                m = TOKEN.match(norm, pos)
                if m is None:
                    break
                args.append(unquote(m.group(1)))
                pos = m.end()
            return ("module", args) if isolated and args else None
        if tok in ("-c", "-"):
            return None
        if tok in ("-W", "-X", "--check-hash-based-pycs"):
            m = TOKEN.match(norm, pos)
            pos = m.end() if m else pos
            continue
        if tok.startswith("-") and not tok.startswith("--"):
            isolated = isolated or "I" in tok[1:]
            continue
        if tok.startswith("-"):
            continue
        return ("script", [tok]) if isolated and tok.endswith(".py") else None


class Tree:
    def __init__(self, root: Path, files: list[str]) -> None:
        self.root = root
        self.files = files
        self.fileset = set(files)

    def resolve(self, token: str) -> str | None:
        """Repo-relative path of the script a token names, or None when unresolvable."""
        token = token.strip()
        if not token.endswith(".py"):
            return None
        for prefix in ("./",):
            if token.startswith(prefix):
                token = token[len(prefix) :]
        if token in self.fileset:
            return token
        rest = None
        m = re.match(r"^(?:~|\$\{?\w+(?::[?+=-][^}]*)?\}?)/(.+)$", token)
        if m:
            rest = m.group(1)
        elif token.startswith("/"):
            return None
        if rest is None:
            return None
        if "$" in rest:
            return None
        cands = [f for f in self.files if f == rest or f.endswith("/" + rest)]
        return cands[0] if len(cands) == 1 else None


def sibling_names(root: Path, script: str) -> set[str]:
    d = (root / script).parent
    names = set()
    for p in d.iterdir():
        if p.name == Path(script).name:
            continue
        if p.is_file() and p.suffix == ".py":
            names.add(p.stem)
        elif p.is_dir() and not p.name.startswith((".", "__")) and any(p.glob("*.py")):
            names.add(p.name)
    return names


def is_path_mutation(node: ast.AST) -> bool:
    """A statement that edits sys.path (insert/append/extend/+=/assignment)."""

    def is_sys_path(e: ast.AST) -> bool:
        return (
            isinstance(e, ast.Attribute)
            and e.attr == "path"
            and isinstance(e.value, ast.Name)
            and e.value.id == "sys"
        )

    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        return node.func.attr in {"insert", "append", "extend"} and is_sys_path(
            node.func.value
        )
    if isinstance(node, ast.AugAssign):
        return is_sys_path(node.target)
    if isinstance(node, ast.Assign):
        return any(
            is_sys_path(t) or (isinstance(t, ast.Subscript) and is_sys_path(t.value))
            for t in node.targets
        )
    return False


def optional_import_lines(tree: ast.AST) -> set[int]:
    """Line numbers of imports inside a `try` whose handler catches ImportError."""
    lines: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        caught = {
            n.id
            for h in node.handlers
            for n in ast.walk(h.type if h.type is not None else ast.Constant(None))
            if isinstance(n, ast.Name)
        }
        bare = any(h.type is None for h in node.handlers)
        if bare or caught & {"ImportError", "ModuleNotFoundError", "Exception"}:
            for stmt in node.body:
                for n in ast.walk(stmt):
                    if isinstance(n, (ast.Import, ast.ImportFrom)):
                        lines.add(n.lineno)
    return lines


def flatten(body: list[ast.stmt]) -> list[ast.stmt]:
    """Statements of a scope that run when it runs: descend compound statements, not defs.

    `if TYPE_CHECKING:` and constant-false branches never execute and are dropped.
    """
    out: list[ast.stmt] = []
    for stmt in body:
        if isinstance(stmt, ast.If):
            test = stmt.test
            dead = (
                (isinstance(test, ast.Constant) and not test.value)
                or (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING")
                or (isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")
            )
            out += flatten(stmt.orelse if dead else stmt.body + stmt.orelse)
        elif isinstance(stmt, (ast.Try, ast.TryStar)):
            parts = stmt.body + stmt.orelse + stmt.finalbody
            for h in stmt.handlers:
                parts += h.body
            out += flatten(parts)
        elif isinstance(
            stmt, (ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While)
        ):
            more = [] if isinstance(stmt, (ast.With, ast.AsyncWith)) else stmt.orelse
            out += flatten(stmt.body + more)
        elif isinstance(stmt, ast.Match):
            for case in stmt.cases:
                out += flatten(case.body)
        else:
            out.append(stmt)
    return out


def scope_hits(
    body: list[ast.stmt],
    inherited: list[int],
    sibs: set[str],
    stdlib: set[str],
    optional: set[int],
) -> list[tuple[int, str]]:
    stmts = flatten(body)
    boots = inherited + [
        s.lineno
        for s in stmts
        if (isinstance(s, ast.Expr) and is_path_mutation(s.value))
        or (isinstance(s, (ast.AugAssign, ast.Assign)) and is_path_mutation(s))
    ]
    hits: list[tuple[int, str]] = []
    for stmt in stmts:
        names: list[str] = []
        if isinstance(stmt, ast.Import):
            names = [a.name.split(".")[0] for a in stmt.names]
        elif isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and stmt.module:
            names = [stmt.module.split(".")[0]]
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            hits += scope_hits(stmt.body, boots, sibs, stdlib, optional)
            continue
        for name in names:
            if name in stdlib or name not in sibs or stmt.lineno in optional:
                continue
            if any(b < stmt.lineno for b in boots):
                continue
            hits.append((stmt.lineno, name))
    return hits


# Many call sites name the same script, and files do not change during a run.
@functools.cache
def unbootstrapped_sibling_imports(
    root: Path, script: str
) -> tuple[tuple[int, str], ...]:
    path = root / script
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=script)
    except (OSError, SyntaxError, UnicodeDecodeError):
        return ()
    stdlib = set(sys.stdlib_module_names)
    sibs = sibling_names(root, script)
    return tuple(
        sorted(
            set(scope_hits(tree.body, [], sibs, stdlib, optional_import_lines(tree)))
        )
    )


def scan_file(tree: Tree, rel: str, text: str) -> list[str]:
    problems: list[str] = []
    seen: set[tuple[int, str]] = set()
    lines = text.splitlines()

    def report(line: int, rule: str, msg: str) -> None:
        if (line, rule + msg) in seen:
            return
        seen.add((line, rule + msg))
        if 0 < line <= len(lines) and ALLOW.search(lines[line - 1]):
            return
        problems.append(f"{rel}:{line}: {rule}: {msg}")

    # The shebang of any script is an invocation of the file itself; strings in a .py body are not.
    first = text.split("\n", 1)[0]
    scan_texts = [(first, True)] if first.startswith("#!") else []
    if not rel.endswith(".py"):
        scan_texts.append((text, False))
    for body, is_shebang in scan_texts:
        norm, marks, origs = normalize(body)
        for m in PY.finditer(norm):
            inv = parse_invocation(norm, m.end(), is_shebang)
            if inv is None:
                continue
            line = body.count("\n", 0, orig_offset(marks, origs, m.start())) + 1
            kind, args = inv
            if kind == "module":
                mod, rest = args[0], args[1:]
                if mod == "unittest":
                    names = [a for a in rest if not a.startswith("-")]
                    # Skip option values (`-p 'test_*.py'`, `-s dir`, `-t dir`) after `discover`.
                    if names and names[0] != "discover":
                        report(
                            line,
                            "isolated-unittest-cwd",
                            f"`-I -m unittest {names[0]}` needs the cwd on sys.path; use `-m unittest discover -s <dir> -p 'test_*.py'`",
                        )
                elif mod == "pytest" and "--pyargs" in rest:
                    report(
                        line,
                        "isolated-pytest-cwd",
                        "`-I -m pytest --pyargs` imports by module name through the cwd; pass file paths",
                    )
                continue
            script = rel if is_shebang else tree.resolve(args[0])
            if script is None or not (tree.root / script).is_file():
                continue
            for lineno, name in unbootstrapped_sibling_imports(tree.root, script):
                report(
                    line,
                    "isolated-sibling-import",
                    f"{script}:{lineno} imports sibling `{name}` but `-I` drops the script dir from sys.path; "
                    "add `sys.path.insert(0, str(Path(__file__).resolve().parent))` before it",
                )
    return problems


def tracked_files(root: Path) -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=True
    ).stdout.decode("utf-8", "surrogateescape")
    return [f for f in out.split("\0") if f]


def wanted(rel: str) -> bool:
    if rel.startswith(SKIP_PREFIXES) or not rel.startswith(SCAN_PREFIXES):
        return False
    return Path(rel).suffix in TEXT_SUFFIXES


def main(argv: list[str]) -> int:
    root: Path | None = None
    args = list(argv)
    if args[:1] == ["--root"] and len(args) >= 2:
        root = Path(args[1]).resolve()
        args = args[2:]
    if root is None:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
        )
        root = Path(top.stdout.strip())
        files = tracked_files(root)
        scan = [f for f in files if wanted(f)]
    else:
        scan = [str(Path(a)) for a in args]
        files = sorted(
            str(p.relative_to(root))
            for p in root.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(root).parts
        )
    tree = Tree(root, files)
    problems: list[str] = []
    for rel in scan:
        try:
            text = (root / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as err:
            if args:
                problems.append(
                    f"{rel}:1: isolated-unreadable: {err.__class__.__name__}"
                )
            continue
        problems += scan_file(tree, rel, text)
    for p in problems:
        sys.stderr.write(p + "\n")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
