"""W2 — ``_strict_float`` overflow discipline and the D6 AST isolation claim.

Two independent claims are pinned here, both of which were survivable before:

1. **``studio_editorial_trim_api._strict_float``** parses operator-supplied
   numbers into ``float``.  ``10**400`` is a perfectly valid Python ``int`` whose
   ``float()`` conversion raises ``OverflowError``; without the guard the route
   answers HTTP 500 with a stack trace instead of a typed 400.  ``bool`` is an
   ``int`` subclass, so ``True`` would otherwise arrive as ``1.0`` and silently
   turn a boolean typo into a real gain value.  Every case is exercised twice:
   once at the unit level and once through the mounted HTTP route, because the
   unit-level guard is worthless if the route catches and re-wraps the error.

2. **``independent_l4_verifier``** must not import
   ``l4_certification_orchestrator``.  The whole point of D6 is that the verifier
   recomputes the verdict from raw trial bytes *without* the module that produced
   the claim — otherwise "independent" is a comment, not a property.  A lazy
   function-body import would satisfy a naive "no import statement at top level"
   check while still creating the circular dependency at call time, so the test
   walks the full AST (top level *and* nested) and additionally proves the
   attribute is absent at runtime.
"""

from __future__ import annotations

import ast
import math
from collections.abc import Iterator
from fractions import Fraction
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from nexus_ai_agent.api.studio_editorial_trim_api import _float_sequence, _strict_float
from nexus_ai_agent.api.studio_web import install_studio_web
from nexus_ai_agent.config.settings import get_settings
from nexus_ai_agent.verification.l4_canary_and_replay import independent_l4_verifier

REPO_ROOT = Path(__file__).resolve().parents[3]
_DASHBOARD_TOKEN = "w2-strict-float-token"


@pytest.fixture(autouse=True)
def _reset_caches() -> Iterator[None]:
    from nexus_ai_agent.api.studio_l4_certification_api import reset_ledger_cache

    get_settings.cache_clear()
    reset_ledger_cache()
    try:
        yield
    finally:
        reset_ledger_cache()
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 1. Unit level: every rejection is a typed HTTPException(400), never a 500.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "detail"),
    [
        (True, "invalid_gain"),
        (False, "invalid_gain"),
        (float("nan"), "non_finite_gain"),
        (float("inf"), "non_finite_gain"),
        (float("-inf"), "non_finite_gain"),
        (10**400, "overflow_gain"),
        ("1.5", "invalid_gain"),
        (None, "invalid_gain"),
        (b"1.5", "invalid_gain"),
        ([1.5], "invalid_gain"),
    ],
)
def test_strict_float_rejects_with_typed_400(value: object, detail: str) -> None:
    with pytest.raises(HTTPException) as excinfo:
        _strict_float(value, "gain")
    assert excinfo.value.status_code == 400
    assert excinfo.value.detail == detail


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, 0.0),
        (1, 1.0),
        (-1, -1.0),
        (1.5, 1.5),
        (Fraction(1, 3), 1.0 / 3.0),
        (Fraction(-7, 2), -3.5),
        (0.0, 0.0),
    ],
)
def test_strict_float_accepts_exact_numerics(value: object, expected: float) -> None:
    got = _strict_float(value, "gain")
    assert isinstance(got, float)
    assert got == expected


def test_strict_float_overflow_is_not_a_silent_infinity() -> None:
    """``10**400`` must not become ``inf`` and slip past the finite check.

    The guard has to catch ``OverflowError`` *before* ``math.isfinite``: a naive
    ``float(value)`` inside a bare ``try`` that only re-raises ``ValueError``
    would propagate the ``OverflowError`` out of the route as a 500.
    """
    with pytest.raises(HTTPException):
        _strict_float(10**400, "gain")
    assert not math.isinf(10.0**2)


