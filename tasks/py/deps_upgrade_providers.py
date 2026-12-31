"""Custom `[deps.<name>.upgrade]` providers for `mise upgrade --pr` (root mise.toml).

Stdlib only: mise runs these on the update workflow's runner, outside the project venv.
Usage: python3 -I -B "$MISE_DEPS_ROOT/tasks/py/deps_upgrade_providers.py" <provider> <plan|apply|run>

Protocol (mise src/cli/deps/upgrade/custom/protocol.rs at v2026.12.14): mise runs the command in a temporary
copy of the provider's declared files (the working directory) and sends a JSON request on stdin. `plan` prints a
JSON array of {path, name, from, to, breaking, published_at}; `apply` receives the selected changes in
`request["changes"]` and must make every one, since mise plans again afterwards and fails on a change it still
sees. `run` (no release cutoff) rewrites the files in place. mise strips GitHub token variables from these
processes, so the workflow passes its read-only job token as DEPS_UPGRADE_READ_TOKEN for api.github.com.
"""

# ruff: noqa: T201 -- the protocol is stdout JSON plus stderr diagnostics.

import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

_API = "https://api.github.com"
_INDEX_ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)
_SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_CALVER = re.compile(r"^\d{4}\.\d+\.\d+$")


def version_key(value):
    """Numeric sort key for dotted versions (calendar or semantic), with or without a leading `v`."""
    return tuple(int(part) for part in value.removeprefix("v").split("."))


def _request(url, headers=None, method="GET"):
    request = urllib.request.Request(url, headers=headers or {}, method=method)
    request.add_header("User-Agent", "dotfiles-v2-deps-upgrade")
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read(), response.headers


def http_json(url, headers=None):
    body, _ = _request(url, headers)
    return json.loads(body)


def github(path, token_var="DEPS_UPGRADE_READ_TOKEN"):
    """GET api.github.com with the read-only token the workflow passes in `token_var`, when it passes one."""
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get(token_var, "")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return http_json(f"{_API}/{path}", headers)


def releases(repo, pattern, fetch=github):
    """Published, non-prerelease releases whose tag matches `pattern` (group 1 = version), newest first."""
    found = []
    for release in fetch(f"repos/{repo}/releases?per_page=100"):
        if release.get("draft") or release.get("prerelease"):
            continue
        match = re.fullmatch(pattern, release.get("tag_name", ""))
        if match:
            found.append((match.group(1), release))
    return sorted(found, key=lambda item: version_key(item[0]), reverse=True)


def ghcr_token(repo):
    return http_json(f"https://ghcr.io/token?scope=repository:{repo}:pull")["token"]


def ghcr_tags(repo):
    token = ghcr_token(repo)
    data = http_json(
        f"https://ghcr.io/v2/{repo}/tags/list?n=10000",
        {"Authorization": f"Bearer {token}"},
    )
    return data.get("tags") or []


def ghcr_digest(repo, tag):
    token = ghcr_token(repo)
    _, headers = _request(
        f"https://ghcr.io/v2/{repo}/manifests/{tag}",
        {"Authorization": f"Bearer {token}", "Accept": _INDEX_ACCEPT},
        method="HEAD",
    )
    return _digest_header(headers, f"ghcr.io/{repo}:{tag}")


def hub_digest(repo, tag):
    token = http_json(
        f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repo}:pull"
    )["token"]
    _, headers = _request(
        f"https://registry-1.docker.io/v2/{repo}/manifests/{tag}",
        {"Authorization": f"Bearer {token}", "Accept": _INDEX_ACCEPT},
        method="HEAD",
    )
    return _digest_header(headers, f"{repo}:{tag}")


def hub_tags(repo):
    """Docker Hub tags with their push time, newest first."""
    data = http_json(
        f"https://hub.docker.com/v2/repositories/{repo}/tags?page_size=100&ordering=last_updated"
    )
    return [
        (tag["name"], tag.get("tag_last_pushed") or tag.get("last_updated"))
        for tag in data["results"]
    ]


