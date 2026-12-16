"""Local Git inventory for partially checked out Dandisets."""

from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path
import subprocess

from ..exceptions import OrganizeImpossibleError


def tracked_nwb_paths(root: Path) -> Iterator[str]:
    """Yield indexed subject recordings, including paths omitted by sparse checkout."""
    git = root / ".git"
    if not (git.is_file() or (git / "index").is_file()):
        return

    # Use this checkout's own index, even when invoked from a Git hook.
    # Expanding a sparse index must never fetch missing trees.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_OPTIONAL_LOCKS="0")
    try:
        paths = subprocess.check_output(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "--git-dir=.git",
                "--work-tree=.",
                "ls-files",
                "--cached",
                "-z",
                "--",
                ":(top,glob)sub-*/*.nwb",
            ],
            cwd=root,
            env=env,
            stderr=subprocess.PIPE,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise OrganizeImpossibleError(
            f"Cannot check Git for missing recordings under {root} ({exc}). "
            "Check that Git is installed and that git ls-files works in this "
            "checkout, or organize against a complete local copy."
        ) from exc
    for path in paths.split(b"\0"):
        if path:
            yield os.fsdecode(path)