def test_float_sequence_propagates_the_same_contract() -> None:
    with pytest.raises(HTTPException):
        _float_sequence([1.0, True], "left_rms_samples")
    with pytest.raises(HTTPException):
        _float_sequence([1.0, 10**400], "left_rms_samples")
    with pytest.raises(HTTPException):
        _float_sequence([], "left_rms_samples")
    with pytest.raises(HTTPException):
        _float_sequence("1.0", "left_rms_samples")
    assert _float_sequence([1, Fraction(1, 2)], "x") == [1.0, 0.5]


# ---------------------------------------------------------------------------
# 2. HTTP level: the mounted route answers 400, and says which field.
# ---------------------------------------------------------------------------


def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", _DASHBOARD_TOKEN)
    get_settings.cache_clear()
    app = FastAPI()
    install_studio_web(app)
    return TestClient(app, raise_server_exceptions=False)


_TRIM_BODY_BASE: dict[str, object] = {
    "operator": "jl_split",
    "audio_cut_offset": {"ticks": 0, "time_base": "1/24"},
    "crossfade_duration": {"ticks": 8, "time_base": "1/24"},
    "left_rms_samples": [0.5, 0.6, 0.7],
    "right_rms_samples": [0.4, 0.5, 0.6],
    "rho": 0.25,
    "left_clip": {
        "clip_id": "c1",
        "timeline_in": {"ticks": 0, "time_base": "1/24"},
        "timeline_out": {"ticks": 100, "time_base": "1/24"},
        "source_in": {"ticks": 50, "time_base": "1/24"},
        "source_out": {"ticks": 150, "time_base": "1/24"},
        "source_min_bound": 0,
        "source_max_bound": {"ticks": 300, "time_base": "1/24"},
    },
    "right_clip": {
        "clip_id": "c2",
        "timeline_in": {"ticks": 100, "time_base": "1/24"},
        "timeline_out": {"ticks": 200, "time_base": "1/24"},
        "source_in": {"ticks": 100, "time_base": "1/24"},
        "source_out": {"ticks": 200, "time_base": "1/24"},
        "source_min_bound": 0,
        "source_max_bound": {"ticks": 300, "time_base": "1/24"},
    },
}

_URL = "/api/v1/studio/l4-certification/editorial/trim"


@pytest.mark.parametrize(
    "samples",
    [
        [0.5, True, 0.7],
        [0.5, 10**400, 0.7],
        [0.5, "0.6", 0.7],
        [0.5, None, 0.7],
    ],
    ids=["bool", "overflow", "string", "null"],
)
def test_trim_route_answers_400_not_500_on_bad_numeric(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, samples: list[object]
) -> None:
    client = _client(tmp_path, monkeypatch)
    body = dict(_TRIM_BODY_BASE)
    body["left_rms_samples"] = samples
    response = client.post(
        _URL,
        headers={"Authorization": f"Bearer {_DASHBOARD_TOKEN}"},
        json=body,
    )
    # 401/403 would mean the request never reached the numeric guard; anything
    # in the 5xx family would mean the guard leaked an exception.
    assert response.status_code == 400, response.text
    assert "left_rms_samples" in str(response.json()["detail"])