def _digest_header(headers, ref):
    digest = headers.get("Docker-Content-Digest", "")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise RuntimeError(f"no digest for {ref}")
    return digest[7:]


def need(pattern, text, flags=0):
    """The first group of `pattern` in `text`; a pin site that no longer matches is an error, never a skip."""
    match = re.search(pattern, text, flags)
    if match is None:
        raise RuntimeError(f"pin site not found: {pattern}")
    return match.group(1)


def read(path):
    return Path(path).read_text(encoding="utf-8")


def write(path, text):
    Path(path).write_text(text, encoding="utf-8")


def replace_once(text, pattern, replacement, what):
    """Substitute exactly the occurrences of `pattern`; fail when it is absent."""
    new, count = re.subn(pattern, replacement, text, flags=re.M)
    if count == 0:
        raise RuntimeError(f"no {what} found")
    return new


# --- bootstrap-pins: the mise release (jdx, no cooldown; `run`) --------------------------------------------
# The binary pins only, never a floor (`min_version` in mise.toml and config.toml, the env:doctor floor, a mise-action
# `min_version`). The run's own mise reloads the checkout after this provider writes it (upgrade_pr.rs Config::reset
# -> validate_versions), so a floor above the running mise kills the group; and a host still on the old release
# refuses a newer floor. A floor rises in its own pull request once the fleet runs the release (docs/deps/upgrade-prs.md).
# The machines (pc, the VM, the Mac) carry no pin: host:mise-install installs the floor there (#1044).

BOOTSTRAP_FILES = {
    "images": ["docker/ubuntu/Dockerfile", "docker/apt-mirror/Dockerfile"],
    "runner": "unix/home/.config/mise/assets/pc/gha-runner.Dockerfile",
}


def workflow_files(root="."):
    return sorted(
        str(p.relative_to(root)) for p in Path(root, ".github/workflows").glob("*.yml")
    )


def _forward(current, latest):
    return version_key(latest) > version_key(current)


def bootstrap_run(latest_mise, mise_image_digest, mise_hub_digest, files):
    """Move every mise binary pin forward (never a floor)."""
    image = r"ghcr\.io/jdx/mise:(\d{4}\.\d+\.\d+)@sha256:[0-9a-f]{64}"
    for path in files["images"]:
        text = read(path)
        current = need(image, text)
        if _forward(current, latest_mise):
            write(
                path,
                re.sub(
                    image,
                    f"ghcr.io/jdx/mise:{latest_mise}@sha256:{mise_image_digest}",
                    text,
                ),
            )
    runner = read(files["runner"])
    current = need(r"^ARG MISE_VERSION=(\d{4}\.\d+\.\d+)@", runner, re.M)
    if _forward(current, latest_mise):
        write(
            files["runner"],
            replace_once(
                runner,
                r"^ARG MISE_VERSION=\S+$",
                f"ARG MISE_VERSION={latest_mise}@sha256:{mise_hub_digest}",
                "MISE_VERSION",
            ),
        )
    # A jdx/mise-action step's `version:` only; its `min_version:` is a floor.
    action = re.compile(
        r"(uses: jdx/mise-action@[^\n]+(?:\n\s+[A-Za-z_-]+:[^\n]*){0,8}?\n\s+version: )(\d{4}\.\d+\.\d+)"
    )
    for path in files["workflows"]:
        text = read(path)
        new = action.sub(
            lambda m: (
                m.group(1)
                + (latest_mise if _forward(m.group(2), latest_mise) else m.group(2))
            ),
            text,
        )
        if new != text:
            write(path, new)


