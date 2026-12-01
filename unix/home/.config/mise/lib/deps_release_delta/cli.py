"""Cyclopts-backed CLI entrypoint for `mise run deps:release-delta`."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated

import cyclopts
import orjson

from deps_release_delta.collector import (
    DeltaError,
    collect_release_delta,
    mark_reviewed,
)
from dotfiles_py.generated.deps_release_delta_schema import ReleaseDeltaResponse


def _emit_json(resp: ReleaseDeltaResponse) -> None:
    sys.stdout.write(orjson.dumps(resp.model_dump(mode="json")).decode("utf-8") + "\n")


def _emit_text(resp: ReleaseDeltaResponse) -> None:
    s = resp.summary
    sys.stdout.write(
        f"deps:release-delta tools={s.tools} with_delta={s.with_delta} "
        f"releases={s.releases} breaking_lines={s.breaking_lines} "
        f"errors={s.errors_count} offline={resp.offline}\n"
    )
    for item in resp.items:
        pin = f" pinned={item.pinned}" if item.pinned else ""
        bump = " needs-bump" if item.needs_bump else ""
        trunc = " truncated" if item.truncated else ""
        err = f" error={item.error}" if item.error else ""
        sys.stdout.write(
            f"  [{item.status.value}] {item.id}: reviewed={item.last_reviewed} "
            f"latest={item.latest or '?'}{pin}{bump}{trunc}{err}\n"
        )
        for rel in item.releases:
            sys.stdout.write(
                f"    {rel.tag} breaking={len(rel.breaking)} "
                f"prs={len(rel.pr_links)} hits={len(rel.keyword_hits)}\n"
            )


def _build_app() -> cyclopts.App:
    app = cyclopts.App(
        name="deps-release-delta",
        help="Upstream releases newer than last_reviewed, mapped to repo files.",
        version_flags=(),
    )

    @app.default
    def delta_cmd(
        *,
        repo: Annotated[Path | None, cyclopts.Parameter(name="--repo")] = None,
        tool: Annotated[str | None, cyclopts.Parameter(name="--tool")] = None,
        from_version: Annotated[str | None, cyclopts.Parameter(name="--from")] = None,
        json_out: Annotated[
            bool, cyclopts.Parameter(name="--json", negative="")
        ] = False,
        mark: Annotated[
            bool, cyclopts.Parameter(name="--mark-reviewed", negative="")
        ] = False,
        fixture_dir: Annotated[
            Path | None, cyclopts.Parameter(name="--fixture-dir")
        ] = None,
        through: Annotated[str | None, cyclopts.Parameter(name="--through")] = None,
        include_prerelease: Annotated[
            bool, cyclopts.Parameter(name="--include-prerelease", negative="")
        ] = False,
    ) -> int:
        """Collect release notes newer than each tool's last reviewed version."""
        if mark and from_version:
            sys.stderr.write(
                "deps:release-delta: --mark-reviewed cannot combine with --from\n"
            )
            return 2
        if through and not (mark and tool):
            sys.stderr.write(
                "deps:release-delta: --through needs --mark-reviewed and --tool\n"
            )
            return 2
        if mark and (include_prerelease or fixture_dir):
            sys.stderr.write(
                "deps:release-delta: --mark-reviewed cannot combine with "
                "--include-prerelease or --fixture-dir\n"
            )
            return 2
        root = (repo or Path.cwd()).resolve()
        resp = collect_release_delta(
            root,
            tool_ids=[tool] if tool else None,
            from_version=from_version,
            fixture_dir=fixture_dir,
            include_prerelease=include_prerelease,
        )
        if mark:
            if resp.rc != 0:
                sys.stderr.write(
                    "deps:release-delta: refusing --mark-reviewed: the run had errors\n"
                )
                return 2
            newest = {
                i.id: i.latest
                for i in resp.items
                if i.releases and i.latest and not i.truncated
            }
            if through:
                # Mark only the version the reviewer read, never a release that
                # landed after the sweep started.
                for i in resp.items:
                    if i.truncated:
                        sys.stderr.write(
                            f"deps:release-delta: {i.id} truncated; "
                            "refusing --through, nothing marked\n"
                        )
                        return 2
                    if not any(r.version == through for r in i.releases):
                        sys.stderr.write(
                            f"deps:release-delta: {through} is not in the "
                            f"{i.id} delta; nothing marked\n"
                        )
                        return 2
                    newest[i.id] = through
            for i in resp.items:
                if i.truncated:
                    sys.stderr.write(
                        f"deps:release-delta: {i.id} truncated, not marked; "
                        "review the gap, then edit last_reviewed by hand\n"
                    )
            try:
                mark_reviewed(root, newest)
            except (DeltaError, OSError) as exc:
                sys.stderr.write(f"deps:release-delta: {exc}\n")
                return 2
        if json_out:
            _emit_json(resp)
        else:
            _emit_text(resp)
        return resp.rc

    return app


def main(argv: Sequence[str] | None = None) -> int:
    app = _build_app()
    result = app(argv, result_action="return_value")
    return result if isinstance(result, int) else 0


if __name__ == "__main__":
    raise SystemExit(main())
