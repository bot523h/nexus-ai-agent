"""G12 / EV-1: every committed benchmark artifact states its own limits.

The two review threads of #385 were not about wrong arithmetic; they were about
a number being quotable for something it did not measure.  A committed artifact is
public, so the honesty has to live in the artifact, not in a caveat someone
remembers.

These tests read the files that are actually in the repository.  They fail when a
new artifact is added without its iteration count, without the "not a production
tail estimate" sentence, or with a worktree that is not bound to a revision.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
ARTIFACT_DIRS = (ROOT / "docs" / "audits" / "benchmarks", ROOT / "docs" / "benchmarks")

#: Ratchet: artifacts committed **before** this round that do not carry the
#: wording.  The set is pinned exactly, so a *new* artifact cannot be added
#: without conforming, and removing a line here is a visible change rather than a
#: silent relaxation.  Old evidence is never rewritten: it is history.
GRANDFATHERED_JSON: frozenset[str] = frozenset(
    {
        "nef_federation_benchmark_27360bffaf1d.json",
        "nef_federation_benchmark_2ce15d6af4f1.json",
        "nef_federation_benchmark_3946cd1f2b75.json",
        # The Fast-Merge forward-merged main, which carried these two 9035ee8f3175
        # artifacts. They predate this round's iteration-policy (no
        # ``iterations_per_trial``; the marketplace one also carries no revision
        # field) and are pre-existing evidence, so they are grandfathered exactly
        # like the rows above rather than rewritten. Any artifact added from this
        # round on must still conform.
        "nef_federation_benchmark_9035ee8f3175.json",
        "stage5_workbench_memory_ca0d717aea9d.json",
        "wave6_playground_marketplace_18680ac3cd56.json",
        "wave6_playground_marketplace_27360bffaf1d.json",
        "wave6_playground_marketplace_29d127649017.json",
        "wave6_playground_marketplace_2ce15d6af4f1.json",
        "wave6_playground_marketplace_a47ee3b35a08.json",
        "wave6_playground_marketplace_9035ee8f3175.json",
    }
)
GRANDFATHERED_MD: frozenset[str] = frozenset(
    {
        "stage5_workbench_memory_ca0d717aea9d.md",
        "w0_w3_l4_closure_benchmark_27360bffaf1d.md",
        "w0_w3_l4_closure_benchmark_2ce15d6af4f1.md",
        "w0_w3_l4_closure_benchmark_7e0922aeccea.md",
        "w0_w3_l4_closure_benchmark_cc10a493de94.md",
        "wave4_studio_e2e_benchmark_5dc56a7882b3.md",
        "wave4_studio_e2e_benchmark_7134db5b0293.md",
        "wave6_playground_marketplace_18680ac3cd56.md",
        "wave6_playground_marketplace_27360bffaf1d.md",
        "wave6_playground_marketplace_29d127649017.md",
        "wave6_playground_marketplace_2ce15d6af4f1.md",
        "wave6_playground_marketplace_a47ee3b35a08.md",
        "wave7_dr_and_catalog_benchmark_6f19f79d475d.md",
        "wave7_dr_and_catalog_benchmark_74969e074aa2.md",
        "wave7_dr_and_catalog_benchmark_922f4fcdaa33.md",
        "wave8_l4_and_allen_0a445869fb1b.md",
        "wave8_l4_and_allen_afbcb37c8b4d.md",
        "wave8_l4_and_allen_c17ed163720f.md",
        "wave8_l4_and_allen_e07ac716364c.md",
    }
)

#: Accepted spellings of "this is not a tail estimate".
NOT_A_TAIL: tuple[str, ...] = (
    "not a production tail",
    "not a tail estimate",
    "does not make one",
    "is the maximum observation",
)


def _json_artifacts() -> list[Path]:
    found: list[Path] = []
    for directory in ARTIFACT_DIRS:
        if directory.is_dir():
            found.extend(sorted(directory.glob("*.json")))
    return found


def test_there_are_artifacts_to_check() -> None:
    assert len(_json_artifacts()) >= 4


def _nonconforming_json() -> set[str]:
    offenders: set[str] = set()
    for path in _json_artifacts():
        document = json.loads(path.read_text(encoding="utf-8"))
        head = str(document.get("head_sha") or document.get("source_revision") or "")
        if not head or "iterations_per_trial" not in document:
            offenders.add(path.name)
    return offenders


def test_no_new_artifact_omits_its_revision_or_its_iteration_count() -> None:
    """A revision the reader cannot verify is not provenance.

    The pinned set may only shrink as artifacts are regenerated; a *new* artifact
    that omits either field fails immediately.
    """
    assert _nonconforming_json() == set(GRANDFATHERED_JSON)


def test_every_current_artifact_states_its_iterations_per_trial() -> None:
    """The Golden Certification figure is N iterations of a 15-operation run.

    Reporting one figure without the iteration count invites reading it as a
    single certification.  Every artifact produced from this round on carries it.
    """
    offenders = [
        path.name
        for path in _json_artifacts()
        if path.name not in GRANDFATHERED_JSON
        and "iterations_per_trial" not in json.loads(path.read_text(encoding="utf-8"))
    ]
    assert offenders == [], offenders


@pytest.mark.parametrize("directory", ARTIFACT_DIRS)
def test_every_markdown_says_it_is_not_a_production_tail_estimate(
    directory: Path,
) -> None:
    """p95 at N=3 is the maximum of three samples; that is not a tail."""
    assert directory.is_dir(), (
        f"{directory} must exist in this checkout: the committed artifacts are part "
        f"of the repository, and a missing directory means a generated artifact was "
        f"deleted without regenerating its replacement"
    )
    offenders: set[str] = set()
    for path in sorted(directory.glob("*.md")):
        lowered = path.read_text(encoding="utf-8").lower()
        if not any(phrase in lowered for phrase in NOT_A_TAIL):
            offenders.add(path.name)
    assert offenders <= set(GRANDFATHERED_MD), offenders - set(GRANDFATHERED_MD)


def test_the_wavefront_ram_field_is_labelled_when_present() -> None:
    """A memory figure must say whether it is a model or a measurement."""
    offenders: list[str] = []
    for path in _json_artifacts():
        document = json.loads(path.read_text(encoding="utf-8"))
        rendered = json.dumps(document)
        if "peak_wavefront_ram_mb" in rendered and "peak_wavefront_ram_mb_basis" not in rendered:
            # A pre-labelling artifact: allowed only if it is in the history list.
            if path.name not in GRANDFATHERED_JSON:
                offenders.append(path.name)
    assert offenders == [], offenders


def test_the_benchmark_script_aborts_on_a_dirty_tree() -> None:
    """The guard is wired into the script, not only into the helper module."""
    source = (ROOT / "scripts" / "benchmark_w0_w3_l4_closure.py").read_text(encoding="utf-8")
    assert "ImmutableWorktree" in source
    assert "--allow-dirty" in source
    assert "DERIVED" in source