def bootstrap(mode, _request_body):
    if mode != "run":
        raise SystemExit("bootstrap-pins is a `run` provider")
    _, mise = releases("jdx/mise", r"v(\d{4}\.\d+\.\d+)")[0]
    latest = mise["tag_name"][1:]
    files = dict(BOOTSTRAP_FILES, workflows=workflow_files())
    bootstrap_run(
        latest,
        ghcr_digest("jdx/mise", latest),
        hub_digest("jdxcode/mise", latest),
        files,
    )


# --- structured providers (plan/apply; keep the 1h cooldown through published_at) -------------------------


def _breaking(current, new):
    """Renovate's update type "major": the first number of a dotted version moves (commit pins never break)."""
    old, now = re.match(r"v?(\d+)\.", current), re.match(r"v?(\d+)\.", new)
    return old is not None and now is not None and old.group(1) != now.group(1)


def _change(path, name, current, new, published_at, breaking=None):
    if breaking is None:
        breaking = bool(_breaking(current, new))
    return {
        "path": path,
        "name": name,
        "from": current,
        "to": new,
        "breaking": breaking,
        "published_at": published_at,
    }


RUNNER_FILE = "unix/home/.config/mise/assets/pc/gha-runner.Dockerfile"
# ARG name -> (package name in the PR, GitHub release repo, tag pattern, ghcr image whose digest rides along)
RUNNER_ARGS = {
    "RUNNER_VERSION": (
        "actions/runner",
        "actions/runner",
        r"v(\d+\.\d+\.\d+)",
        "actions/actions-runner",
    ),
    "SCCACHE_VERSION": (
        "mozilla/sccache",
        "mozilla/sccache",
        r"v(\d+\.\d+\.\d+)",
        None,
    ),
    "UV_VERSION": ("astral-sh/uv", "astral-sh/uv", r"(\d+\.\d+\.\d+)", None),
}


def runner_plan(text, latest):
    """latest: {ARG: (version, published_at)}."""
    changes = []
    for arg, (name, _repo, _pattern, _image) in RUNNER_ARGS.items():
        current = need(rf"^ARG {arg}=(\d+\.\d+\.\d+)", text, re.M)
        version, published = latest[arg]
        if version_key(version) > version_key(current):
            changes.append(_change(RUNNER_FILE, name, current, version, published))
    return changes


def runner_apply(text, changes, digest_of):
    by_name = {spec[0]: (arg, spec) for arg, spec in RUNNER_ARGS.items()}
    for change in changes:
        arg, (_name, _repo, _pattern, image) = by_name[change["name"]]
        value = change["to"]
        if image:
            value += f"@sha256:{digest_of(image, change['to'])}"
        text = replace_once(text, rf"^ARG {arg}=\S+$", f"ARG {arg}={value}", arg)
    return text


def runner(mode, request):
    text = read(RUNNER_FILE)
    if mode == "plan":
        latest = {}
        for arg, (_name, repo, pattern, _image) in RUNNER_ARGS.items():
            version, release = releases(repo, pattern)[0]
            latest[arg] = (version, release["published_at"])
        return runner_plan(text, latest)
    write(RUNNER_FILE, runner_apply(text, request["changes"], ghcr_digest))
    return None


# Image pins outside Dockerfile FROM lines (the built-in docker provider does not scan these files).
IMAGE_SITES = [
    {
        "path": "unix/home/.config/mise/assets/pc/scrutiny.service",
        "name": "ghcr.io/analogj/scrutiny",
        "pattern": r"ghcr\.io/analogj/scrutiny:v(\d+\.\d+\.\d+)-omnibus@sha256:[0-9a-f]{64}",
        "template": "ghcr.io/analogj/scrutiny:v{version}-omnibus@sha256:{digest}",
        "registry": "ghcr",
        "repo": "analogj/scrutiny",
        "tag": "v{version}-omnibus",
        "release_repo": "AnalogJ/scrutiny",
        "release_tag": r"v(\d+\.\d+\.\d+)",
    },
    {
        "path": "docker/mac-agent/compose.yaml",
        "name": "tecnativa/docker-socket-proxy",
        "pattern": r"tecnativa/docker-socket-proxy:(\d+\.\d+)@sha256:[0-9a-f]{64}",
        "template": "tecnativa/docker-socket-proxy:{version}@sha256:{digest}",
        "registry": "hub",
        "repo": "tecnativa/docker-socket-proxy",
        "tag": "{version}",
        "hub_tag": r"(\d+\.\d+)",
    },
]
IMAGE_FILES = [site["path"] for site in IMAGE_SITES]


