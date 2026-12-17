"""Keep complete public subject searches separate from unpublished local paths."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
from pathlib import Path
import re

from fasteners import InterProcessLock

from . import manifest
from .organize import DraftInventoryError, draft_identifier, draft_identity
from ..exceptions import OrganizeImpossibleError


def recording_path(path: str) -> bool:
    """Restrict archive evidence to direct recordings with safe relative paths."""
    folder, _, name = path.partition("/")
    return (
        folder.startswith("sub-")
        and "/" not in name
        and name.endswith(".nwb")
        and "\\" not in path
        and "\0" not in path
    )


@dataclass
class Checkout:
    """One working directory, independent of the shared public manifest cache."""

    identifier: str
    path: Path
    key: list
    local: set[str] = field(default_factory=set)
    searches: dict[str, dict] = field(default_factory=dict)
    problem: str | None = None
    # Only this invocation can acknowledge missing paths. Keep them in the
    # saved inventory until all placements have succeeded.
    removals: frozenset[str] = frozenset()
    preview: bool = False

    def check_removals(
        self, root: Path, git_paths: set[str], subjects: set[str]
    ) -> None:
        """Accept only exact, previously recorded, absent paths outside Git."""
        if self.problem:
            raise OrganizeImpossibleError(
                f"Cannot use --acknowledge-removal. {self.problem}"
            )
        for relative in sorted(self.removals):
            error = f"Cannot use --acknowledge-removal for {relative!r}."
            if relative in git_paths:
                raise OrganizeImpossibleError(
                    f"{error} Git still tracks this path. Restore it or commit "
                    "its removal first."
                )
            if relative not in self.local:
                raise OrganizeImpossibleError(
                    f"{error} Specify an exact path from this local inventory, "
                    "relative to the Dandiset root."
                )
            if subject_key(relative) not in subjects:
                raise OrganizeImpossibleError(
                    f"{error} This run does not check that subject. Include "
                    "the option when adding a recording for that subject."
                )
            try:
                (root / relative).lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise OrganizeImpossibleError(
                    f"{error} Cannot verify that the recording is absent ({exc})."
                ) from exc
            raise OrganizeImpossibleError(
                f"{error} The path still exists. A dropped git-annex link "
                "counts as a recording."
            )

    def read(self) -> None:
        try:
            state = manifest.read_json(self.path)
        except FileNotFoundError:
            return
        if state["key"] != self.key:
            raise ValueError("Wrong Dandiset or checkout")
        local = state["local"]
        searches = state["searches"]
        if not isinstance(local, list) or not isinstance(searches, dict):
            raise ValueError("Invalid inventory")
        if not all(isinstance(p, str) and recording_path(p) for p in local):
            raise ValueError("Invalid local path")
        for search in searches.values():
            if (
                not isinstance(search, dict)
                or not isinstance(search.get("records"), dict)
                or not isinstance(search.get("baseline"), (str, type(None)))
                or any(
                    not recording_path(p)
                    or not isinstance(md, dict)
                    or md.get("path") != p
                    for p, md in search["records"].items()
                )
            ):
                raise ValueError("Invalid saved subject search")
        self.local = set(local)
        self.searches = searches
        if os.getenv("DANDI_CACHE", os.getenv("FSCACHER_CACHE")) == "clear":
            self.searches = {}

    def save(self) -> None:
        # A warning must not silently replace a damaged or inaccessible record.
        if self.problem:
            return
        try:
            manifest.write_json(
                self.path,
                dict(
                    key=self.key,
                    local=sorted(self.local),
                    searches=self.searches,
                ),
            )
        except (OSError, ValueError) as exc:
            raise DraftInventoryError(
                f"Cannot save the local recording inventory at {self.path}. "
                "Check the cache directory and available disk space."
            ) from exc

    @contextmanager
    def placing(self, root: Path, targets: set[str]) -> Iterator[None]:
        # Reserve intended additions before writing. A process crash leaves
        # a missing path to investigate instead of losing track of a copy.
        added = targets - self.local
        self.local.update(added)
        self.save()
        try:
            yield
        except BaseException:
            self.local.difference_update(
                rel for rel in added if not os.path.lexists(root / rel)
            )
            self.save()
            raise
        if self.removals:
            # A new recording may have taken the same path.
            self.local.difference_update(self.removals - targets)
            self.save()

    def remember(
        self, subject: str, baseline: str | None, records: dict[str, dict]
    ) -> None:
        """Replace a search only once every page has passed validation."""
        if os.getenv("DANDI_CACHE", os.getenv("FSCACHER_CACHE")) != "ignore":
            self.searches[subject] = dict(baseline=baseline, records=records)


@contextmanager
def checkout(
    root: Path,
    *,
    required: bool,
    removals: frozenset[str] = frozenset(),
    preview: bool = False,
) -> Iterator[Checkout | None]:
    """Serialize changes to the local inventory through the end of placement."""
    try:
        identifier = draft_identifier(root)
    except DraftInventoryError as exc:
        if removals:
            raise OrganizeImpossibleError(
                "Cannot use --acknowledge-removal without a local inventory "
                f"for a registered public DANDI draft. {exc}"
            ) from exc
        if required:
            raise
        yield None
        return

    stat = root.stat()
    key = [identifier, str(root.resolve()), stat.st_dev, stat.st_ino]
    digest = sha256(json.dumps(key).encode()).hexdigest()
    path = manifest.cache_dir() / f"checkout-v1-{digest}.json"
    state = Checkout(identifier, path, key, removals=removals, preview=preview)
    lock = InterProcessLock(str(path.with_suffix(".lock")))
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        acquired = lock.acquire(timeout=10)
    except OSError as exc:
        state.problem = f"Cannot open the local recording inventory at {path}: {exc}"
        yield state
        return

    if not acquired:
        raise OrganizeImpossibleError(
            f"Another organizer may be changing {root}. Wait for it to finish and retry."
        )
    try:
        try:
            state.read()
        except (KeyError, TypeError, ValueError, OSError) as exc:
            state.problem = (
                f"Cannot verify the local recording inventory at {path} ({exc}). "
                "Reconcile unpublished files before clearing this record."
            )
        yield state
    finally:
        lock.release()


def archive_ids(metadata: dict) -> dict[str, str]:
    """Retain usable IDs even if a different relation is malformed."""
    ids = {}
    for relation in ("wasAttributedTo", "wasGeneratedBy", "wasDerivedFrom"):
        try:
            ids.update(draft_identity({relation: metadata.get(relation)}))
        except OrganizeImpossibleError:
            continue
    return ids


def signature(records: dict[str, dict]) -> str:
    """Ignore unrelated changes to other subjects or publication metadata."""
    data = {
        path: (md.get("identifier"), md.get("digest"), archive_ids(md))
        for path, md in records.items()
    }
    return sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def sanitize_label(value: str) -> str:
    return re.sub(r"[^0-9a-zA-Z+]", "+", value)


def subject_key(relative: str) -> str:
    return sanitize_label(relative.partition("/")[0][4:]).lower()


def search(
    identifier: str,
    subject: str,
    fetch: Callable[[str, str], Iterator[tuple[str, dict | None]]],
    results: dict[str, dict],
) -> None:
    """Validate a subject search while keeping conflicts on completed pages."""
    for path, md in fetch(identifier, subject):
        if not path.startswith("sub-") or subject_key(path) != subject:
            continue
        if path.count("/") != 1 or not path.endswith(".nwb"):
            continue
        if not recording_path(path) or path in results:
            raise DraftInventoryError(f"Invalid public draft path {path!r}.")
        if md is None:
            md = {"path": path}
        if not isinstance(md, dict) or md.get("path") != path:
            raise DraftInventoryError(
                f"Cannot verify the draft metadata path for {path!r}."
            )
        results[path] = manifest.project(md)


@dataclass
class Listing:
    """Retain overlapping evidence until a complete live search replaces it."""

    records: dict[str, list[tuple[str, dict]]] = field(default_factory=dict)
    problem: str | None = None

    def include(self, source: str, rows: dict[str, dict]) -> None:
        for path, md in rows.items():
            self.records.setdefault(path, []).append((source, md))


@dataclass
class PublicInventory:
    """Share one manifest and at most one search per subject across a batch."""

    state: Checkout
    allow_lookup: bool
    force_latest: bool
    fetch: Callable[[str, str], Iterator[tuple[str, dict | None]]]
    requested: set[str] = field(default_factory=set)
    searched: dict[str, Listing] = field(default_factory=dict)
    _snapshot: manifest.Manifest | None = None
    _subjects: dict[str, dict[str, dict]] | None = None

    def prepare(self, subjects: set[str]) -> None:
        if self._subjects is not None:
            return
        # A forced search only needs the previous S3 object as a baseline.
        self._snapshot = manifest.load_manifest(
            self.state.identifier, offline=self.force_latest
        )
        self._subjects = {}
        if self._snapshot is not None:
            for path, md in self._snapshot.records.items():
                key = subject_key(path)
                if key in subjects:
                    self._subjects.setdefault(key, {})[path] = md

    def listing(self, subject: str, *, need_coverage: bool) -> Listing | None:
        """Resolve coverage without treating an unchanged ETag as draft freshness."""
        if subject in self.searched:
            return self.searched[subject]
        assert self._subjects is not None
        records = self._subjects.get(subject, {})
        saved = self.state.searches.get(subject)
        if os.getenv("DANDI_CACHE", os.getenv("FSCACHER_CACHE")) == "ignore":
            saved = None
        baseline = (
            signature(records)
            if self._snapshot and (saved or self.force_latest or self.allow_lookup)
            else None
        )
        evidence = Listing()
        use_manifest = self._snapshot is not None
        if saved is not None:
            prior = saved["records"]
            if self._snapshot is None or saved["baseline"] == baseline:
                # The unchanged object may still predate our live search.
                use_manifest = False
                evidence.include("saved public draft search", prior)
            elif signature(prior) == baseline:
                # S3 has caught up. A later change, even back to the original
                # baseline, must be assessed as a new snapshot.
                del self.state.searches[subject]
            else:
                saved["baseline"] = None
                evidence.include("saved public draft search", prior)
                evidence.problem = (
                    f"The saved subject search and changed manifest disagree for sub-{subject}. "
                    "Use --force-latest to check the current draft."
                )
        if use_manifest and self._snapshot:
            source = (
                "saved public draft manifest"
                if self._snapshot.cached
                else "public draft manifest"
            )
            evidence.include(source, records)

        covered = saved is not None or self._snapshot is not None
        if self.force_latest or (
            self.allow_lookup
            and (
                subject in self.requested
                or evidence.problem
                or (need_coverage and not covered)
            )
        ):
            current: dict[str, dict] = {}
            try:
                search(self.state.identifier, subject, self.fetch, current)
            except DraftInventoryError as exc:
                evidence.problem = str(exc)
                evidence.include("partial public draft search", current)
            else:
                self.state.remember(subject, baseline, current)
                evidence = Listing()
                evidence.include("public draft", current)
            self.searched[subject] = evidence
            return evidence
        return evidence if covered else None
