"""Local Git inventory for partially checked out Dandisets."""

from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path
import subprocess
from typing import NamedTuple

from ..consts import dandiset_metadata_file
from ..exceptions import OrganizeImpossibleError


class GitInventory(NamedTuple):
    paths: set[str]
    committed: bool
    unresolved: frozenset[str] = frozenset()
    #: Paths in the index but absent from HEAD can disappear on unstage.
    staged: frozenset[str] = frozenset()


def git_inventory(root: Path) -> GitInventory:
    """Include paths in HEAD as well as the index, without fetching objects."""
    git = root / ".git"
    if not (git.is_file() or (git / "index").is_file() or (git / "HEAD").is_file()):
        return GitInventory(set(), False)

    # Ignore inherited repository settings, including when called by a hook.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_OPTIONAL_LOCKS="0")

    def read(*args: str) -> bytes:
        return subprocess.check_output(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "--git-dir=.git",
                "--work-tree=.",
                *args,
            ],
            cwd=root,
            env=env,
            stderr=subprocess.PIPE,
        )

    pattern = ":(top,glob)sub-*/*.nwb"
    try:
        args = ("ls-files", "--cached", "-t", "-z")
        scope = ("--", pattern, dandiset_metadata_file, ".dandi")
        unborn = False
        try:
            # --with-tree also includes paths staged for deletion.
            rows = read(*args, "--with-tree=HEAD", *scope)
        except subprocess.CalledProcessError:
            # Only an unborn branch can use the index alone. An unreadable
            # tree must never silently degrade to a path list without HEAD.
            head = subprocess.run(
                ["git", "--git-dir=.git", "rev-parse", "--verify", "--quiet", "HEAD"],
                cwd=root,
                env=env,
                capture_output=True,
            )
            if head.returncode != 1:
                raise
            rows = read(*args, *scope)
            unborn = True
            committed = False
        else:
            index = git / "index"
            if git.is_file():
                index = root / os.fsdecode(
                    read("rev-parse", "--git-path", "index").rstrip(b"\n")
                )
            committed = index.is_file()
        paths = set()
        unresolved = set()
        for row in rows.split(b"\0"):
            if not row:
                continue
            tag, _, path = row.partition(b" ")
            name = os.fsdecode(path)
            # A partial checkout can omit the very metadata that identifies
            # this project as an existing Dandiset.
            if name == dandiset_metadata_file or name.startswith(".dandi/"):
                if not (root / name).exists() or tag == b"M":
                    committed = False
                continue
            if tag == b"M":
                unresolved.add(name)
            paths.add(name)
        if unborn or not paths:
            staged = frozenset(paths)
        else:
            # A renamed destination counts as an addition. An unresolved
            # path may also exist only in the index, so check its HEAD mode.
            changes = read(
                "diff-index",
                "--cached",
                "--no-renames",
                "--raw",
                "--diff-filter=AU",
                "-z",
                "HEAD",
                "--",
                pattern,
            )
            # Each raw record has a status header and a NUL-delimited path.
            # A zero source mode means HEAD contains no entry for this path.
            fields = iter(changes.split(b"\0")[:-1])
            staged = frozenset(
                os.fsdecode(path)
                for header, path in zip(fields, fields, strict=True)
                if header.startswith(b":000000 ")
            )
            paths.update(staged)
        return GitInventory(paths, committed, frozenset(unresolved), staged)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise OrganizeImpossibleError(
            f"Cannot check Git for missing recordings under {root} ({exc}). "
            "Check that Git is installed and that git ls-files and git diff-index "
            "can read this checkout."
        ) from exc


def tracked_nwb_paths(root: Path) -> Iterator[str]:
    """Yield paths in the local snapshot, including sparse or staged deletions."""
    yield from sorted(git_inventory(root).paths)