def images_latest(site):
    """(version, published_at) of the newest release of a site's image."""
    if site["registry"] == "hub":
        tags = [
            (name, pushed)
            for name, pushed in hub_tags(site["repo"])
            if re.fullmatch(site["hub_tag"], name)
        ]
        return max(tags, key=lambda item: version_key(item[0]))
    version, release = releases(site["release_repo"], site["release_tag"])[0]
    # The image must exist before the release counts.
    if site["tag"].format(version=version) not in ghcr_tags(site["repo"]):
        raise RuntimeError(
            f"{site['name']} {version} has a release but no image tag yet"
        )
    return version, release["published_at"]


def images_plan(texts, latest):
    changes = []
    for site in IMAGE_SITES:
        current = need(site["pattern"], texts[site["path"]])
        version, published = latest[site["name"]]
        if version_key(version) > version_key(current):
            changes.append(
                _change(site["path"], site["name"], current, version, published)
            )
    return changes


def images_apply(texts, changes, digest_of):
    sites = {site["name"]: site for site in IMAGE_SITES}
    for change in changes:
        site = sites[change["name"]]
        tag = site["tag"].format(version=change["to"])
        new = site["template"].format(version=change["to"], digest=digest_of(site, tag))
        texts[site["path"]] = replace_once(
            texts[site["path"]], site["pattern"], new, site["name"]
        )
    return texts


def _image_digest(site, tag):
    return (ghcr_digest if site["registry"] == "ghcr" else hub_digest)(
        site["repo"], tag
    )


def images(mode, request):
    texts = {path: read(path) for path in IMAGE_FILES}
    if mode == "plan":
        return images_plan(
            texts, {site["name"]: images_latest(site) for site in IMAGE_SITES}
        )
    for path, text in images_apply(texts, request["changes"], _image_digest).items():
        write(path, text)
    return None


MARKETPLACES = "unix/home/.config/mise/assets/reviewer-plugins.json"

# Commit pins that follow a branch. published_at is the commit date, so the cooldown holds for them too.
COMMIT_SITES = {
    "codex-marketplaces": [
        (MARKETPLACES, "google-gemini/gemini-skills", "main"),
        (MARKETPLACES, "OthmanAdi/planning-with-files", "master"),
        (MARKETPLACES, "repowise-dev/repowise", "main"),
        (MARKETPLACES, "microsoft/TokenEconomizer", "main"),
    ],
    "hk-config": [("hk.pkl", "ray-manaloto/hk-config", "main")],
    "herdr-mods": [
        (
            "unix/home/.config/mise/config.macos.toml",
            "ray-manaloto/herdr-mods",
            "main",
        )
    ],
}
# Private repositories: the workflow mints a read-only App token for each and passes it in this variable.
PRIVATE_READ_TOKENS = {"ray-manaloto/herdr-mods": "DEPS_UPGRADE_HERDR_MODS_TOKEN"}


