"""Assess evidence for reusing organized NWB labels before placing files."""

from __future__ import annotations

from collections.abc import Sequence
import logging
from pathlib import Path
import re

from ..exceptions import OrganizeImpossibleError

lgr = logging.getLogger(__name__)

IDENTITY_CONTEXTS = ("plain", "ambiguous", "archive")
IDENTITY_FINDINGS = ("conflict", "unverified", "inventory")
IDENTITY_ACTIONS = ("error", "warn")
IdentityRules = Sequence[tuple[str, str, str]]


class IdentityError(OrganizeImpossibleError):
    """An earlier ID conflicts, or evidence about IDs or paths is incomplete."""

    def __init__(
        self, context: str, finding: str, path: Path | None, field: str, message: str
    ) -> None:
        self.context = context
        self.finding = finding
        self.path = path
        self.field = field
        super().__init__(f"[{context} {finding}] {message}")


class IdentityChecks:
    """Keep the first example of each finding, independent of its severity."""

    def __init__(self, rules: IdentityRules, draft: dict[Path, dict] | None) -> None:
        self.draft = draft
        # A replacement and the archived recording can share a path.
        self.independent: set[Path] = set()
        self.matched_archive: set[tuple[Path, str]] = set()
        self.archive_digests: dict[tuple[Path, str], str] = {}
        self._local_digests: dict[Path, str | None] = {}
        self.missing_archive: set[Path] = set()
        self.sources: dict[Path, str] = {}
        self.overlaps: dict[Path, list[tuple[str, dict]]] = {}
        self.missing: set[Path] = set()
        self.actions: dict[tuple[str, str], str] = {}
        for context, finding, action in rules:
            if (
                context not in IDENTITY_CONTEXTS
                or finding not in IDENTITY_FINDINGS
                or action not in IDENTITY_ACTIONS
            ):
                raise ValueError(
                    f"Invalid identity check: {context} {finding} {action}"
                )
            self.actions[context, finding] = action
        self.problems: dict[tuple[str, str, str], IdentityError] = {}

    def inventory(
        self, context: str, root: Path, reason: str, *, local_only: bool = False
    ) -> None:
        """Do not infer completeness from the absence of an ID conflict."""
        advice = ""
        if context == "archive":
            advice = "Check the draft identifier and connection before retrying --force-latest. "
        elif not local_only:
            advice = (
                "If dandiset.yaml identifies a public draft on the production "
                "DANDI Archive, try --allow-archive-lookup to check for missing paths. "
            )
        self.record(
            context,
            "inventory",
            root,
            "paths",
            f"Insufficient inventory evidence for {root}. {reason} "
            f"{advice}Git-annex content can remain dropped.",
        )

    def matches_local(self, path: Path, source: str) -> bool:
        """Check content only when the local ID could fill a gap in the archive."""
        if (path, source) in self.matched_archive:
            return True
        digest = self.archive_digests.get((path, source))
        if not digest or not re.fullmatch(r"[0-9a-f]{64}", digest):
            return False
        if path not in self._local_digests:
            from .digests import get_digest

            try:
                self._local_digests[path] = get_digest(path, "sha256")
            except Exception as exc:
                lgr.warning("Cannot verify the SHA-256 digest of %s: %s", path, exc)
                self._local_digests[path] = None
        return self._local_digests[path] == digest

    def _unknown_archive(
        self, path: Path, source: str, field: str, expected: str, label: str
    ) -> None:
        self.missing_archive.add(path)
        advice = (
            "Check the recording and correct the draft metadata before retrying."
            if source == "public draft"
            else "Use --allow-archive-lookup to check the current draft."
        )
        if path in self.independent:
            advice = (
                "A local file at the same path may be a different recording. " + advice
            )
        self.record(
            "archive",
            "unverified",
            path,
            field,
            f"Cannot verify {field} {expected!r} for {label}. The {source} does "
            f"not provide a single usable ID for {path}. {advice}",
        )

    def compare(
        self,
        path: Path | None,
        local: dict,
        field: str,
        expected: str,
        label: str,
        context: str,
    ) -> None:
        """Check each recording, even when different versions share one path."""
        draft = self.draft.get(path) if self.draft is not None and path else None
        independent = path in self.independent
        evidence = [(context, "local metadata", local)]
        if path and draft is not None:
            evidence.append(("archive", self.sources.get(path, "public draft"), draft))
            evidence.extend(
                ("archive", name, ids) for name, ids in self.overlaps.get(path, ())
            )

        # Check every available ID before trying to fill gaps. Another source
        # may identify the same dropped recording by its verified annex key.
        known = False
        unknown_sources = []
        for source, where, row in evidence:
            actual = row.get(field) if row else None
            if not isinstance(actual, str) or not actual.strip():
                if source == "archive":
                    unknown_sources.append(where)
                continue
            if source != "archive" or (path, where) in self.matched_archive:
                known = True
            if actual != expected:
                self.record(
                    source,
                    "conflict",
                    path,
                    field,
                    f"Conflicting {field} for {label}. The {where} for {path} "
                    f"gives {actual!r}. The incoming ID is {expected!r}. "
                    + (
                        "Use --force-latest to check the current draft. "
                        if source == "archive" and where != "public draft"
                        else ""
                    )
                    + "Check the existing recording and its location. Correct the "
                    "metadata or choose a distinct label before grouping these files.",
                )
        if path and draft is not None:
            # The draft alone can identify an archive-only path or a matched
            # link. A replacement still needs an ID from its own local metadata.
            shared = not independent and not self.overlaps.get(path)
            for where in unknown_sources:
                if known and (shared or self.matches_local(path, where)):
                    continue
                self._unknown_archive(path, where, field, expected, label)
            if not independent:
                return
        if known:
            return
        if path:
            self.missing.add(path)
        if independent:
            detail = "Archive metadata cannot identify this local file by path alone."
        elif self.draft is not None:
            detail = "No matching public draft evidence was available."
        else:
            detail = (
                "The public draft was not checked. For a public draft on the "
                "production DANDI Archive, --allow-archive-lookup can check "
                "dropped SHA-256 links."
            )
        reason = (
            f"using {path}. Insufficient evidence. Restore the recording and "
            "check its original ID. "
            if path
            else "because the folder contains no direct NWB recordings. "
            "Check the remaining files and confirm which subject the folder "
            "belongs to before reusing it. "
        )
        self.record(
            context,
            "unverified",
            path,
            field,
            f"Cannot verify {field} {expected!r} for {label} {reason}{detail}",
        )

    def record(
        self, context: str, finding: str, path: Path | None, field: str, message: str
    ) -> None:
        key = (context, finding, field)
        if key not in self.problems:
            self.problems[key] = IdentityError(context, finding, path, field, message)

    def _blocks(self, problem: IdentityError) -> bool:
        return self.actions.get((problem.context, problem.finding), "error") == "error"

    def blocked(self) -> bool:
        """Skip remote work on a hard local failure, but finish local ID checks."""
        return any(self._blocks(problem) for problem in self.problems.values())

    def finish(self) -> None:
        # Do not let an unreadable file hide a confirmed conflict later in the folder.
        errors = []
        for problem in self.problems.values():
            if self._blocks(problem):
                errors.append(problem)
            else:
                lgr.warning("%s", problem)
        if errors:
            errors.sort(
                key=lambda p: ("conflict", "inventory", "unverified").index(p.finding)
            )
            first = errors[0]
            if len(errors) > 1:
                first.args = ("\n".join(map(str, errors)),)
            raise first
