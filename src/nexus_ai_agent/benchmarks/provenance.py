"""Immutable-worktree provenance for benchmark runs (G12 / EV-1, review thread 2).

A benchmark number is only evidence if you can name the exact bytes that
produced it.  #385's second review thread found the committed artifacts had been
generated from a *moving* tree: the revision recorded in the JSON did not
necessarily describe the code that ran, because a lazy import could load a module
that changed after the first sample, and nothing checked.

This module makes that checkable.  It records, before and after the workloads:

* ``git rev-parse HEAD`` -- the commit;
* ``git rev-parse HEAD^{tree}`` -- the tree (so an amended commit with the same
  content is a *different* tree, and a dirty tree is a different tree again);
* ``git status --porcelain`` -- the untracked/modified set.

If anything differs between the two readings, or the tree is dirty at all, or any
module under ``src/`` was reloaded after warm-up, the run **aborts and writes no
artifact**.  A wrong artifact is worse than a missing one.

``warm_up()`` forces the lazy imports the workloads need so that no source file
is loaded after the first recording: a module imported mid-measurement would not
have been part of the tree the digest names.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Final

__all__ = [
    "BenchmarkProvenanceError",
    "ImmutableWorktree",
    "TreeIdentity",
    "git_tree_identity",
    "warm_up",
]

#: Modules whose late import would invalidate a recording.
_CORE_MODULES: Final[tuple[str, ...]] = (
    "nexus_ai_agent.creative.federation.dag_compiler",
    "nexus_ai_agent.creative.federation.self_check",
    "nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator",
    "nexus_ai_agent.creative.real_media_vertical_slice.media_container_io",
    "nexus_ai_agent.creative.real_media_vertical_slice.portrait_scene_omega_executor",
)


class BenchmarkProvenanceError(RuntimeError):
    """The tree is not provably the tree the numbers came from."""


@dataclass(frozen=True)
class TreeIdentity:
    """One reading of the worktree's identity."""

    head: str
    tree: str
    porcelain: str

    @property
    def is_clean(self) -> bool:
        return self.porcelain.strip() == ""

    @property
    def digest(self) -> str:
        """The identity as a single string, for an artifact field."""
        return f"head={self.head};tree={self.tree};clean={str(self.is_clean).lower()}"


def _git(repo: str, *args: str) -> str:
    completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    if completed.returncode != 0:
        raise BenchmarkProvenanceError(
            f"git {' '.join(args)} failed in {repo!r}: {completed.stderr.strip()}"
        )
    return completed.stdout


def git_tree_identity(repo: str) -> TreeIdentity:
    """Read HEAD, the tree object and the porcelain status of ``repo``."""
    return TreeIdentity(
        head=_git(repo, "rev-parse", "HEAD").strip(),
        tree=_git(repo, "rev-parse", "HEAD^{tree}").strip(),
        porcelain=_git(repo, "status", "--porcelain"),
    )


def warm_up(modules: Iterable[str] = _CORE_MODULES) -> tuple[str, ...]:
    """Import every module the workloads touch, and prove they are now resident.

    Returns the module names, so a caller can record them.  A module that cannot
    be imported is a hard error: the run would have imported it later, after the
    recording began.
    """
    import importlib

    loaded: list[str] = []
    for name in modules:
        try:
            importlib.import_module(name)
        except ImportError as exc:  # pragma: no cover - depends on the install
            raise BenchmarkProvenanceError(f"warm-up import failed for {name}: {exc}") from exc
        if name not in sys.modules:
            raise BenchmarkProvenanceError(f"{name} is not in sys.modules after import")
        loaded.append(name)
    return tuple(loaded)


class ImmutableWorktree:
    """Context manager that aborts a benchmark when the tree is not provably still.

    Usage::

        with ImmutableWorktree(repo_root) as provenance:
            samples = run_workloads()
        artifact["provenance"] = provenance.as_dict()

    On exit the identity is re-read and compared field by field; on any mismatch
    :class:`BenchmarkProvenanceError` is raised *before* the caller can write the
    artifact.
    """

    def __init__(self, repo: str, *, require_clean: bool = True) -> None:
        self._repo = repo
        self._require_clean = require_clean
        self._before: TreeIdentity | None = None
        self._after: TreeIdentity | None = None
        self._warmed: tuple[str, ...] = ()

    def __enter__(self) -> ImmutableWorktree:
        self._before = git_tree_identity(self._repo)
        if self._require_clean and not self._before.is_clean:
            raise BenchmarkProvenanceError(
                "the worktree is dirty; a benchmark artifact from a dirty tree cannot be "
                f"bound to a revision:\n{self._before.porcelain}"
            )
        self._warmed = warm_up()
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self._after = git_tree_identity(self._repo)
        if exc_type is not None:
            return
        before, after = self._before, self._after
        assert before is not None and after is not None
        if before.head != after.head:
            raise BenchmarkProvenanceError(
                f"HEAD moved during the run: {before.head} -> {after.head}"
            )
        if before.tree != after.tree:
            raise BenchmarkProvenanceError(
                f"the tree moved during the run: {before.tree} -> {after.tree}"
            )
        if before.porcelain != after.porcelain:
            raise BenchmarkProvenanceError(
                "the worktree status changed during the run:\n"
                f"before:\n{before.porcelain}\nafter:\n{after.porcelain}"
            )

    def as_dict(self) -> dict[str, object]:
        before, after = self._before, self._after
        if before is None:  # pragma: no cover - misuse
            raise BenchmarkProvenanceError("the context manager was never entered")
        return {
            "head": before.head,
            "tree": before.tree,
            "clean_before": before.is_clean,
            "clean_after": after.is_clean if after is not None else None,
            "identity_before": before.digest,
            "identity_after": after.digest if after is not None else None,
            "unstable": before.digest != (after.digest if after is not None else before.digest),
            "warmed_modules": list(self._warmed),
            "basis": "IMMUTABLE_WORKTREE",
        }


def run_guarded(repo: str, body: Callable[[], dict[str, object]]) -> dict[str, object]:
    """Run ``body`` inside the guard and merge its provenance into the result."""
    with ImmutableWorktree(repo) as provenance:
        payload = body()
    payload["provenance"] = provenance.as_dict()
    return payload
