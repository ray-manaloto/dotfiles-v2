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


def asset_digest(release, name):
    """sha256 hex of a release asset from the API's `digest` field."""
    for asset in release.get("assets", []):
        if asset.get("name") == name:
            digest = asset.get("digest") or ""
            if digest.startswith("sha256:") and len(digest) == 71:
                return digest[7:]
            raise RuntimeError(f"{name} has no sha256 digest in the release API")
    raise RuntimeError(f"release {release.get('tag_name')} has no asset {name}")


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


# --- bootstrap-pins: the mise release and packslip (jdx, no cooldown; `run`) --------------------------------
# The floor moves with the binary (owner ruling on #1047): min_version in mise.toml and config.toml, the env:doctor
# floor and every mise-action `min_version` move together with the pins, in one never-auto-merged pull request.

BOOTSTRAP_FILES = {
    "floors": ["mise.toml", "unix/home/.config/mise/config.toml"],
    "doctor": "tasks/env/doctor",
    "up": {"tasks/vm/up": "darwin-arm64", "tasks/pc/up": "linux-x64"},
    "images": ["docker/ubuntu/Dockerfile", "docker/apt-mirror/Dockerfile"],
    "runner": "unix/home/.config/mise/assets/pc/gha-runner.Dockerfile",
}
_SHA_NAME = {
    "darwin-arm64": "PACKSLIP_SHA256_MACOS_ARM64",
    "linux-x64": "PACKSLIP_SHA256_LINUX_X64",
}


def workflow_files(root="."):
    return sorted(
        str(p.relative_to(root)) for p in Path(root, ".github/workflows").glob("*.yml")
    )


def _forward(current, latest):
    return version_key(latest) > version_key(current)


def bootstrap_run(latest_mise, mise_image_digest, mise_hub_digest, packslip, files):
    """Move every mise and packslip pin forward. `packslip` = (tag, {asset_suffix: sha256})."""
    for path in files["floors"]:
        text = read(path)
        current = need(r'^min_version = "([0-9.]+)"', text, re.M)
        if _forward(current, latest_mise):
            write(
                path,
                replace_once(
                    text,
                    r'^min_version = "[0-9.]+"',
                    f'min_version = "{latest_mise}"',
                    "floor",
                ),
            )
    doctor = read(files["doctor"])
    floors = set(re.findall(r'"(\d{4}\.\d+\.\d+)"', doctor))
    for floor in floors:
        if _forward(floor, latest_mise):
            doctor = doctor.replace(f'"{floor}"', f'"{latest_mise}"')
    write(files["doctor"], doctor)
    tag, shas = packslip
    for path, suffix in files["up"].items():
        text = read(path)
        current = need(r'^MISE_VER="([0-9.]+)"', text, re.M)
        if _forward(current, latest_mise):
            text = replace_once(
                text, r'^MISE_VER="[0-9.]+"', f'MISE_VER="{latest_mise}"', "MISE_VER"
            )
        current_ps = need(r'^PACKSLIP_VER="v([0-9.]+)"', text, re.M)
        if _forward(current_ps, tag.lstrip("v")):
            text = replace_once(
                text,
                r'^PACKSLIP_VER="v[0-9.]+"',
                f'PACKSLIP_VER="{tag}"',
                "PACKSLIP_VER",
            )
            name = _SHA_NAME[suffix]
            text = replace_once(
                text, rf'^{name}="[0-9a-f]{{64}}"', f'{name}="{shas[suffix]}"', name
            )
        write(path, text)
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
    # `version:` and `min_version:` of a jdx/mise-action step (mise-version-parity requires both), one pass each.
    actions = [
        re.compile(
            r"(uses: jdx/mise-action@[^\n]+(?:\n\s+[A-Za-z_-]+:[^\n]*){0,8}?\n\s+"
            + key
            + r": )(\d{4}\.\d+\.\d+)"
        )
        for key in ("version", "min_version")
    ]
    for path in files["workflows"]:
        text = read(path)
        new = text
        for action in actions:
            new = action.sub(
                lambda m: (
                    m.group(1)
                    + (latest_mise if _forward(m.group(2), latest_mise) else m.group(2))
                ),
                new,
            )
        if new != text:
            write(path, new)


def bootstrap(mode, _request_body):
    if mode != "run":
        raise SystemExit("bootstrap-pins is a `run` provider")
    _, mise = releases("jdx/mise", r"v(\d{4}\.\d+\.\d+)")[0]
    latest = mise["tag_name"][1:]
    packslip_tag, packslip_release = releases("jdx/packslip", r"(v\d+\.\d+\.\d+)")[0]
    shas = {
        suffix: asset_digest(packslip_release, f"packslip-{packslip_tag}-{suffix}")
        for suffix in _SHA_NAME
    }
    files = dict(BOOTSTRAP_FILES, workflows=workflow_files())
    bootstrap_run(
        latest,
        ghcr_digest("jdx/mise", latest),
        hub_digest("jdxcode/mise", latest),
        (packslip_tag, shas),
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


# Commit pins that follow a branch. published_at is the commit date, so the cooldown holds for them too.
COMMIT_SITES = {
    "codex-marketplaces": [
        (
            "unix/home/.config/mise/assets/reviewer-plugins.json",
            "OthmanAdi/planning-with-files",
            "master",
        ),
        (
            "unix/home/.config/mise/assets/reviewer-plugins.json",
            "repowise-dev/repowise",
            "main",
        ),
        (
            "unix/home/.config/mise/assets/reviewer-plugins.json",
            "microsoft/TokenEconomizer",
            "main",
        ),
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


def _commit_pattern(repo):
    if repo == "ray-manaloto/hk-config":
        return r"(https://raw\.githubusercontent\.com/ray-manaloto/hk-config/)([0-9a-f]{40})(/)"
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


PROVIDERS = {
    "bootstrap-pins": bootstrap,
    "gha-runner": runner,
    "images": images,
    "codex-marketplaces": commits("codex-marketplaces"),
    "hk-config": commits("hk-config"),
    "herdr-mods": commits("herdr-mods"),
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
