"""Resolve Action and Renovate regex pins from their upstream repositories."""

import json
import os
import re
import subprocess
import urllib.parse
import urllib.request

import deps_bulk_cancel as cancellation
import deps_bulk_policy as policy

SHA = r"[0-9a-f]{40}"
DIGEST = r"sha256:[0-9a-f]{64}"
VERSION = r"v?[0-9]+(?:\.[0-9]+){1,3}"
REPO = r"[\w.-]+/[\w.-]+"
CORE = "ghcr.io/jdx/mise"
ACTION = rf"^\s*(?:-\s+)?uses:\s+(?<depName>{REPO})@(?<currentDigest>{SHA})[ \t]+#\s*(?<currentValue>{VERSION})[ \t]*$"
ACTION_USE = re.compile(
    r"^\s*(?:-\s+)?uses:\s+(?P<ref>[^\s#]+)(?:[ \t]+#\s*(?P<comment>.*))?[ \t]*$",
    re.MULTILINE,
)
RELEASE_PAGE_SIZE = 100
RELEASE_PAGE_LIMIT = 10
REGISTRY_PAGE_LIMIT = 10
_GIT_ENV_KEYS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")


class RegistryLookupError(RuntimeError):
    """A registry transport failure with a safe public diagnostic."""


class _GHCRRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Keep authenticated registry requests on their exact GHCR endpoint."""

    def __init__(self, expected_path):
        super().__init__()
        self.expected_path = expected_path

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        source = urllib.parse.urlsplit(req.full_url)
        target = urllib.parse.urlsplit(newurl)
        if (
            source.scheme != "https"
            or source.netloc != "ghcr.io"
            or source.path != self.expected_path
            or target.scheme != source.scheme
            or target.netloc != source.netloc
            or target.path != self.expected_path
            or target.username is not None
            or target.password is not None
            or target.fragment
        ):
            raise ValueError("GHCR returned an out-of-scope redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _git_env():
    """Match coordinator Git calls instead of inheriting caller index overrides."""
    env = os.environ.copy()
    for key in _GIT_ENV_KEYS:
        env.pop(key, None)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def pattern(expr):
    return re.compile(re.sub(r"\(\?<([A-Za-z]+)>", r"(?P<\1>", expr), re.MULTILINE)


def sites(root):
    paths = subprocess.check_output(
        ["git", "ls-files", "-z"], cwd=root, env=_git_env()
    ).split(b"\0")
    files = [os.fsdecode(p) for p in paths if p]
    managers = list(policy.read_config(root)["customManagers"])
    # These native Renovate manager pins move with the regex-managed mise sites.
    managers.extend(
        [
            dict(
                managerFilePatterns=["/^docker/ubuntu/Dockerfile$/"],
                matchStrings=[
                    rf"{CORE}:(?<currentValue>{VERSION})@(?<currentDigest>{DIGEST})"
                ],
                depNameTemplate=CORE,
                datasourceTemplate="docker",
            ),
            dict(
                managerFilePatterns=[
                    "/^(?:mise\\.toml|unix/home/\\.config/mise/config\\.toml)$/"
                ],
                matchStrings=[rf'^min_version = "(?<currentValue>{VERSION})"'],
                depNameTemplate="mise",
                packageNameTemplate="jdx/mise",
                datasourceTemplate="github-releases",
            ),
            dict(
                managerFilePatterns=["/^\\.github/workflows/[^/]+\\.ya?ml$/"],
                matchStrings=[ACTION],
                datasourceTemplate="github-actions",
            ),
        ]
    )
    for manager in managers:
        kind = manager["datasourceTemplate"]
        if kind == "deb":
            continue
        selectors = [re.compile(p[1:-1]) for p in manager["managerFilePatterns"]]
        for rel in files:
            if not any(p.search(rel) for p in selectors):
                continue
            path = root / rel
            if path.is_symlink():
                raise ValueError(f"refusing linked pin source {rel}")
            content = path.read_text()
            for expr in manager["matchStrings"]:
                for m in pattern(expr).finditer(content):
                    groups = m.groupdict()
                    name = groups.get("depName") or manager["depNameTemplate"]
                    repo = (
                        manager.get("packageNameTemplate", name)
                        .removeprefix("https://github.com/")
                        .replace("{{{depName}}}", name)
                    )
                    yield dict(
                        name="mise" if name == CORE else name,
                        repo=repo,
                        kind=kind,
                        branch=manager.get("currentValueTemplate"),
                        location=rel,
                        match=m,
                        old=groups.get("currentValue") or groups["currentDigest"],
                        extract=manager.get("extractVersionTemplate"),
                        versioning=manager.get("versioningTemplate"),
                    )


def gh(path):
    result = cancellation.run(
        ["gh", "api", path],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=35,
        check=True,
    )
    return json.loads(result.stdout)


def github_releases(repo):
    """Read releases or fail closed when GitHub truncates the inventory."""
    releases = []
    for page in range(1, RELEASE_PAGE_LIMIT + 1):
        result = gh(f"repos/{repo}/releases?per_page={RELEASE_PAGE_SIZE}&page={page}")
        if not isinstance(result, list) or any(
            not isinstance(item, dict) for item in result
        ):
            raise ValueError("GitHub releases response has an invalid shape")
        for item in result:
            if (
                not isinstance(item.get("tag_name"), str)
                or not isinstance(item.get("draft"), bool)
                or not isinstance(item.get("prerelease"), bool)
            ):
                raise ValueError("GitHub release is missing required fields")
            assets = item.get("assets")
            if not isinstance(assets, list) or any(
                not isinstance(asset, dict) or not isinstance(asset.get("name"), str)
                for asset in assets
            ):
                raise ValueError(
                    f"GitHub release {item['tag_name']} has an invalid assets list"
                )
        releases.extend(result)
        if len(result) < RELEASE_PAGE_SIZE:
            return releases
    raise ValueError(
        f"GitHub releases inventory is truncated after {RELEASE_PAGE_LIMIT} pages"
    )


def _registry_tags(image):
    """Read GHCR tags using its public OCI token and registry API."""
    parsed = urllib.parse.urlsplit("https://" + image)
    repository = parsed.path.strip("/")
    if (
        parsed.netloc != "ghcr.io"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not repository
        or any(part in {".", ".."} for part in repository.split("/"))
    ):
        raise ValueError("unsupported container registry")
    token_url = "https://ghcr.io/token?" + urllib.parse.urlencode(
        {"scope": f"repository:{repository}:pull"}
    )
    token_request = urllib.request.Request(
        token_url, headers={"User-Agent": "dotfiles-v2-deps-bulk"}
    )
    try:
        with urllib.request.urlopen(token_request, timeout=30) as response:
            token_body = json.loads(response.read())
        if not isinstance(token_body, dict):
            raise ValueError("GHCR returned an invalid token response")
        token = token_body.get("token") or token_body.get("access_token")
        if not isinstance(token, str) or not token:
            raise ValueError("GHCR did not return a pull token")
        next_url = f"https://ghcr.io/v2/{repository}/tags/list?n=1000"
        tags = []
        expected_path = f"/v2/{repository}/tags/list"
        for _ in range(REGISTRY_PAGE_LIMIT):
            parsed_next = urllib.parse.urlsplit(next_url)
            if (
                parsed_next.scheme != "https"
                or parsed_next.netloc != "ghcr.io"
                or parsed_next.path != expected_path
                or parsed_next.username is not None
                or parsed_next.password is not None
                or parsed_next.fragment
            ):
                raise ValueError("GHCR returned an out-of-scope pagination link")
            request = urllib.request.Request(
                next_url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "User-Agent": "dotfiles-v2-deps-bulk",
                },
            )
            opener = urllib.request.build_opener(_GHCRRedirectHandler(expected_path))
            with opener.open(request, timeout=30) as response:
                body = json.loads(response.read())
                link = response.headers.get("Link")
            if (
                not isinstance(body, dict)
                or body.get("name") != repository
                or not isinstance(body.get("tags"), list)
                or any(not isinstance(tag, str) for tag in body["tags"])
            ):
                raise ValueError("GHCR returned an invalid tag list")
            tags.extend(body["tags"])
            if not link:
                return tags
            match = re.search(r"<([^>]+)>;\s*rel=\"next\"", link)
            if not match:
                raise ValueError("GHCR returned an invalid pagination link")
            next_url = urllib.parse.urljoin(next_url, match.group(1))
        raise ValueError(
            f"GHCR tag inventory is truncated after {REGISTRY_PAGE_LIMIT} pages"
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RegistryLookupError("GHCR tag lookup failed") from exc


def _docker_version(tag, versioning):
    if not versioning:
        if re.fullmatch(VERSION, tag):
            return version_key(tag)
        return None
    if not isinstance(versioning, str) or not versioning.startswith("regex:"):
        raise ValueError("Docker pin has no supported registry versioning rule")
    match = pattern(versioning.removeprefix("regex:")).fullmatch(tag)
    if not match:
        return None
    try:
        return tuple(int(match[name]) for name in ("major", "minor", "patch"))
    except (KeyError, ValueError) as exc:
        raise ValueError(
            "Docker versioning rule must capture major, minor and patch"
        ) from exc


def _docker_resolve(site):
    image = site["repo"]
    tags = _registry_tags(image)
    old = site["old"]
    if old not in tags:
        raise ValueError(f"pinned container tag {old!r} is missing from the registry")
    old_version = _docker_version(old, site.get("versioning"))
    if old_version is None:
        raise ValueError(
            "pinned container tag does not match the configured versioning rule"
        )
    candidates = [
        (version, tag)
        for tag in tags
        if (version := _docker_version(tag, site.get("versioning"))) is not None
    ]
    if not candidates:
        raise ValueError(
            "container registry has no stable tags matching the configured version rule"
        )
    new_version, new = max(candidates)
    if new_version < old_version:
        raise ValueError(
            "container registry stable tags are older than the pinned version"
        )
    digest = image_digest(f"{image}:{new}")
    if not re.fullmatch(DIGEST, digest):
        raise ValueError("registry returned an invalid manifest digest")
    package = image.removeprefix("ghcr.io/")
    return (
        new,
        f"https://github.com/{package}/pkgs/container/{image.rsplit('/', 1)[-1]}",
        {"digest": digest},
    )


def image_digest(ref):
    run = cancellation.run(
        ["docker", "buildx", "imagetools", "inspect", ref],
        capture_output=True,
        check=True,
        timeout=45,
        stdin=subprocess.DEVNULL,
        text=True,
    )
    match = re.search(rf"^Digest:\s*({DIGEST})\s*$", run.stdout, re.MULTILINE)
    if not match:
        raise ValueError("registry returned no manifest digest")
    return match[1]


def version_key(text):
    parts = tuple(map(int, text.removeprefix("v").removesuffix("-omnibus").split(".")))
    return parts + (0,) * (4 - len(parts))


def resolve(group):
    site = group[0]
    kind, name, old = site["kind"], site["name"], site["old"]
    repo = "jdx/mise" if name == "mise" else site["repo"].removeprefix("ghcr.io/")
    if not re.fullmatch(REPO, repo):
        raise ValueError("unrecognized upstream repository")
    if kind == "docker":
        return _docker_resolve(site)
    if kind == "git-refs":
        commit = gh(f"repos/{repo}/commits/{site['branch']}")
        sha = commit.get("sha") if isinstance(commit, dict) else None
        if not isinstance(sha, str) or not re.fullmatch(SHA, sha):
            raise ValueError("upstream returned an invalid commit")
        return sha, f"https://github.com/{repo}/compare/{old}...{sha}", {"digest": sha}
    releases = github_releases(repo)
    compatible = []
    for release in releases:
        if release["draft"] or release["prerelease"]:
            continue
        tag = release["tag_name"]
        version = tag.removeprefix("v")
        if site["extract"]:
            m = pattern(site["extract"]).fullmatch(tag)
            if not m:
                continue
            version = m["version"]
        if re.fullmatch(VERSION, version):
            compatible.append((version_key(version), tag, version, release))
    if not compatible:
        raise ValueError("no compatible stable release found")
    _, tag, version, release = max(compatible, key=lambda item: item[0])
    new = ("v" if old.startswith("v") else "") + version.removeprefix("v")
    if old.endswith("-omnibus"):
        new += "-omnibus"
    if version_key(new) < version_key(old):
        raise ValueError("upstream stable release is older than the pinned version")
    extra = {}
    if kind == "github-release-attachments":
        for arch in ("darwin-arm64", "linux-x64"):
            digest = next(
                (
                    a.get("digest", "")
                    for a in release["assets"]
                    if a["name"] == f"packslip-{tag}-{arch}"
                ),
                "",
            )
            if not isinstance(digest, str) or not re.fullmatch(DIGEST, digest):
                raise ValueError(f"missing verified release digest for {arch}")
            extra[arch] = digest.split(":")[1]
    if kind == "github-actions":
        commit = gh(f"repos/{repo}/commits/{tag}")
        sha = commit.get("sha") if isinstance(commit, dict) else None
        if not isinstance(sha, str) or not re.fullmatch(SHA, sha):
            raise ValueError("upstream returned an invalid Action commit")
        extra["digest"] = sha
    return new, f"https://github.com/{repo}/releases/tag/{tag}", extra


def replacements(site, new, metadata):
    match = site["match"]
    metadata = _site_metadata(site, metadata)
    # An optional group that did not match has span (-1, -1); editing there would splice text
    # at the end of the file, so only participating groups yield replacements.
    groups = match.groupdict()
    if "currentValue" in groups:
        value_span = match.span("currentValue")
        if value_span[0] >= 0:
            yield (*value_span, new)
    if "currentDigest" in groups:
        digest_span = match.span("currentDigest")
        if digest_span[0] >= 0:
            key = _digest_key(site)
            if key in metadata:
                yield (*digest_span, metadata[key])


def _target_pin(site, new, metadata):
    """Render the complete expected pin text for one coordinated site."""
    match = site["match"]
    text = match.group(0)
    start = match.start()
    edits = [
        (edit_start - start, edit_end - start, value)
        for edit_start, edit_end, value in replacements(site, new, metadata)
    ]
    for edit_start, edit_end, value in sorted(edits, reverse=True):
        text = text[:edit_start] + value + text[edit_end:]
    return text


def _digest_key(site):
    if site["kind"] == "github-release-attachments":
        # One file (the shared mise installer) holds both platform blocks; the digest's variable names the asset.
        matched = site["match"].group(0)
        return "darwin-arm64" if "MACOS_ARM64" in matched else "linux-x64"
    return "digest"


def _site_metadata(site, metadata):
    """Select metadata resolved for this exact site from a coordinated row."""
    if not isinstance(metadata, dict):
        return {}
    entries = metadata.get("by_site")
    if not isinstance(entries, list):
        return metadata
    identity = _site_identity(site)
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        entry_identity = entry.get("identity")
        if (
            isinstance(entry_identity, (tuple, list))
            and tuple(entry_identity) == identity
            and isinstance(entry.get("metadata"), dict)
        ):
            return entry["metadata"]
    return {}


def _site_identity(site):
    match = site["match"]
    return (
        site["location"],
        site["kind"],
        site["repo"],
        site.get("branch") or "",
        site.get("extract") or "",
        site.get("versioning") or "",
        match.group(0),
    )


def _resolver_groups(group):
    groups = {}
    for site in group:
        key = (
            site["kind"],
            site["repo"],
            site.get("branch"),
            site.get("extract"),
            site.get("versioning"),
        )
        groups.setdefault(key, []).append(site)
    return [
        sorted(groups[key], key=_site_identity)
        for key in sorted(
            groups, key=lambda item: tuple(str(part or "") for part in item)
        )
    ]


def discover(root):
    groups = {}
    for site in sites(root):
        groups.setdefault((site["name"], site["old"]), []).append(site)
    rows = []
    for (name, old), group in sorted(groups.items()):
        group = sorted(group, key=_site_identity)
        row = dict(
            name=name,
            old=old,
            new="",
            url="",
            location=group[0]["location"],
            source="github-action"
            if group[0]["kind"] == "github-actions"
            else "renovate-regex",
            owned_paths=sorted({site["location"] for site in group}),
            site_expectations=sorted(
                (site["location"], site["match"].group(0)) for site in group
            ),
        )
        try:
            resolutions = []
            by_site = []
            for resolver_group in _resolver_groups(group):
                new, url, metadata = resolve(resolver_group)
                resolutions.append((resolver_group[0]["kind"], new, url))
                for site in resolver_group:
                    by_site.append(
                        {
                            "identity": _site_identity(site),
                            "metadata": metadata,
                        }
                    )
            targets = {new for _, new, _ in resolutions}
            if len(targets) != 1:
                detail = ", ".join(f"{kind}={new}" for kind, new, _ in resolutions)
                raise ValueError(
                    f"coordinated pin datasources disagree on target version: {detail}"
                )
            new = next(iter(targets))
            metadata = {"by_site": by_site}
            # Prefer an exact release link when a coordinated group includes one.
            url = next(
                (
                    resolved_url
                    for kind, _, resolved_url in resolutions
                    if kind != "docker" and resolved_url
                ),
                next(
                    (
                        resolved_url
                        for _, _, resolved_url in resolutions
                        if resolved_url
                    ),
                    "",
                ),
            )
            replacements_by_site = [
                (site, *replacement)
                for site in group
                for replacement in replacements(site, new, {"by_site": by_site})
            ]
            changed = any(
                site["match"].string[start:end] != value
                for site, start, end, value in replacements_by_site
            )
            if changed:
                old_ref = old
                new_ref = new
                version_changed = any(
                    site["match"].groupdict().get("currentValue") is not None
                    and any(
                        start == site["match"].span("currentValue")[0]
                        and site["match"].string[start:end] != value
                        for candidate, start, end, value in replacements_by_site
                        if candidate is site
                    )
                    for site in group
                )
                if not version_changed:
                    digest_updates = []
                    for site in group:
                        digest = site["match"].groupdict().get("currentDigest")
                        if digest is None:
                            continue
                        site_metadata = _site_metadata(site, metadata)
                        key = _digest_key(site)
                        new_digest = site_metadata.get(key)
                        if isinstance(new_digest, str) and new_digest != digest:
                            digest_updates.append((digest, new_digest))
                else:
                    digest_updates = []
                if digest_updates:
                    old_ref = ", ".join(
                        sorted({old_digest for old_digest, _ in digest_updates})
                    )
                    new_ref = ", ".join(
                        sorted({new_digest for _, new_digest in digest_updates})
                    )
                update_type = (
                    "digest"
                    if not version_changed
                    or any(kind == "git-refs" for kind, _, _ in resolutions)
                    else ""
                )
                rows.append(
                    dict(
                        row,
                        old=old_ref,
                        new=new_ref,
                        old_pin=old,
                        new_pin=new,
                        url=url,
                        metadata=metadata,
                        pin_sites=[
                            {
                                "path": site["location"],
                                "datasource": site["kind"],
                                "old_pin": site["match"].group(0),
                                "target_pin": _target_pin(site, new, metadata),
                            }
                            for site in group
                        ],
                        datasource=(
                            resolutions[0][0]
                            if len(resolutions) == 1
                            else "coordinated"
                        ),
                        update_type=update_type,
                    )
                )
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            RegistryLookupError,
            subprocess.SubprocessError,
        ) as exc:
            reason = (
                f"upstream lookup failed ({type(exc).__name__})"
                if isinstance(exc, subprocess.SubprocessError)
                else "GHCR tag lookup failed"
                if isinstance(exc, RegistryLookupError)
                else str(exc)
            )
            error_code = (
                "ERR_SUBPROCESS_FAILED"
                if isinstance(exc, subprocess.SubprocessError)
                else "ERR_IO_FAILURE"
                if isinstance(exc, (OSError, RegistryLookupError))
                else "ERR_PRECONDITION_FAILED"
            )
            rows.append(dict(row, status="error", reason=reason, error_code=error_code))
    rows.extend(_unsupported_action_rows(root))
    return rows


def _unsupported_action_rows(root):
    """Report external workflow refs outside the immutable SHA format we resolve."""
    paths = subprocess.check_output(
        ["git", "ls-files", "-z"], cwd=root, env=_git_env()
    ).split(b"\0")
    rows = []
    for raw in paths:
        if not raw:
            continue
        location = os.fsdecode(raw)
        if not re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", location):
            continue
        content = (root / location).read_text()
        supported_starts = {
            match.start() for match in pattern(ACTION).finditer(content)
        }
        for match in ACTION_USE.finditer(content):
            raw_ref = match.group("ref")
            ref = _yaml_action_scalar(raw_ref)
            if ref.startswith("./"):
                continue
            if ref.startswith("docker://"):
                image_ref = ref.removeprefix("docker://")
                if "@" in image_ref:
                    image, version = image_ref.rsplit("@", 1)
                else:
                    slash = image_ref.rfind("/")
                    colon = image_ref.rfind(":")
                    if colon > slash:
                        image, version = image_ref[:colon], image_ref[colon + 1 :]
                    else:
                        image, version = image_ref, ""
                rows.append(
                    dict(
                        name=f"docker://{image}",
                        old=version,
                        new=None,
                        url=None,
                        location=location,
                        source="github-action",
                        status="error",
                        source_status="error",
                        error_code="ERR_PRECONDITION_FAILED",
                        owned_paths=[location],
                        site_expectations=[(location, match.group(0))],
                        reason=(
                            "Docker-based GitHub Action references are unsupported; "
                            "bulk pin resolution does not resolve image tags or digests"
                        ),
                    )
                )
                continue
            if "@" not in ref:
                continue
            if match.start() in supported_starts:
                continue
            name, version = ref.rsplit("@", 1)
            rows.append(
                dict(
                    name=name,
                    old=version,
                    new=None,
                    url=None,
                    location=location,
                    source="github-action",
                    status="error",
                    source_status="error",
                    error_code="ERR_PRECONDITION_FAILED",
                    owned_paths=[location],
                    site_expectations=[(location, match.group(0))],
                    reason=(
                        "unsupported GitHub Action reference; bulk pin resolution requires "
                        "an owner/repo@40-hex-SHA with a dotted version comment"
                    ),
                )
            )
    return rows


def _yaml_action_scalar(value):
    """Remove YAML scalar quoting from a one-line workflow `uses` value."""
    if value.startswith("'") and value.endswith("'") and len(value) >= 2:
        return value[1:-1].replace("''", "'")
    if value.startswith('"') and value.endswith('"'):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return value
        return decoded if isinstance(decoded, str) else value
    return value


def apply(root, row):
    changes = {}
    selected_sites = []
    for site in sites(root):
        if site["name"] == row["name"] and site["old"] == row.get(
            "old_pin", row["old"]
        ):
            selected_sites.append(site)
            changes.setdefault(site["location"], []).extend(
                replacements(site, row.get("new_pin", row["new"]), row["metadata"])
            )
    expected = row.get("site_expectations")
    if expected is not None:
        current = sorted(
            (site["location"], site["match"].group(0)) for site in selected_sites
        )
        if current != sorted(tuple(item) for item in expected):
            raise ValueError("pinned reference changed after discovery")
    if not changes:
        raise ValueError("pinned version changed after discovery")
    for rel, edits in changes.items():
        path = root / rel
        content = path.read_text()
        for a, b, value in sorted(set(edits), reverse=True):
            content = content[:a] + value + content[b:]
        if rel == "tasks/env/doctor" and row["name"] == "mise":
            content = content.replace(
                f"(< {row.get('old_pin', row['old'])})",
                f"(< {row.get('new_pin', row['new'])})",
            )
        path.write_text(content)