def marketplace_pin_errors(root):
    """Every Codex commit pin needs a branch, including marketplaces without hooks."""
    sources = json.loads((root / MARKETPLACES).read_text(encoding="utf-8"))
    try:
        marketplaces = sources["codex"]["marketplaces"]
    except (KeyError, TypeError) as exc:
        raise ValueError(f"{MARKETPLACES}: missing codex.marketplaces") from exc
    if not isinstance(marketplaces, dict) or not marketplaces:
        raise ValueError(
            f"{MARKETPLACES}: expected a nonempty codex.marketplaces table"
        )
    sites = {
        repo
        for path, repo, branch in COMMIT_SITES["codex-marketplaces"]
        if path == MARKETPLACES and branch
    }
    errors = []
    pins = set()
    for name, source in marketplaces.items():
        if not isinstance(source, str):
            errors.append(f"{name}: expected a Codex marketplace source")
            continue
        repo, separator, ref = source.partition("@")
        if not separator:
            continue
        if not re.fullmatch("[0-9a-f]{40}", ref):
            errors.append(f"{name}: expected a full Codex marketplace commit")
        elif repo not in sites:
            errors.append(f"{name}: no updater for pinned Codex marketplace")
        pins.add(repo)
    errors.extend(
        f"{repo}: no Codex marketplace pin for updater" for repo in sites - pins
    )
    return errors


def _commit_pattern(repo):
    if repo == "ray-manaloto/hk-config":
        return r"(hk:/git/github\.com/ray-manaloto/hk-config@)([0-9a-f]{40})(/)"
    return rf'("{re.escape(repo)}@)([0-9a-f]{{40}})(")'


def commits_plan(provider, texts, heads):
    """heads: {repo: (sha, committed_at)}."""
    changes = []
    for path, repo, _branch in COMMIT_SITES[provider]:
        current = set(
            m.group(2) for m in re.finditer(_commit_pattern(repo), texts[path])
        )
        if len(current) != 1:
            raise RuntimeError(
                f"{path}: expected one pinned commit of {repo}, found {sorted(current)}"
            )
        (pin,) = current
        sha, date = heads[repo]
        if sha != pin:
            changes.append(_change(path, repo, pin, sha, date))
    return changes


def commits_apply(texts, changes):
    for change in changes:
        pattern = _commit_pattern(change["name"])
        to = change["to"]
        texts[change["path"]] = re.sub(
            pattern,
            lambda m, to=to: m.group(1) + to + m.group(3),
            texts[change["path"]],
        )
    return texts


def branch_head(repo, branch):
    data = github(
        f"repos/{repo}/commits/{branch}",
        PRIVATE_READ_TOKENS.get(repo, "DEPS_UPGRADE_READ_TOKEN"),
    )
    return data["sha"], data["commit"]["committer"]["date"]


def commits(provider):
    def handler(mode, request):
        paths = sorted({path for path, _, _ in COMMIT_SITES[provider]})
        texts = {path: read(path) for path in paths}
        if mode == "plan":
            heads = {
                repo: branch_head(repo, branch)
                for _, repo, branch in COMMIT_SITES[provider]
            }
            return commits_plan(provider, texts, heads)
        for path, text in commits_apply(texts, request["changes"]).items():
            write(path, text)
        return None

    return handler


APM_CATALOG_FILE = "unix/home/.config/mise/assets/apm/apm.yml"
# What bootstrap:apm installs. It may name no release tag: deleting its catalog-live line switches the plugins off (#1610).
APM_LIVE_FILE = "unix/home/.config/mise/assets/apm/live/apm.yml"
APM_CATALOG_REPO = "ray-manaloto/skills"
APM_CATALOG_PATTERN = (
    r"(ray-manaloto/skills/catalog(?:-live)?#)v(\d+\.\d+\.\d+)(?=\s|$)"
)


def apm_catalog_plan(texts, latest):
    """latest: (version, published_at) for the newest published skills release."""
    version, published = latest
    changes = []
    for path, text in texts.items():
        pins = {m.group(2) for m in re.finditer(APM_CATALOG_PATTERN, text)}
        # A line that names the catalog without a readable tag is an error, not a plugin that was switched off.
        unread = [
            line
            for line in (re.split(r"(?:^|\s)#", raw)[0] for raw in text.splitlines())
            if APM_CATALOG_REPO in line and not re.search(APM_CATALOG_PATTERN, line)
        ]
        if unread or (len(pins) != 1 and (pins or path != APM_LIVE_FILE)):
            raise RuntimeError(
                f"{path}: expected one pinned tag of {APM_CATALOG_REPO}, found {unread or sorted(pins)}"
            )
        changes += [
            _change(path, APM_CATALOG_REPO, pin, version, published)
            for pin in pins
            if version_key(version) > version_key(pin)
        ]
    return changes


