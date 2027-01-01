"""Sanctioned ref publishing for agents: `proof:publish` and `release:tag` (D93).

Agents never run `git push` (the managed Claude permissions deny it). Two narrow tasks replace the cases where
an agent legitimately needs a ref on origin:

- `publish`: push the committed HEAD of one worktree to a throwaway `*-proof` branch. Hooks stay on (plain
  `git push`, no HK=0, no --no-verify), the push is never forced, and main, master, the default branch, `wt/*`
  and protected branches are refused.
- `tag`: create an annotated tag in a repository named in release-tag-allowlist.json, after proving the commit
  is on that repository's default branch. The tag is created through the API with a short-lived App token minted
  by fnox for the allowlisted lease; the token is passed through the environment, never in argv.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import pwd
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[2]
ALLOWLIST = REPO_ROOT / "unix/home/.config/mise/assets/release-tag-allowlist.json"
FNOX_CONFIG_DIR_REL = ".config/fnox"
FNOX_AGENTS_REL = f"{FNOX_CONFIG_DIR_REL}/agents.toml"

PROOF_BRANCH = re.compile(r"[a-z0-9][a-z0-9._-]*(/[a-z0-9][a-z0-9._-]*)*-proof")
REMOTE_URL = re.compile(
    r"(?:git@github\.com:|https://github\.com/|ssh://git@github\.com/)(ray-manaloto/[A-Za-z0-9._-]+?)(?:\.git)?/?"
)
SHA = re.compile(r"[0-9a-f]{40}")
GITHUB_HOST = "github.com"
# Repo-scoped (local, worktree, command) keys that could redirect the push credential or turn the hooks off.
# `remote.origin.url` is not here: every clone sets it locally, so publish validates its value instead
# (`_check_origin_urls`). `hook.` covers `hook.<name>.enabled=false` and a repo-scoped replacement hook.
SCOPED_CONFIG = re.compile(
    r"^(credential\.|core\.sshcommand$|core\.hookspath$|http\.|https\.|url\.|include\.|includeif\.|hook\.|"
    r"remote\.origin\.(proxy|pushurl|receivepack)$)"
)
# The credential-bearing subprocess environment is built from scratch: only these names pass through, so no
# loader (LD_*, DYLD_*), interpreter (PYTHON*, NODE_OPTIONS, NODE_PATH, PERL5*, RUBY*), shell (BASH_ENV, ENV),
# askpass (GIT_ASKPASS, SSH_ASKPASS) or GH_* variable inherited from the caller ever reaches fnox, gh or git.
ENV_ALLOW = frozenset(
    {
        "USER",
        "LOGNAME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "LC_MESSAGES",
        "TERM",
        "TZ",
        "TMPDIR",
        "SSH_AUTH_SOCK",
        "PATH",
        "MISE_YES",
    }
)
# Env 2-4 guests reach github.com through the local Tailscale proxy. gh (Go) and fnox (Rust) read only the
# standard proxy variables, so those pass through, but every proxy URL must be loopback (a remote proxy would
# see the credential's traffic). No Node child runs here, so NODE_* variables are never passed.
PROXY_URL_VARS = ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")
PROXY_PASSTHROUGH = frozenset({"NO_PROXY", "no_proxy"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

Runner = Callable[..., subprocess.CompletedProcess]


class Refused(Exception):
    """A request the task will not perform; the message names the rule and the fix."""


def _run(
    cmd: Sequence[str], *, env: dict[str, str] | None = None, check: bool = True, **kw
) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        check=False,
        env=env,
        stdin=subprocess.DEVNULL,
        **kw,
    )
    if check and proc.returncode != 0:
        raise Refused(
            f"`{' '.join(cmd[:4])} ...` failed ({proc.returncode}): {proc.stderr.strip()[:300]}"
        )
    return proc


def validate_proof_branch(branch: str, default_branch: str) -> None:
    if branch in {"main", "master", default_branch}:
        raise Refused(
            f"{branch!r} is a default branch; proof:publish only writes throwaway *-proof branches"
        )
    if (
        branch.startswith(("wt/", "refs/"))
        or ".." in branch
        or branch.endswith(".lock")
    ):
        raise Refused(
            f"{branch!r} is a wt/* or reserved ref; ship work branches with `~/.local/bin/dotfiles-sanctioned pr:ship`"
        )
    if not PROOF_BRANCH.fullmatch(branch):
        raise Refused(
            f"{branch!r} must match {PROOF_BRANCH.pattern} (lowercase, ending in -proof)"
        )


def repository_of(remote_url: str) -> str:
    match = REMOTE_URL.fullmatch(remote_url.strip())
    if not match:
        raise Refused(
            "origin is not a github.com/ray-manaloto repository; proof:publish pushes only there"
        )
    return match.group(1)


def _loopback_proxy(name: str, value: str) -> None:
    """Refuse a proxy URL that does not point at this machine."""
    # WHATWG parsers (Node) read `\` like `/`, so a value that urlsplit and Node would split differently is refused.
    if any(ch in value for ch in "\\@") or any(
        ch.isspace() or ord(ch) < 32 for ch in value
    ):
        raise Refused(
            f"{name} is not a plain loopback proxy URL (no userinfo, backslash or whitespace)"
        )
    parsed = urlsplit(value if "://" in value else f"//{value}")
    if parsed.scheme not in {"", "http", "https", "socks4", "socks5", "socks5h"}:
        raise Refused(f"{name} uses the unsupported proxy scheme {parsed.scheme!r}")
    try:
        host = (parsed.hostname or "").lower()
        parsed.port  # noqa: B018 - validates the port
    except ValueError as exc:
        raise Refused(f"{name} is not a valid proxy URL") from exc
    if host not in LOOPBACK_HOSTS:
        raise Refused(
            f"{name} points at a non-loopback proxy ({host or 'no host'}); the credential-bearing tools "
            "accept only a local proxy such as http://127.0.0.1:1055"
        )


def _sanitized_env() -> dict[str, str]:
    """Environment for every git/gh/fnox call, built from an allowlist with HOME pinned to the account."""
    env = {k: v for k, v in os.environ.items() if k in ENV_ALLOW}
    for name in PROXY_URL_VARS:
        value = os.environ.get(name, "").strip()
        if value:
            _loopback_proxy(name, value)
            env[name] = value
    for name in PROXY_PASSTHROUGH:
        if os.environ.get(name):
            env[name] = os.environ[name]
    try:
        env["HOME"] = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError as exc:
        raise Refused("cannot resolve the account home directory") from exc
    # fnox reads its leases from the account's config directory, never one the caller names.
    env["FNOX_CONFIG_DIR"] = f"{env['HOME']}/{FNOX_CONFIG_DIR_REL}"
    return env


_TRUSTED_MISE = ("/usr/local/bin/mise", "/opt/homebrew/bin/mise", ".local/bin/mise")
_TRUSTED_ROOTS = (".local/share/mise", "/opt/mise")
_resolved: dict[str, str] = {}


def _guest_gh(home: str) -> str | None:
    """The gh lease wrapper the sanctioned launcher names in a guest with a lease mount; None anywhere else.

    Only that exact account path is accepted, so a forged variable cannot name another program. An unusable one is
    refused, never swapped for the real gh and its stored login (#990).
    """
    guest_gh = os.environ.get("DOTFILES_GUEST_GH")
    if guest_gh is None:
        return None
    if (
        guest_gh != f"{home}/.config/agent-secrets/bin/gh"
        or not os.path.isfile(guest_gh)
        or not os.access(guest_gh, os.X_OK)
    ):
        raise Refused("the guest gh lease wrapper is not usable")
    return guest_gh


def _resolve_tool(name: str, *, guest_lease: bool = False, run=None) -> str:
    """Absolute path of a credential-bearing tool, from the mise install tree, never from the inherited PATH.

    `guest_lease` (gh:reply and gh:dispatch only) lets a guest with a lease mount use the lease shim. A caller that
    mints a more privileged token (release:tag) never sets it: the shim is writable by the guest agent.
    """
    home = _sanitized_env()["HOME"]
    # A guest with a lease mount: the sanctioned launcher names the lease shim; the real gh has no token there.
    if name == "gh" and guest_lease and (guest_gh := _guest_gh(home)):
        return guest_gh  # never cached: a later plain call must not inherit the shim
    if name in _resolved:
        return _resolved[name]
    roots = [r if r.startswith("/") else f"{home}/{r}" for r in _TRUSTED_ROOTS]
    # A fixed environment: no inherited PATH or MISE_* steers the lookup; the data dir is the account's or a guest's.
    data_dir = os.environ.get("MISE_DATA_DIR", roots[0])
    env = {
        "HOME": home,
        "PATH": "/usr/bin:/bin",
        "MISE_DATA_DIR": data_dir if data_dir in roots else roots[0],
    }
    mise = next(
        (
            c
            for c in (c if c.startswith("/") else f"{home}/{c}" for c in _TRUSTED_MISE)
            if os.path.isfile(c) and os.access(c, os.X_OK)
        ),
        None,
    )
    if mise is None:
        raise Refused(f"cannot find a trusted mise to locate {name}")
    out = (run or _run)([mise, "-C", home, "which", name], env=env).stdout.strip()
    real = os.path.realpath(out) if out else ""
    if not (
        real
        and os.path.isabs(real)
        and os.path.isfile(real)
        and os.access(real, os.X_OK)
        and any(real.startswith(root.rstrip("/") + "/") for root in roots)
    ):
        raise Refused(f"{name} resolves to {real!r}, outside the trusted install roots")
    _resolved[name] = real
    return real


def _tool_env(env: dict[str, str], tool: str, *extra_tools: str) -> dict[str, str]:
    """The gh/fnox env: PATH is the trusted tools' directories plus system directories only, and no ssh agent.

    `extra_tools` are other `_resolve_tool` answers the tool itself runs from PATH; nothing comes from the
    inherited PATH.
    """
    dirs = list(dict.fromkeys(os.path.dirname(t) for t in (tool, *extra_tools)))
    guest_shim = tool == os.environ.get("DOTFILES_GUEST_GH")
    if guest_shim:
        dirs.append("/usr/local/bin")  # the lease shim finds the real gh through mise
    out = {**env, "PATH": ":".join([*dirs, "/usr/bin", "/bin"])}
    if guest_shim:
        # This env drops MISE_ENV, by which the shim knows a guest; without it a lost mount would mean the stored login.
        out["DOTFILES_GH_REQUIRE_LEASE"] = "1"
    if guest_shim and os.environ.get("MISE_DATA_DIR") == "/opt/mise":
        out["MISE_DATA_DIR"] = (
            "/opt/mise"  # the guest's fixed tool root, set by the launcher, never the caller
        )
    out.pop(
        "SSH_AUTH_SOCK", None
    )  # only git over ssh needs the agent; gh and fnox talk https
    return out


def _pin_host(cmd: Sequence[str]) -> list[str]:
    """Every `gh api` call names github.com, so no inherited host override can redirect a credential."""
    cmd = list(cmd)
    if cmd[:2] == ["gh", "api"] and "--hostname" not in cmd:
        cmd[2:2] = ["--hostname", GITHUB_HOST]
    return cmd


def _github_pattern_matches(pattern: str, branch: str) -> bool:
    """Match a branch name against a GitHub branch protection pattern (fnmatch with FNM_PATHNAME)."""
    out: list[str] = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
            continue
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "\\" and i + 1 < len(pattern):
            i += 1
            out.append(re.escape(pattern[i]))
        elif c == "[":
            end = pattern.find("]", i + 2)
            if end == -1:
                raise Refused(
                    f"cannot interpret the legacy branch protection pattern {pattern!r} (fail closed)"
                )
            body = pattern[i + 1 : end]
            if "[" in body:
                raise Refused(
                    f"cannot interpret the legacy branch protection pattern {pattern!r} (fail closed)"
                )
            if body[:1] in {"!", "^"}:
                body = "^" + body[1:]
            out.append(f"[{body.replace(chr(92), chr(92) * 2)}]")
            i = end
        else:
            out.append(re.escape(c))
        i += 1
    try:
        return re.fullmatch("".join(out), branch) is not None
    except re.error as exc:
        raise Refused(
            f"cannot interpret the legacy branch protection pattern {pattern!r} (fail closed)"
        ) from exc


def _check_origin_urls(run: Runner, top: str, repo: str) -> None:
    """Every configured `remote.origin.url` value, as written (no insteadOf rewrite), names `repo` on github.com."""
    lines = [
        line
        for line in run(
            [
                "git",
                "-C",
                top,
                "config",
                "--show-scope",
                "--get-all",
                "remote.origin.url",
            ],
            check=False,
        ).stdout.splitlines()
        if line.strip()
    ]
    if not lines:
        raise Refused(
            "origin has no configured url; proof:publish pushes only to a github.com/ray-manaloto origin"
        )
    for line in lines:
        scope, _, value = line.partition("\t")
        match = REMOTE_URL.fullmatch(value.strip())
        if not match or match.group(1) != repo:
            # Name only what the URL points at: a written URL can carry a credential in its userinfo.
            target = (
                f"github.com/{match.group(1)}"
                if match
                else "a URL outside github.com/ray-manaloto"
            )
            raise Refused(
                f"{scope} git config sets remote.origin.url to {target}, not {repo}; "
                "proof:publish refuses a redirected origin"
            )


# The managed pre-push hooks: the global `[hook "..."]` entries that dotfiles-v2 declares in the user mise config.
# `hk-pre-push` runs `hk run pre-push` (betterleaks and private-path steps); `review-pre-push` checks the review.
MANAGED_PRE_PUSH_HOOKS = ("hk-pre-push", "review-pre-push")


def _check_pre_push_hooks(run: Runner, top: str) -> None:
    """The managed pre-push hooks are configured and enabled. Repo-scoped `hook.*` keys are refused earlier, so the
    hooks come from global or system config and the repository cannot disable or replace them."""
    listed = run(
        ["git", "-C", top, "hook", "list", "--show-scope", "pre-push"], check=False
    )
    # Lines read `<scope>\t<name>`, `<scope>\tdisabled\t<name>` or `hook from hookdir`.
    enabled = {
        fields[1]
        for fields in (line.split("\t") for line in listed.stdout.splitlines())
        if len(fields) == 2 and fields[0] in {"global", "system"}
    }
    missing = [hook for hook in MANAGED_PRE_PUSH_HOOKS if hook not in enabled]
    if listed.returncode != 0:
        # A git without config-based hooks rejects `hook list` (usage error 129); name the git in use so the
        # refusal does not read as a disabled hook.
        version = (
            run(["git", "--version"], check=False).stdout.strip()
            or "git of unknown version"
        )
        reason = (listed.stderr.strip().splitlines() or ["no output"])[0]
        raise Refused(
            f"cannot confirm the managed pre-push hooks {', '.join(MANAGED_PRE_PUSH_HOOKS)}: "
            f"`git hook list --show-scope pre-push` exited {listed.returncode} under {version} ({reason}); "
            "proof:publish needs a git that lists config-based hooks and the dotfiles-v2 global git hooks"
        )
    if missing:
        raise Refused(
            f"the managed pre-push hook {missing[0]!r} is not enabled (`git hook list pre-push`); "
            "proof:publish pushes only with it on (restore the dotfiles-v2 global git hooks)"
        )


def publish(
    worktree: str, branch: str, *, run: Runner = _run, dry_run: bool = False
) -> str:
    env = _sanitized_env()
    guest_gh = _guest_gh(env["HOME"])
    if guest_gh:
        # As in _tool_env: without it the wrapper, here and as git's credential helper, would fall back to the stored
        # login after a lost mount.
        env["DOTFILES_GH_REQUIRE_LEASE"] = "1"
    runner = run

    def run(cmd: Sequence[str], **kw):
        kw.setdefault("env", env)
        cmd = _pin_host(cmd)
        if guest_gh and cmd[0] == "gh":
            cmd[0] = guest_gh  # by path: a lost wrapper fails, no other gh answers
        return runner(cmd, **kw)

    top = run(["git", "-C", worktree, "rev-parse", "--show-toplevel"]).stdout.strip()
    repo = repository_of(run(["git", "-C", top, "remote", "get-url", "origin"]).stdout)
    push_urls = [
        line
        for line in run(
            ["git", "-C", top, "remote", "get-url", "--push", "--all", "origin"]
        ).stdout.splitlines()
        if line.strip()
    ]
    if len(push_urls) != 1:
        raise Refused(
            f"origin has {len(push_urls)} push URLs; proof:publish needs exactly one"
        )
    push_repo = repository_of(push_urls[0])
    if push_repo != repo:
        raise Refused(
            f"origin's push URL targets {push_repo}, not {repo}; proof:publish refuses a redirected push"
        )
    default_branch = run(
        ["gh", "api", f"repos/{repo}", "--jq", ".default_branch"]
    ).stdout.strip()
    validate_proof_branch(branch, default_branch)

    probe = run(
        ["gh", "api", f"repos/{repo}/branches/{branch}", "--jq", ".protected"],
        check=False,
    )
    # Only an explicit JSON false clears a branch; true, an empty or missing field and anything else refuse.
    if probe.returncode == 0 and probe.stdout.strip() != "false":
        raise Refused(
            f"{branch!r} is a protected branch on {repo} (or its protection is unreadable: "
            f"{probe.stdout.strip()[:40]!r})"
        )
    if (
        probe.returncode != 0
        and "404" not in probe.stderr
        and "Not Found" not in probe.stderr
    ):
        raise Refused(
            f"cannot tell whether {branch!r} is protected on {repo} (fail closed): {probe.stderr.strip()[:200]}"
        )

    # The rules endpoint answers 200 with [] for a branch that does not exist yet, so any failure is unknown
    # coverage and refuses (fail closed); a 404 is not an absence of rules.
    rules = run(["gh", "api", f"repos/{repo}/rules/branches/{branch}"], check=False)
    if rules.returncode != 0:
        raise Refused(
            f"cannot read branch rulesets for {branch!r} on {repo} (fail closed): {rules.stderr.strip()[:200]}"
        )
    if rules.stdout.strip() not in {"[]"}:
        raise Refused(f"{branch!r} is covered by a branch ruleset on {repo}")
    # Legacy branch protection rules match name patterns, so they also cover a branch that does not exist yet.
    legacy = run(
        [
            "gh",
            "api",
            "graphql",
            "-f",
            "query=query($o:String!,$n:String!){repository(owner:$o,name:$n){"
            "branchProtectionRules(first:100){pageInfo{hasNextPage}nodes{pattern}}}}",
            "-f",
            f"o={repo.split('/', 1)[0]}",
            "-f",
            f"n={repo.split('/', 1)[1]}",
        ],
        check=False,
    )
    try:
        rules_page = json.loads(legacy.stdout)["data"]["repository"][
            "branchProtectionRules"
        ]
        patterns = [str(n["pattern"]) for n in rules_page["nodes"]]
        if rules_page["pageInfo"]["hasNextPage"]:
            patterns = None  # more than 100 rules: coverage unknown
    except (ValueError, KeyError, TypeError):
        patterns = None
    if legacy.returncode != 0 or patterns is None:
        raise Refused(
            f"cannot read legacy branch protection rules on {repo} (fail closed): {legacy.stderr.strip()[:200]}"
        )
    # GitHub patterns use fnmatch with FNM_PATHNAME (`*` stops at `/`, `**` crosses it, `**/` may match no
    # directory); Python's `fnmatch` also crosses `/` but misses `a/**/b` for `a/b`. Refusing when either
    # matches only ever over-matches, which fails safe; an unreadable pattern refuses too.
    for pattern in patterns:
        if _github_pattern_matches(pattern, branch) or fnmatch.fnmatchcase(
            branch, pattern
        ):
            raise Refused(
                f"{branch!r} matches the legacy branch protection rule {pattern!r} on {repo}"
            )
    head = run(["git", "-C", top, "rev-parse", "HEAD"]).stdout.strip()
    if run(
        ["git", "-C", top, "config", "--local", "--get", "core.hooksPath"], check=False
    ).stdout.strip():
        raise Refused(
            "this checkout sets a local core.hooksPath; proof:publish keeps the pre-push hooks on and refuses to run"
        )
    # Fetch into a private ref (not FETCH_HEAD, which any concurrent fetch in this worktree overwrites).
    base_ref = f"refs/proof-publish/{os.getpid()}"
    run(
        [
            "git",
            "-C",
            top,
            "fetch",
            "--quiet",
            "origin",
            f"+refs/heads/{default_branch}:{base_ref}",
        ]
    )
    touched = [
        t
        for t in run(
            [
                "git",
                "-C",
                top,
                "diff",
                "--name-only",
                "--no-renames",
                "-z",
                base_ref,
                head,
                "--",
                ".github/workflows",
                ".github/actions",
            ]
        ).stdout.split("\0")
        if t
    ]
    # An add-then-revert history leaves identical end trees, yet the intermediate commit's push would run the
    # workflow with repo secrets; so every commit in the range is checked too (-c keeps merges from main quiet;
    # --full-history keeps a merge of an add-then-revert side branch from hiding its commits).
    touched += [
        t.strip("\n")
        for t in run(
            [
                "git",
                "-C",
                top,
                "log",
                "--format=",
                "--name-only",
                "--no-renames",
                "-z",
                "-c",
                "--full-history",
                f"{base_ref}..{head}",
                "--",
                ".github/workflows",
                ".github/actions",
            ]
        ).stdout.split("\0")
        if t.strip("\n")
    ]
    run(["git", "-C", top, "update-ref", "-d", base_ref], check=False)
    risky = [
        t for t in touched if t.startswith((".github/workflows/", ".github/actions/"))
    ]
    if risky:
        raise Refused(
            f"HEAD changes CI definitions ({risky[0]}); a proof branch push would run them with repo secrets. "
            "Ship that change with `~/.local/bin/dotfiles-sanctioned pr:ship`"
        )
    remote = run(
        ["git", "-C", top, "ls-remote", "origin", f"refs/heads/{branch}"]
    ).stdout.split()
    if remote:
        run(["git", "-C", top, "fetch", "--quiet", "origin", f"refs/heads/{branch}"])
        ancestor = run(
            ["git", "-C", top, "merge-base", "--is-ancestor", remote[0], head],
            check=False,
        )
        if ancestor.returncode != 0:
            raise Refused(
                f"{branch!r} exists on {repo} and HEAD does not contain it; proof:publish never forces. Pick a new name"
            )

    scoped = run(
        ["git", "-C", top, "config", "--show-scope", "--get-regexp", "."], check=False
    ).stdout.splitlines()
    for line in scoped:
        scope, _, rest = line.partition("\t")
        key = rest.partition(" ")[0].lower()
        if scope in {"local", "worktree", "command"} and SCOPED_CONFIG.match(key):
            raise Refused(
                f"{scope} git config sets {key!r}; it could redirect the push credential or skip the hooks. "
                "Remove it (global config is fine)"
            )
    _check_origin_urls(run, top, repo)
    _check_pre_push_hooks(run, top)
    if dry_run:
        return f"proof:publish: dry run, every check passed; would push {repo} {branch} -> {head[:12]}"
    # Hooks stay on: this is the plain push every contributor runs; the agent never runs it directly.
    # --no-follow-tags keeps push.followTags from publishing tags outside release:tag.
    run(
        [
            "git",
            "-C",
            top,
            "push",
            "--no-follow-tags",
            "origin",
            f"{head}:refs/heads/{branch}",
        ],
    )
    return f"proof:publish: {repo} {branch} -> {head[:12]}"


def load_allowlist(path: Path = ALLOWLIST) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    repos = data.get("repos")
    if not isinstance(repos, dict) or not repos:
        raise Refused(f"{path.name} has no repos")
    for name, entry in repos.items():
        if not (
            isinstance(entry, dict)
            and {"repository", "tag_pattern", "lease"} <= entry.keys()
        ):
            raise Refused(
                f"{path.name}: {name!r} needs repository, tag_pattern and lease"
            )
        pattern = entry["tag_pattern"]
        if not (
            isinstance(pattern, str)
            and pattern.startswith("^")
            and pattern.endswith("$")
            and (len(pattern) - 1 - len(pattern[:-1].rstrip("\\"))) % 2 == 0
        ):
            raise Refused(
                f"{path.name}: {name!r} tag_pattern must be a string anchored with ^ and $"
            )
        try:
            re.compile(pattern)
        except re.error as exc:
            raise Refused(
                f"{path.name}: {name!r} tag_pattern does not compile: {exc}"
            ) from exc
    return repos


def mint_token(lease: str, *, run: Runner = _run) -> str:
    fnox = _resolve_tool("fnox", run=run)
    # The agents config reads the App key through fnox's Doppler provider, which runs the doppler CLI.
    try:
        doppler = _resolve_tool("doppler", run=run)
    except Refused as exc:
        raise Refused(
            f"fnox needs the doppler CLI to read the lease key: {exc}"
        ) from exc
    env = _tool_env(_sanitized_env(), fnox, doppler)
    out = run(
        [
            fnox,
            "--non-interactive",
            "--no-daemon",
            "-c",
            str(Path(env["HOME"]) / FNOX_AGENTS_REL),
            "-P",
            "agents",
            "--no-defaults",
            "lease",
            "create",
            lease,
            "-f",
            "env",
        ],
        env=env,
    ).stdout
    for line in out.splitlines():
        match = re.fullmatch(
            r"(?:export )?GH_TOKEN=['\"]?([^'\"\s]+)['\"]?", line.strip()
        )
        if match:
            return match.group(1)
    raise Refused(f"fnox lease {lease!r} returned no GH_TOKEN")


def github_api(token: str, *, run: Runner = _run) -> Runner:
    """Use the trusted gh installation, a pinned host and only the supplied lease."""
    gh = _resolve_tool("gh", run=run)
    # The guest gh wrapper swaps GH_TOKEN for the mounted guest lease unless told to keep the allowlisted one.
    env = {
        **_tool_env(_sanitized_env(), gh),
        "GH_TOKEN": token,
        "DOTFILES_GH_TOKEN_OVERRIDE": "1",
    }

    def api(*args: str, check: bool = True) -> subprocess.CompletedProcess:
        return run([gh, *_pin_host(["gh", "api", *args])[1:]], env=env, check=check)

    return api


def tag(
    repo_key: str,
    name: str,
    sha: str | None,
    *,
    run: Runner = _run,
    token: str | None = None,
) -> str:
    repos = load_allowlist()
    entry = repos.get(repo_key)
    if entry is None:
        raise Refused(
            f"{repo_key!r} is not in release-tag-allowlist.json (allowed: {', '.join(sorted(repos))})"
        )
    if not re.fullmatch(entry["tag_pattern"], name):
        raise Refused(
            f"tag {name!r} does not match {entry['tag_pattern']!r} for {repo_key}"
        )
    repo = entry["repository"]
    api = github_api(token or mint_token(entry["lease"], run=run), run=run)
    default_branch = api(f"repos/{repo}", "--jq", ".default_branch").stdout.strip()
    if sha is None:
        sha = api(
            f"repos/{repo}/commits/{default_branch}", "--jq", ".sha"
        ).stdout.strip()
    if not SHA.fullmatch(sha):
        raise Refused("--sha must be a full 40-hex commit id")
    status = api(
        f"repos/{repo}/compare/{default_branch}...{sha}", "--jq", ".status"
    ).stdout.strip()
    if status not in {"identical", "behind"}:
        raise Refused(
            f"{sha[:12]} is not on {repo} {default_branch} (compare status {status!r}); merge it first"
        )
    exists = api(f"repos/{repo}/git/ref/tags/{name}", check=False)
    if exists.returncode == 0:
        raise Refused(f"tag {name} already exists in {repo}")
    obj = api(
        f"repos/{repo}/git/tags",
        "-f",
        f"tag={name}",
        "-f",
        f"message=Release {name}",
        "-f",
        f"object={sha}",
        "-f",
        "type=commit",
        "--jq",
        ".sha",
    ).stdout.strip()
    api(f"repos/{repo}/git/refs", "-f", f"ref=refs/tags/{name}", "-f", f"sha={obj}")
    return f"release:tag: {repo} {name} -> {sha[:12]} (on {default_branch})"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    pub = sub.add_parser("publish")
    pub.add_argument("--worktree", required=True)
    pub.add_argument("--branch", required=True)
    pub.add_argument(
        "--dry-run",
        action="store_true",
        help="run every check, then stop before the push",
    )
    tg = sub.add_parser("tag")
    tg.add_argument("--repo", required=True, help="allowlisted key, e.g. shipkit")
    tg.add_argument("--tag", required=True)
    tg.add_argument(
        "--sha", default=None, help="40-hex commit (default: tip of the default branch)"
    )
    args = parser.parse_args(argv)
    try:
        if args.cmd == "publish":
            message = publish(args.worktree, args.branch, dry_run=args.dry_run)
        else:
            message = tag(args.repo, args.tag, args.sha)
    except Refused as exc:
        sys.stderr.write(f"{args.cmd}: refused: {exc}\n")
        return 1
    sys.stdout.write(message + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