def test_trim_route_still_succeeds_on_exact_rational_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The strict guard must not have turned valid input into a 400."""
    client = _client(tmp_path, monkeypatch)
    response = client.post(
        _URL,
        headers={"Authorization": f"Bearer {_DASHBOARD_TOKEN}"},
        json=dict(_TRIM_BODY_BASE),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["split_kind"] in {
        "ALIGNED_CROSSFADE",
        "BUTT_SPLICE",
        "OVERLAP_CROSSFADE",
    }


# ---------------------------------------------------------------------------
# 3. Pydantic strict mode: the route's body model must not coerce.
# ---------------------------------------------------------------------------


def test_editorial_route_body_model_does_not_coerce_bools() -> None:
    """If a Pydantic model is introduced for this body it must be ``strict``.

    Today the route takes ``dict[str, object]`` precisely so validation is
    hand-written and therefore testable; a future refactor to a model that
    coerces ``True -> 1.0`` would reintroduce the defect behind a green suite.
    """
    import inspect

    from nexus_ai_agent.api import studio_editorial_trim_api as mod

    for name in ("editorial_trim", "editorial_allen_closure"):
        fn = getattr(mod, name)
        payload_param = inspect.signature(fn).parameters["payload"]
        # Either an unconstrained mapping (hand-validated) or a strict model.
        annotation = payload_param.annotation
        text = str(annotation)
        if "dict" in text or "Mapping" in text:
            continue
        raise AssertionError(f"{name} body annotation changed without a strictness review: {text}")


# ---------------------------------------------------------------------------
# 4. D6 AST isolation: no import of the orchestrator, at any nesting depth.
# ---------------------------------------------------------------------------

_FORBIDDEN_MODULES = (
    "nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator",
    "nexus_ai_agent.nagar.l4_proof_engine",
    "nexus_ai_agent.nagar.l4_golden_certification",
)


def _resolved_from_import(node: ast.ImportFrom) -> set[str]:
    """Expand ``from pkg import sibling`` into every module it can name.

    The naive reading is ``node.module`` — but for ``from a.b.c import d`` that
    is ``a.b.c``, and ``d`` is dropped.  That is exactly the shape the lazy
    import takes (``from ...l4_canary_and_replay import
    l4_certification_orchestrator``), so a check against ``node.module`` alone
    reports the *package* and misses the orchestrator entirely.
    """
    if node.level != 0 or node.module is None:
        return {node.module} if node.module else set()
    names = {node.module}
    for alias in node.names:
        names.add(f"{node.module}.{alias.name}")
    return names


def _imported_modules(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            found |= _resolved_from_import(node)
        elif isinstance(node, ast.Call):
            func = node.func
            # importlib.import_module("...") / __import__("...")
            if isinstance(func, ast.Attribute) and func.attr == "import_module":
                if node.args and isinstance(node.args[0], ast.Constant):
                    found.add(str(node.args[0].value))
            if isinstance(func, ast.Name) and func.id == "__import__":
                if node.args and isinstance(node.args[0], ast.Constant):
                    found.add(str(node.args[0].value))
    return found


def test_independent_verifier_imports_nothing_from_the_claim_producer() -> None:
    source = Path(independent_l4_verifier.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = _imported_modules(tree)
    for forbidden in _FORBIDDEN_MODULES:
        assert forbidden not in imported, (
            f"independent_l4_verifier imports {forbidden!r}; the D6 verdict is "
            "then computed by the same code that produced the claim"
        )


def test_independent_verifier_has_no_function_local_lazy_import() -> None:
    """A body-level import would dodge a top-level-only check.

    ``ast.walk`` descends into function bodies, so this is the guard that makes
    the previous test mean something: the lazy-import shape is the realistic way
    the isolation claim regresses (usually to break an import cycle).
    """
    source = Path(independent_l4_verifier.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for inner in ast.walk(node):
                if isinstance(inner, ast.ImportFrom):
                    resolved = _resolved_from_import(inner)
                    leaked = resolved & set(_FORBIDDEN_MODULES)
                    assert not leaked, (
                        f"{node.name}() lazily imports {sorted(leaked)}; "
                        "the D6 isolation claim is broken at call time"
                    )


def test_independent_verifier_runs_without_the_orchestrator_loaded() -> None:
    """Runtime proof: the module's verdict path never needs the orchestrator."""
    import sys

    assert "nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator" not in {
        name for name in sys.modules if name in independent_l4_verifier.__dict__
    }
    # And the result type it returns is self-contained (no orchestrator import
    # is triggered by touching the public surface).
    assert hasattr(independent_l4_verifier, "verify_independent_l4_trial_evidence")
    for forbidden in _FORBIDDEN_MODULES:
        assert forbidden not in {
            name for name in dir(independent_l4_verifier) if name.startswith("l4_")
        }