def apm_catalog_apply(texts, changes):
    for change in changes:
        if change["name"] != APM_CATALOG_REPO:
            continue
        to = change["to"]
        texts[change["path"]] = replace_once(
            texts[change["path"]],
            APM_CATALOG_PATTERN,
            lambda m, to=to: m.group(1) + f"v{to}",
            f"{APM_CATALOG_REPO} tag",
        )
    return texts


def apm_catalog(mode, request):
    texts = {path: read(path) for path in (APM_CATALOG_FILE, APM_LIVE_FILE)}
    if mode == "plan":
        found = releases(APM_CATALOG_REPO, r"v(\d+\.\d+\.\d+)")
        if not found:
            raise RuntimeError(
                f"no published vX.Y.Z release found for {APM_CATALOG_REPO}"
            )
        version, release = found[0]
        return apm_catalog_plan(texts, (version, release["published_at"]))
    for path, text in apm_catalog_apply(texts, request["changes"]).items():
        write(path, text)
    return None


MACOS_VM_FILE, MACOS_RUNNER_FILE = (
    "tasks/vm/up",
    ".github/workflows/webclaw-browser-release.yml",
)
# Cirrus publishes each macOS major under its codename package; this watches 27.x tags and monthly rebuilds,
# while the companion actions/runner-images check alerts when a new major (e.g. xcode-28 / macos-28) ships.
TART_REPO = "cirruslabs/macos-golden-gate-xcode"
TART_VM_PATTERN = r'^(BASE_IMAGE="ghcr\.io/cirruslabs/macos-golden-gate-xcode@sha256:)([0-9a-f]{64})(" # tag: )(\d+(?:\.\d+)*)$'
MACOS_RUNNER_PATTERN = (
    r"(-\s+runner:\s+)((?:macos|xcode)-\d+(?:\.\d+)*)(\s*\n\s+platform:\s+macos-arm64)"
)


def _macos_runner_key(label):
    kind, ver = label.split("-", 1)
    return (version_key(ver), int(kind == "macos"))


def macos_images_plan(texts, latest_vm, latest_runner):
    """latest_vm: (tag, digest, published_at); latest_runner: (label, published_at)."""
    changes = []
    vm = re.search(TART_VM_PATTERN, texts[MACOS_VM_FILE], re.M)
    if vm is None:
        raise RuntimeError(f"{MACOS_VM_FILE}: Tart BASE_IMAGE pin not found")
    cur_digest, cur_tag = vm.group(2), vm.group(4)
    new_tag, new_digest, vm_pub = latest_vm
    if (version_key(new_tag), new_digest != cur_digest) > (version_key(cur_tag), False):
        changes.append(
            _change(
                MACOS_VM_FILE,
                f"ghcr.io/{TART_REPO}",
                f"{cur_tag}@{cur_digest[:12]}",
                f"{new_tag}@{new_digest[:12]}",
                vm_pub,
            )
        )
    runner_match = re.search(MACOS_RUNNER_PATTERN, texts[MACOS_RUNNER_FILE])
    if runner_match is None:
        raise RuntimeError(f"{MACOS_RUNNER_FILE}: macos-arm64 runner not found")
    cur_runner = runner_match.group(2)
    new_runner, runner_pub = latest_runner
    if _macos_runner_key(new_runner) > _macos_runner_key(cur_runner):
        breaking = _macos_runner_key(new_runner)[0] != _macos_runner_key(cur_runner)[0]
        changes.append(
            _change(
                MACOS_RUNNER_FILE,
                "actions/runner-images/macos-arm64",
                cur_runner,
                new_runner,
                runner_pub,
                breaking=breaking,
            )
        )
    return changes


