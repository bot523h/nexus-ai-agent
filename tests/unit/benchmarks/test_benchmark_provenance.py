"""G12 / EV-1: a benchmark artifact must be bound to an immutable tree.

Every test below builds a **real git repository** in ``tmp_path`` and drives the
real ``git`` binary.  There is no mock of git and no fake subprocess: a dirty
tree, a moved HEAD and an amended commit are produced by the actual commands.

The defect: the committed artifacts of the earlier rounds named a ``source_revision``
that was not provably the revision the workloads ran against, because nothing
recorded the tree, nothing refused a dirty worktree, and a lazy import could load
a module after the first sample.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from nexus_ai_agent.benchmarks.provenance import (
    BenchmarkProvenanceError,
    ImmutableWorktree,
    git_tree_identity,
    run_guarded,
    warm_up,
)


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return completed.stdout


def _repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "bench@example.invalid")
    _git(root, "config", "user.name", "bench")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "src").mkdir()
    (root / "src" / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(root, "add", "src/module.py")
    _git(root, "commit", "-q", "-m", "initial")
    return root


def test_a_clean_tree_passes_and_records_both_identities(tmp_path: Path) -> None:
    """The happy path: HEAD, tree and a clean status, read twice and equal."""
    repo = _repo(tmp_path / "clean")
    with ImmutableWorktree(str(repo), require_clean=True) as provenance:
        payload = {"samples": [1.0, 2.0, 3.0]}
    provenance_doc = provenance.as_dict()
    assert payload["samples"] == [1.0, 2.0, 3.0]
    assert provenance_doc["clean_before"] is True
    assert provenance_doc["clean_after"] is True
    assert provenance_doc["unstable"] is False
    assert provenance_doc["basis"] == "IMMUTABLE_WORKTREE"
    assert provenance_doc["head"] == _git(repo, "rev-parse", "HEAD").strip()
    assert provenance_doc["tree"] == _git(repo, "rev-parse", "HEAD^{tree}").strip()
    assert provenance_doc["warmed_modules"]


def test_a_dirty_tree_aborts_before_any_measurement(tmp_path: Path) -> None:
    """One modified byte is enough: no artifact may be bound to a dirty tree."""
    repo = _repo(tmp_path / "dirty")
    (repo / "src" / "module.py").write_text("VALUE = 2\n", encoding="utf-8")
    with pytest.raises(BenchmarkProvenanceError, match="dirty"):
        with ImmutableWorktree(str(repo), require_clean=True):
            raise AssertionError("the guard must refuse before the body runs")


def test_an_untracked_file_also_counts_as_dirty(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "untracked")
    (repo / "scratch.txt").write_text("noise\n", encoding="utf-8")
    with pytest.raises(BenchmarkProvenanceError, match="dirty"):
        with ImmutableWorktree(str(repo), require_clean=True):
            raise AssertionError("the guard must refuse before the body runs")


def test_head_moving_during_the_run_aborts(tmp_path: Path) -> None:
    """A commit made *while* the workloads run invalidates the numbers."""
    repo = _repo(tmp_path / "move-head")
    with pytest.raises(BenchmarkProvenanceError, match="HEAD moved"):
        with ImmutableWorktree(str(repo), require_clean=True):
            (repo / "src" / "module.py").write_text("VALUE = 3\n", encoding="utf-8")
            _git(repo, "add", "src/module.py")
            _git(repo, "commit", "-q", "-m", "mid-run commit")


def test_an_amended_commit_is_a_different_tree(tmp_path: Path) -> None:
    """Same content, amended commit: the tree object is the same but HEAD is not.

    Both readings are compared, so an amend is caught by the HEAD comparison and a
    content change is caught by the tree comparison.
    """
    repo = _repo(tmp_path / "amend")
    before = git_tree_identity(str(repo))
    (repo / "src" / "module.py").write_text("VALUE = 9\n", encoding="utf-8")
    _git(repo, "add", "src/module.py")
    _git(repo, "commit", "-q", "--amend", "-m", "amended")
    after = git_tree_identity(str(repo))
    assert before.head != after.head
    assert before.tree != after.tree


def test_the_guard_does_not_swallow_a_real_exception(tmp_path: Path) -> None:
    """A body that raises keeps its own exception; the guard must not mask it."""
    repo = _repo(tmp_path / "boom")
    with pytest.raises(ZeroDivisionError):
        with ImmutableWorktree(str(repo), require_clean=True):
            raise ZeroDivisionError("workload bug")


def test_run_guarded_merges_the_provenance(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "guarded")
    payload = run_guarded(str(repo), lambda: {"p95_ms": 1.0})
    assert payload["p95_ms"] == 1.0
    provenance = payload["provenance"]
    assert isinstance(provenance, dict)
    assert provenance["basis"] == "IMMUTABLE_WORKTREE"
    assert provenance["clean_before"] is True


def test_git_tree_identity_reads_a_real_repository(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "identity")
    identity = git_tree_identity(str(repo))
    assert len(identity.head) == 40 and int(identity.head, 16) >= 0
    assert len(identity.tree) == 40 and int(identity.tree, 16) >= 0
    assert identity.is_clean is True
    assert "head=" in identity.digest and "tree=" in identity.digest


def test_a_non_repository_is_a_hard_error(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(BenchmarkProvenanceError):
        git_tree_identity(str(plain))


def test_warm_up_leaves_every_module_resident() -> None:
    """No source may be loaded after the first recording."""
    import sys

    names = warm_up()
    assert names
    for name in names:
        assert name in sys.modules, name


def test_warm_up_reports_a_module_that_cannot_import() -> None:
    with pytest.raises(BenchmarkProvenanceError, match="warm-up import failed"):
        warm_up(("nexus_ai_agent.this_module_does_not_exist",))


def test_the_wavefront_ram_basis_is_labelled_analytic() -> None:
    """EV-1: 8064 MB is a model of declared budgets, not a measured RSS."""
    from nexus_ai_agent.creative.federation.dag_compiler import CompiledFederationDAG

    assert CompiledFederationDAG.__dataclass_fields__["peak_wavefront_ram_basis"].default == (
        "ANALYTIC_MODEL"
    )


def test_a_module_imported_but_not_resident_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Import must actually leave the module resident, else the guard is hollow."""
    import importlib
    import sys

    class _FakeModule:
        pass

    def _fake_import(name: str, *_args: object, **_kwargs: object) -> object:
        # Import "succeeds" but never registers the module in sys.modules.
        return _FakeModule()

    monkeypatch.setattr(importlib, "import_module", _fake_import)
    try:
        with pytest.raises(BenchmarkProvenanceError, match="not in sys.modules after import"):
            warm_up(("nexus_ai_agent.anything",))
    finally:
        sys.modules.pop("nexus_ai_agent.anything", None)


