"""Resolve Action and Renovate regex pins from their upstream repositories."""

import json
import os
import re
import subprocess

import deps_bulk_policy as policy

SHA = r"[0-9a-f]{40}"
DIGEST = r"sha256:[0-9a-f]{64}"
VERSION = r"v?[0-9]+(?:\.[0-9]+){1,3}"
REPO = r"[\w.-]+/[\w.-]+"
CORE = "ghcr.io/jdx/mise"
ACTION = rf"^\s*(?:-\s+)?uses:\s+(?<depName>{REPO})@(?<currentDigest>{SHA})[ \t]+#\s*(?<currentValue>{VERSION})[ \t]*$"


def pattern(expr):
    return re.compile(re.sub(r"\(\?<([A-Za-z]+)>", r"(?P<\1>", expr), re.MULTILINE)


def sites(root):
    paths = subprocess.check_output(["git", "ls-files", "-z"], cwd=root).split(b"\0")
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
                    )


def gh(path):
    result = subprocess.run(
        ["gh", "api", path],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=35,
        check=True,
    )
    return json.loads(result.stdout)


def image_digest(ref):
    run = subprocess.run(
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
    if kind == "git-refs":
        sha = gh(f"repos/{repo}/commits/{site['branch']}")["sha"]
        if not re.fullmatch(SHA, sha):
            raise ValueError("upstream returned an invalid commit")
        return sha, f"https://github.com/{repo}/compare/{old}...{sha}", {"digest": sha}
    releases = gh(f"repos/{repo}/releases?per_page=50")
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
    if old != new and kind == "github-release-attachments":
        for arch in ("darwin-arm64", "linux-x64"):
            digest = next(
                (
                    a.get("digest", "")
                    for a in release["assets"]
                    if a["name"] == f"packslip-{tag}-{arch}"
                ),
                "",
            )
            if not re.fullmatch(DIGEST, digest or ""):
                raise ValueError(f"missing verified release digest for {arch}")
            extra[arch] = digest.split(":")[1]
    if kind == "github-actions":
        sha = gh(f"repos/{repo}/commits/{tag}")["sha"]
        if not re.fullmatch(SHA, sha):
            raise ValueError("upstream returned an invalid Action commit")
        extra["digest"] = sha
    elif any(s["kind"] == "docker" for s in group):
        image = CORE if name == "mise" else name
        extra["digest"] = image_digest(f"{image}:{new}")
    return new, f"https://github.com/{repo}/releases/tag/{tag}", extra


def replacements(site, new, metadata):
    match = site["match"]
    if "currentValue" in match.groupdict():
        yield (*match.span("currentValue"), new)
    if "currentDigest" in match.groupdict():
        if site["kind"] == "github-release-attachments":
            key = "darwin-arm64" if site["location"] == "tasks/vm/up" else "linux-x64"
        else:
            key = "digest"
        if key in metadata:
            yield (*match.span("currentDigest"), metadata[key])


def discover(root):
    groups = {}
    for site in sites(root):
        groups.setdefault((site["name"], site["old"]), []).append(site)
    rows = []
    for (name, old), group in groups.items():
        row = dict(
            name=name,
            old=old,
            new="",
            url="",
            location=group[0]["location"],
            source="github-action"
            if group[0]["kind"] == "github-actions"
            else "renovate-regex",
        )
        try:
            new, url, metadata = resolve(group)
            changed = any(
                s["match"].string[a:b] != value
                for s in group
                for a, b, value in replacements(s, new, metadata)
            )
            if changed:
                # Retagged actions and images can change without a release version
                # change. Report the immutable references that will actually move.
                old_ref = old
                new_ref = new
                if old == new and "digest" in metadata:
                    old_ref = ", ".join(
                        sorted(
                            {
                                s["match"].group("currentDigest")
                                for s in group
                                if s["match"].groupdict().get("currentDigest")
                            }
                        )
                    )
                    new_ref = metadata["digest"]
                rows.append(
                    dict(
                        row,
                        old=old_ref,
                        new=new_ref,
                        old_pin=old,
                        new_pin=new,
                        url=url,
                        metadata=metadata,
                        datasource=group[0]["kind"],
                        update_type="digest"
                        if group[0]["kind"] == "git-refs" or old == new
                        else "",
                    )
                )
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            reason = (
                f"upstream lookup failed ({type(exc).__name__})"
                if isinstance(exc, subprocess.SubprocessError)
                else str(exc)
            )
            rows.append(dict(row, status="error", reason=reason))
    return rows


def apply(root, row):
    changes = {}
    for site in sites(root):
        if site["name"] == row["name"] and site["old"] == row.get(
            "old_pin", row["old"]
        ):
            changes.setdefault(site["location"], []).extend(
                replacements(site, row.get("new_pin", row["new"]), row["metadata"])
            )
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