def macos_images_apply(texts, changes, digest_of):
    for c in changes:
        if c["path"] == MACOS_VM_FILE:
            tag = c["to"].split("@", 1)[0]
            digest = digest_of(TART_REPO, tag)
            texts[MACOS_VM_FILE] = replace_once(
                texts[MACOS_VM_FILE],
                TART_VM_PATTERN,
                lambda m, d=digest, t=tag: f"{m.group(1)}{d}{m.group(3)}{t}",
                "Tart BASE_IMAGE",
            )
        elif c["path"] == MACOS_RUNNER_FILE:
            to = c["to"]
            texts[MACOS_RUNNER_FILE] = replace_once(
                texts[MACOS_RUNNER_FILE],
                MACOS_RUNNER_PATTERN,
                lambda m, to=to: f"{m.group(1)}{to}{m.group(3)}",
                "macos-arm64 runner",
            )
        else:
            raise RuntimeError(f"unexpected macos-images path: {c['path']}")
    return texts


def macos_images(mode, request):
    texts = {p: read(p) for p in (MACOS_VM_FILE, MACOS_RUNNER_FILE)}
    if mode == "plan":
        tags = set(ghcr_tags(TART_REPO))
        vm = next(
            (
                (t, ghcr_digest(TART_REPO, t), r["published_at"])
                for t, r in releases(
                    "cirruslabs/macos-image-templates", r"(\d+\.\d+(?:\.\d+)*)"
                )
                if t in tags
            ),
            None,
        )
        if vm is None:
            raise RuntimeError(f"no published tag found in ghcr.io/{TART_REPO}")
        pat = r"((?:macos|xcode)-\d+(?:\.\d+)*)-arm64-Readme\.md"
        labels = [
            m.group(1)
            for e in github("repos/actions/runner-images/contents/images/macos")
            if (m := re.fullmatch(pat, e.get("name", "")))
        ]
        if not labels:
            raise RuntimeError("no macos-arm64 runner README in actions/runner-images")
        label = max(labels, key=_macos_runner_key)
        tip = github(
            f"repos/actions/runner-images/commits?path=images/macos/{label}-arm64-Readme.md&per_page=1"
        )
        if not tip:
            raise RuntimeError(f"no commit found for {label}-arm64-Readme.md")
        return macos_images_plan(
            texts, vm, (label, tip[0]["commit"]["committer"]["date"])
        )
    for path, text in macos_images_apply(
        texts, request["changes"], ghcr_digest
    ).items():
        write(path, text)
    return None


PROVIDERS = {
    "bootstrap-pins": bootstrap,
    "gha-runner": runner,
    "images": images,
    "macos-images": macos_images,
    "codex-marketplaces": commits("codex-marketplaces"),
    "hk-config": commits("hk-config"),
    "herdr-mods": commits("herdr-mods"),
    "apm-catalog": apm_catalog,
}


def main(argv):
    if (
        len(argv) != 3
        or argv[1] not in PROVIDERS
        or argv[2] not in {"plan", "apply", "run"}
    ):
        print(
            f"usage: {Path(argv[0]).name} <{'|'.join(PROVIDERS)}> <plan|apply|run>",
            file=sys.stderr,
        )
        return 2
    raw = sys.stdin.read() if not sys.stdin.isatty() else ""
    request = json.loads(raw) if raw.strip() else {"changes": []}
    try:
        result = PROVIDERS[argv[1]](argv[2], request)
    except (
        urllib.error.URLError,
        RuntimeError,
        KeyError,
        AttributeError,
    ) as error:
        print(f"{argv[1]} {argv[2]}: {error}", file=sys.stderr)
        return 1
    if argv[2] == "plan":
        print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