def test_a_tree_moving_under_a_fixed_head_aborts(tmp_path: Path) -> None:
    """The same HEAD hash resolving to a different tree is still an unstable tree.

    ``git replace`` substitutes the committed tree without moving the ref, so
    ``HEAD`` is byte-identical while ``HEAD^{tree}`` differs: the guard must
    catch it and not just the HEAD-moved case.
    """
    repo = _repo(tmp_path / "tree-moved")
    head = _git(repo, "rev-parse", "HEAD").strip()
    with pytest.raises(BenchmarkProvenanceError, match="the tree moved"):
        with ImmutableWorktree(str(repo), require_clean=True):
            before_tree = _git(repo, "rev-parse", "HEAD^{tree}").strip()
            # Build a throwaway commit with a different tree, then substitute it
            # for HEAD's commit via a replace ref: HEAD stays byte-identical
            # while HEAD^{tree} resolves to a different object.
            _git(repo, "checkout", "-q", "-b", "replace-src")
            (repo / "src" / "module.py").write_text("VALUE = 999\n", encoding="utf-8")
            _git(repo, "add", "src/module.py")
            _git(repo, "commit", "-q", "-m", "different tree")
            replacement = _git(repo, "rev-parse", "HEAD").strip()
            _git(repo, "checkout", "-q", "-B", "replace-src", head)
            _git(repo, "replace", head, replacement)
            assert before_tree != _git(repo, "rev-parse", "HEAD^{tree}").strip()


def test_a_dirty_worktree_mid_run_aborts_on_the_porcelain_change(tmp_path: Path) -> None:
    """HEAD and tree unchanged, but an untracked file appears mid-run."""
    repo = _repo(tmp_path / "porcelain")
    with pytest.raises(BenchmarkProvenanceError, match="worktree status changed"):
        with ImmutableWorktree(str(repo), require_clean=True):
            (repo / "mid_run_noise.txt").write_text("surprise\n", encoding="utf-8")
