"""Assess evidence for reusing organized NWB labels before placing files."""

from __future__ import annotations

from collections.abc import Sequence
import logging
from pathlib import Path

from ..exceptions import OrganizeImpossibleError

lgr = logging.getLogger(__name__)

IDENTITY_CONTEXTS = ("plain", "ambiguous", "archive")
IDENTITY_FINDINGS = ("conflict", "unverified")
IDENTITY_ACTIONS = ("error", "warn")
IdentityRules = Sequence[tuple[str, str, str]]


class IdentityError(OrganizeImpossibleError):
    """An earlier ID conflicts with the new one or cannot be established."""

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

    def compare(
        self,
        path: Path | None,
        local: dict,
        field: str,
        expected: str,
        label: str,
        context: str,
    ) -> None:
        """Check both sources when a dropped link has a cache hit and a draft match."""
        draft = self.draft.get(path) if self.draft is not None and path else None
        known = False
        for source, row in ((context, local), ("archive", draft)):
            if not row:
                continue
            actual = row.get(field)
            if not isinstance(actual, str) or not actual.strip():
                continue
            known = True
            if actual != expected:
                where = "public draft" if source == "archive" else "local metadata"
                self._record(
                    source,
                    "conflict",
                    path,
                    field,
                    f"Conflicting {field} for {label}. The {where} for {path} "
                    f"gives {actual!r}. The incoming ID is {expected!r}. "
                    "Check the existing recording and its location. Correct the "
                    "metadata or choose a distinct label before grouping these files.",
                )
        if known:
            return
        if draft is not None:
            context = "archive"
            detail = "The public draft does not provide a single usable ID."
        elif self.draft is not None:
            detail = "No matching public draft evidence was available."
        else:
            detail = (
                "The public draft was not checked. For a public Dandiset, "
                "--archive-lookup can check dropped SHA-256 links."
            )
        where = str(path) if path else "the empty folder"
        self._record(
            context,
            "unverified",
            path,
            field,
            f"Cannot verify {field} {expected!r} for {label} using {where}. "
            "Insufficient evidence. Restore the recording and check its original ID. "
            + detail,
        )

    def _record(
        self, context: str, finding: str, path: Path | None, field: str, message: str
    ) -> None:
        key = (context, finding, field)
        if key not in self.problems:
            self.problems[key] = IdentityError(context, finding, path, field, message)

    def finish(self) -> None:
        # Do not let an unreadable file hide a confirmed conflict later in the folder.
        errors = []
        for problem in self.problems.values():
            if self.actions.get((problem.context, problem.finding)) == "warn":
                lgr.warning("%s", problem)
            else:
                errors.append(problem)
        if errors:
            errors.sort(key=lambda p: p.finding != "conflict")
            first = errors[0]
            if len(errors) > 1:
                first.args = ("\n".join(map(str, errors)),)
            raise first
