"""Fail closed unless a GHCR container package exists with exactly the expected visibility (G26).

A package first created by GITHUB_TOKEN from a public repository's workflow is created PUBLIC
(ghcr dotfiles-v2-buildcache, run 47347706731), so a publishing workflow must never create one
implicitly and must check the package before and after each push. A missing package (404) or an
unreadable one is an error, never a pass.

Same command shape as G17's `ci_cache_leak_scan.py visibility` (wt/g17-scan-before-publish), so the
two can converge into one helper:

    GITHUB_TOKEN=... python3 -I -B tasks/py/ghcr_visibility.py visibility \
        --package ghcr.io/<owner>/<package> --expect private

Stdlib only. Exit 0 when the visibility matches, 1 otherwise, 2 on usage errors.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.request

API = "https://api.github.com"
_PACKAGE_RE = re.compile(
    r"^ghcr\.io/(?P<owner>[A-Za-z0-9-]+)/(?P<name>[a-z0-9][a-z0-9._-]*)$"
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


def read_visibility(owner: str, name: str, token: str) -> str | None:
    """The package's `visibility` field; raises urllib.error.HTTPError on any non-2xx answer."""
    request = urllib.request.Request(
        f"{API}/users/{owner}/packages/container/{name}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "dotfiles-v2-ghcr-visibility",
        },
    )
    opener = urllib.request.build_opener(_NoRedirect)
    with opener.open(request, timeout=30) as response:
        body = json.loads(response.read() or b"null")
    seen = body.get("visibility") if isinstance(body, dict) else None
    return seen if isinstance(seen, str) else None


def visibility(package: str, expect: str, token: str) -> int:
    m = _PACKAGE_RE.match(package)
    if m is None or expect not in ("private", "public") or not token:
        sys.stderr.write(
            "visibility needs --package ghcr.io/<owner>/<package>, --expect private|public "
            "and GITHUB_TOKEN\n"
        )
        return 2
    name = m.group("name")
    try:
        seen = read_visibility(m.group("owner"), name, token)
    except urllib.error.HTTPError as exc:
        sys.stderr.write(
            f"package {name} could not be read (HTTP {exc.code}); it must already exist with "
            f"visibility {expect}; refusing to publish\n"
        )
        return 1
    except (
        OSError,
        http.client.HTTPException,
        ValueError,
    ) as exc:  # URLError and timeouts are OSError
        sys.stderr.write(
            f"package {name} could not be read ({exc}); refusing to publish\n"
        )
        return 1
    sys.stdout.write(f"package {name}: visibility {seen}, expected {expect}\n")
    if seen != expect:
        sys.stderr.write(
            f"package {name} is {seen}, expected {expect}; refusing to publish\n"
        )
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    vis = sub.add_parser(
        "visibility", help="fail unless a package has the expected visibility"
    )
    vis.add_argument("--package", required=True, help="ghcr.io/<owner>/<package>")
    vis.add_argument("--expect", required=True, choices=("private", "public"))
    args = parser.parse_args(argv)
    return visibility(args.package, args.expect, os.environ.get("GITHUB_TOKEN", ""))


if __name__ == "__main__":
    raise SystemExit(main())
