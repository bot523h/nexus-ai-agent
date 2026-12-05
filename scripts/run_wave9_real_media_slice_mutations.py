#!/usr/bin/env python3
"""77-mutant AST campaign for the Wave 9 real-media vertical slice.

Each mutant is produced by parsing the real module with :mod:`ast`, locating one
node by *function name + literal value* (not by line number), applying one
structural change, and unparsing the module back to source.  A mutant is
``VALID_KILL`` when the focused pytest suite exits non-zero.

Safety rules enforced here:

* **3-layer bytecode purge** — ``__pycache__`` trees, the ``PYTHONPYCACHEPREFIX``
  tree, and the in-process import caches are cleared before every run.
* **C-extension preservation** — only the four Python targets are rewritten;
  every ``.so``/``.pyd`` under ``src`` is hashed before and after the campaign and
  must be unchanged.
* **SHA-256 restoration** — the original bytes of each target are kept in memory,
  restored in a ``finally`` block, and verified against the original digest.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

ROOT: Final[Path] = Path(__file__).resolve().parents[1]

MODULES: Final[dict[str, str]] = {
    "media": "src/nexus_ai_agent/creative/real_media_vertical_slice/media_container_io.py",
    "executor": (
        "src/nexus_ai_agent/creative/real_media_vertical_slice/portrait_scene_omega_executor.py"
    ),
    "orchestrator": (
        "src/nexus_ai_agent/creative/real_media_vertical_slice/vertical_slice_orchestrator.py"
    ),
    "api": "src/nexus_ai_agent/api/studio_real_media_slice_api.py",
}

TESTS: Final[tuple[str, ...]] = (
    "tests/unit/creative/real_media_vertical_slice",
    "tests/unit/api/test_studio_real_media_slice_api.py",
    "tests/unit/api/test_studio_real_media_slice_actor_authority.py",
)


@dataclass(frozen=True)
class Mutation:
    id: str
    module: str
    function: str
    kind: str
    match: Any = None
    arg: Any = None
    index: int = 0
    description: str = ""


_CMP_SWAP: Final[dict[type[ast.cmpop], type[ast.cmpop]]] = {
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
}


def _functions(tree: ast.AST, name: str) -> list[ast.AST]:
    if name == "*":
        return [tree]
    found: list[ast.AST] = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    ]
    if not found:
        raise LookupError(f"function {name!r} not found")
    return found


def _constants(node: ast.AST, value: Any) -> list[ast.Constant]:
    candidates = [
        child
        for child in ast.walk(node)
        if isinstance(child, ast.Constant)
        and type(child.value) is type(value)
        and child.value == value
    ]
    if not candidates:
        raise LookupError(f"constant {value!r} not found")
    return candidates


def _first(candidates: list[Any], index: int, what: str) -> Any:
    if index >= len(candidates):
        raise LookupError(f"{what}: index {index} out of range ({len(candidates)} candidates)")
    return candidates[index]


def _set_kwarg_expression(node: ast.AST, name: str, expression: str, index: int) -> None:
    matches = [
        keyword
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
        for keyword in call.keywords
        if keyword.arg == name
    ]
    if index >= len(matches):
        raise LookupError(f"keyword {name!r}: index {index} out of range ({len(matches)})")
    matches[index].value = ast.parse(expression, mode="eval").body


def _statement_blocks(node: ast.AST) -> list[list[ast.stmt]]:
    blocks: list[list[ast.stmt]] = []
    for parent in ast.walk(node):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(parent, field, None)
            if isinstance(block, list) and block and isinstance(block[0], ast.stmt):
                blocks.append(block)
    return blocks


def _drop_if(node: ast.AST, match: str, index: int) -> None:
    matches: list[tuple[list[ast.stmt], ast.If]] = []
    for block in _statement_blocks(node):
        for statement in block:
            if isinstance(statement, ast.If) and match in ast.unparse(statement.test):
                matches.append((block, statement))
    if index >= len(matches):
        raise LookupError(f"If containing {match!r}: index {index} out of range ({len(matches)})")
    block, statement = matches[index]
    block.remove(statement)


def _is_compound(statement: ast.stmt) -> bool:
    """True when the statement owns a body, so its unparse contains its children.

    Matching a compound statement would replace the *enclosing* ``try``/``with``
    (whose unparse text contains the target as a substring), which is a different
    mutation from the one described.  A replacement is only ever applied to a
    leaf statement; the search then has to look inside the compound bodies, which
    :func:`_statement_blocks` already visits.
    """
    for field in ("body", "orelse", "finalbody", "handlers"):
        value = getattr(statement, field, None)
        if isinstance(value, list) and value:
            return True
    return False


def _replace_stmt(node: ast.AST, match: str, replacement: str) -> None:
    for block in _statement_blocks(node):
        for position, statement in enumerate(block):
            if _is_compound(statement):
                continue
            if match in ast.unparse(statement):
                block[position : position + 1] = ast.parse(replacement).body
                return
    raise LookupError(f"statement containing {match!r} not found")


def _drop_dict_entry(node: ast.AST, key: str) -> None:
    """Remove one ``"key": value`` entry from the first dict that has it.

    Deleting an entry is how a *payload field* is un-shipped, which ``dict_set``
    cannot express: setting it to ``None`` would still hash.  Used by the
    remediation campaign for "this fact is no longer in the fingerprint".
    """
    target = _dict_by_key(node, key)
    for position, candidate in enumerate(list(target.keys)):
        if isinstance(candidate, ast.Constant) and candidate.value == key:
            del target.keys[position]
            del target.values[position]
            return
    raise LookupError(f"dict key {key!r} vanished while removing it")


def _dict_by_key(node: ast.AST, key: str) -> ast.Dict:
    for child in ast.walk(node):
        if isinstance(child, ast.Dict):
            for candidate_key, _value in zip(child.keys, child.values, strict=False):
                if isinstance(candidate_key, ast.Constant) and candidate_key.value == key:
                    return child
    raise LookupError(f"dict key {key!r} not found")


def _mutate(tree: ast.Module, mutation: Mutation) -> None:
    scope = _functions(tree, mutation.function)
    kind = mutation.kind
    nodes: list[ast.AST]
    if kind == "float_factor":
        target = _first(_constants(scope[0], mutation.match), mutation.index, "float")
        target.value = float(target.value) * float(mutation.arg)
    elif kind == "float_all":
        for target in _constants(scope[0], mutation.match):
            target.value = float(mutation.arg)
    elif kind == "int_delta":
        target = _first(_constants(scope[0], mutation.match), mutation.index, "int")
        target.value = int(target.value) + int(mutation.arg)
    elif kind == "str_set":
        target = _first(_constants(scope[0], mutation.match), mutation.index, "str")
        target.value = mutation.arg
    elif kind == "bool_flip":
        target = _first(_constants(scope[0], mutation.match), mutation.index, "bool")
        target.value = not bool(target.value)
    elif kind == "cmp_swap":
        nodes = [
            child
            for child in ast.walk(scope[0])
            if isinstance(child, ast.Compare)
            and (mutation.match is None or type(child.ops[0]).__name__ == mutation.match)
        ]
        node = _first(nodes, mutation.index, "Compare")
        node.ops[0] = _CMP_SWAP[type(node.ops[0])]()
    elif kind == "boolop_swap":
        nodes = [child for child in ast.walk(scope[0]) if isinstance(child, ast.BoolOp)]
        node = _first(nodes, mutation.index, "BoolOp")
        node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
    elif kind == "negate_if":
        nodes = [
            child
            for child in ast.walk(scope[0])
            if isinstance(child, ast.If)
            and (mutation.match is None or str(mutation.match) in ast.unparse(child.test))
        ]
        node = _first(nodes, mutation.index, "If")
        node.test = ast.UnaryOp(op=ast.Not(), operand=node.test)
    elif kind == "dict_set":
        node = _dict_by_key(scope[0], str(mutation.match))
        for position, key in enumerate(node.keys):
            if isinstance(key, ast.Constant) and key.value == mutation.match:
                node.values[position] = ast.parse(repr(mutation.arg), mode="eval").body
                break
    elif kind == "dict_drop":
        _drop_dict_entry(scope[0], str(mutation.match))
    elif kind == "dict_delta":
        node = _dict_by_key(scope[0], str(mutation.match))
        for position, key in enumerate(node.keys):
            if isinstance(key, ast.Constant) and key.value == mutation.match:
                value = node.values[position]
                if not isinstance(value, ast.Constant):
                    raise LookupError(f"dict key {mutation.match!r} is not a constant")
                value.value = value.value + mutation.arg
                break
    elif kind == "module_assign":
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == mutation.match:
                        node.value = ast.Constant(mutation.arg)
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == mutation.match
            ):
                node.value = ast.Constant(mutation.arg)
    elif kind == "return_none":
        nodes = [child for child in ast.walk(scope[0]) if isinstance(child, ast.Return)]
        node = _first(nodes, mutation.index, "Return")
        node.value = ast.Constant(None)
    elif kind == "kwarg_expr":
        _set_kwarg_expression(scope[0], str(mutation.match), str(mutation.arg), mutation.index)
    elif kind == "drop_if":
        _drop_if(scope[0], str(mutation.match), mutation.index)
    elif kind == "replace_stmt":
        _replace_stmt(scope[0], str(mutation.match), str(mutation.arg))
    else:  # pragma: no cover - guarded by the campaign list
        raise ValueError(f"unknown mutation kind: {kind}")
    ast.fix_missing_locations(tree)


def apply_mutation(source: str, mutation: Mutation) -> str:
    tree = ast.parse(source)
    _mutate(tree, mutation)
    return ast.unparse(tree) + "\n"


def purge_caches() -> None:
    """Layer 1: on-disk ``__pycache__``; layer 2: pycache prefix; layer 3: imports."""
    for base in (ROOT / "src", ROOT / "tests"):
        if base.exists():
            for cache in base.rglob("__pycache__"):
                shutil.rmtree(cache, ignore_errors=True)
    prefix = os.environ.get("PYTHONPYCACHEPREFIX")
    if prefix and Path(prefix).exists():
        shutil.rmtree(prefix, ignore_errors=True)
    importlib.invalidate_caches()
    for name in [name for name in sys.modules if name.startswith("nexus_ai_agent")]:
        del sys.modules[name]


def extension_digests() -> dict[str, str]:
    digests: dict[str, str] = {}
    for suffix in ("*.so", "*.pyd"):
        for path in (ROOT / "src").rglob(suffix):
            digests[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digests


def _test_env() -> dict[str, str]:
    """Pin ``PYTHONPATH`` to the mutated tree.

    CI installs the package editable from the *checkout* while the campaign runs
    in a worktree; without this pin every mutant is shadowed by the installed
    copy and the suite passes for the wrong reason.
    """
    environment = os.environ.copy()
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    source = str(ROOT / "src")
    existing = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = source + (os.pathsep + existing if existing else "")
    return environment


def _preflight() -> None:
    """Prove the baseline is green and that imports resolve inside ROOT."""
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import nexus_ai_agent, sys; sys.stdout.write(nexus_ai_agent.__file__ or '')",
        ],
        cwd=ROOT,
        env=_test_env(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    resolved = Path(probe.stdout.strip() or "/nonexistent")
    if probe.returncode != 0 or (ROOT / "src") not in resolved.parents:
        print(
            "HARNESS ERROR: nexus_ai_agent does not resolve inside the mutated tree "
            f"({resolved}); every mutant verdict would be meaningless."
        )
        raise SystemExit(2)
    code, summary = _run_tests(120.0)
    if code != 0:
        print(f"HARNESS ERROR: the unmutated baseline is not green: exit={code} {summary}")
        raise SystemExit(2)


def _run_tests(timeout: float) -> tuple[int, str]:
    command = [
        sys.executable,
        "-m",
        "pytest",
        *TESTS,
        "-x",
        "-q",
        "-p",
        "no:randomly",
        "-p",
        "no:cacheprovider",
        "--no-header",
        "-o",
        "addopts=",
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=ROOT,
            env=_test_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    tail = (completed.stdout + completed.stderr).strip().splitlines()[-3:]
    return completed.returncode, " | ".join(tail)


MUTATIONS: Final[tuple[Mutation, ...]] = (
    Mutation(
        "M01",
        "media",
        "_require_exact_rate",
        "cmp_swap",
        match="LtE",
        description="accept a zero frame rate",
    ),
    Mutation(
        "M02",
        "media",
        "_require_exact_seconds",
        "cmp_swap",
        match="Lt",
        description="allow negative time",
    ),
    Mutation(
        "M03", "media", "at_frame", "cmp_swap", match="Lt", description="allow negative frame index"
    ),
    Mutation(
        "M04",
        "media",
        "_require_exact_seconds",
        "negate_if",
        match=None,
        description="accept bool time",
    ),
    Mutation(
        "M05",
        "media",
        "_check_dimensions",
        "cmp_swap",
        match="LtE",
        description="accept a zero dimension",
    ),
    Mutation(
        "M06",
        "media",
        "check_video_shape",
        "cmp_swap",
        match="Gt",
        description="off-by-one frame budget",
    ),
    Mutation(
        "M07",
        "media",
        "check_video_shape",
        "cmp_swap",
        match="Gt",
        index=1,
        description="off-by-one duration budget",
    ),
    Mutation(
        "M08",
        "media",
        "check_video_shape",
        "cmp_swap",
        match="Gt",
        index=2,
        description="off-by-one pixel budget",
    ),
    Mutation(
        "M09",
        "media",
        "check_declared_video",
        "cmp_swap",
        match="Gt",
        description="off-by-one declared duration",
    ),
    Mutation(
        "M10",
        "media",
        "check_declared_video",
        "cmp_swap",
        match="Gt",
        index=1,
        description="off-by-one declared frames",
    ),
    Mutation(
        "M11", "media", "check_audio", "cmp_swap", match="Gt", description="off-by-one audio rate"
    ),
    Mutation(
        "M12",
        "media",
        "_assert_no_symlink_components",
        "negate_if",
        match=None,
        description="follow symlinks",
    ),
    Mutation(
        "M13",
        "media",
        "require_regular_media_file",
        "cmp_swap",
        match="Gt",
        description="off-by-one file byte budget",
    ),
    Mutation(
        "M14",
        "media",
        "compute_psnr",
        "float_factor",
        match=10.0,
        arg=2.0,
        description="wrong PSNR scale",
    ),
    Mutation(
        "M15",
        "media",
        "compute_psnr",
        "float_factor",
        match=1.0,
        arg=2.0,
        description="wrong PSNR numerator",
    ),
    Mutation(
        "M16",
        "media",
        "detect_container",
        "str_set",
        match="avi",
        arg="mkv",
        description="mislabel AVI",
    ),
    Mutation(
        "M17",
        "media",
        "_trim_stream",
        "cmp_swap",
        match="Gt",
        description="reject a full-duration trim",
    ),
    Mutation(
        "M18", "media", "_trim_stream", "cmp_swap", match="LtE", description="accept an empty trim"
    ),
    Mutation(
        "M19",
        "media",
        "_trim_stream",
        "int_delta",
        match=1,
        arg=1,
        index=2,
        description="round a sub-frame out point to two frames",
    ),
    Mutation(
        "M20",
        "media",
        "probe_and_verify_decoded_output",
        "boolop_swap",
        description="verify with OR",
    ),
    Mutation(
        "M21",
        "media",
        "probe_and_verify_decoded_output",
        "cmp_swap",
        match="NotEq",
        description="accept a short digest",
    ),
    Mutation(
        "M22",
        "media",
        "_write_ppm",
        "str_set",
        match="P6\n",
        arg="P5\n",
        description="write a greyscale PPM",
    ),
    Mutation(
        "M23",
        "media",
        "encode_y4m",
        "str_set",
        match=" C444p\n",
        arg=" C420\n",
        description="write the wrong Y4M chroma",
    ),
    Mutation(
        "M24",
        "media",
        "_declared_video_seconds",
        "int_delta",
        match=1000000,
        arg=-1,
        description="wrong microsecond scale",
    ),
    Mutation(
        "M25",
        "media",
        "_require_pcm",
        "cmp_swap",
        match="NotEq",
        description="reject a valid 2-D PCM",
    ),
    Mutation(
        "M26",
        "executor",
        "_retouch_skin",
        "float_all",
        match=0.7,
        arg=0.0,
        description="skip the skin blend",
    ),
    Mutation(
        "M27",
        "executor",
        "_relight",
        "float_factor",
        match=0.32,
        arg=1000000.0,
        description="blow up the ambient term",
    ),
    Mutation(
        "M28",
        "executor",
        "_eye_enhance",
        "float_factor",
        match=1.35,
        arg=0.0,
        description="remove iris contrast",
    ),
    Mutation(
        "M29",
        "executor",
        "_teeth_whiten",
        "float_factor",
        match=0.6,
        arg=0.0,
        description="remove the tooth lift",
    ),
    Mutation(
        "M30",
        "executor",
        "_face_reshape",
        "float_factor",
        match=0.06,
        arg=0.0,
        description="disable the warp",
    ),
    Mutation(
        "M31",
        "executor",
        "_hair_refine",
        "float_factor",
        match=0.55,
        arg=0.0,
        description="remove hair texture",
    ),
    Mutation(
        "M32",
        "executor",
        "_blemish_remove",
        "float_factor",
        match=0.08,
        arg=1000000.0,
        description="never detect a blemish",
    ),
    Mutation(
        "M33", "executor", "_bokeh_depth", "return_none", description="disable the bokeh blur"
    ),
    Mutation(
        "M34", "executor", "_expression_balance", "return_none", description="disable symmetry"
    ),
    Mutation(
        "M35",
        "executor",
        "_makeup_transfer",
        "float_factor",
        match=8.0,
        arg=0.0,
        description="remove the makeup chroma",
    ),
    Mutation(
        "M36", "executor", "_sky_replace", "return_none", description="disable the sky replacement"
    ),
    Mutation(
        "M37",
        "executor",
        "_fog_atmosphere",
        "float_factor",
        match=2.4,
        arg=0.0,
        description="remove the fog",
    ),
    Mutation("M38", "executor", "_lens_flare", "return_none", description="remove the flare"),
    Mutation(
        "M39",
        "executor",
        "_shadow_harmonize",
        "float_factor",
        match=0.45,
        arg=0.0,
        description="remove the shadow lift",
    ),
    Mutation(
        "M40",
        "executor",
        "_object_inpaint",
        "float_factor",
        match=1.0,
        arg=0.0,
        description="zero the inpaint mask",
    ),
    Mutation("M41", "executor", "_day_to_night", "return_none", description="keep daylight"),
    Mutation(
        "M42",
        "executor",
        "_hdr_tonemap",
        "float_factor",
        match=1.6,
        arg=0.0,
        description="black out the tonemap",
    ),
    Mutation("M43", "executor", "_wiener_denoise", "return_none", description="disable denoise"),
    Mutation(
        "M44",
        "executor",
        "_loudness_normalize",
        "float_factor",
        match=23.0,
        arg=0.0,
        description="target 0 LUFS",
    ),
    Mutation(
        "M45",
        "executor",
        "_perspective_correct",
        "float_factor",
        match=1000000.0,
        arg=1e-12,
        description="reject every homography",
    ),
    Mutation(
        "M46",
        "executor",
        "_white_balance",
        "float_factor",
        match=1e-06,
        arg=1000000000000.0,
        description="neutralise the white-balance gain",
    ),
    Mutation(
        "M47",
        "orchestrator",
        "_require_actor",
        "cmp_swap",
        match="NotEq",
        description="invert the ACTIVE check",
    ),
    Mutation(
        "M48",
        "orchestrator",
        "_require_actor",
        "cmp_swap",
        match="NotIn",
        description="invert the role allowlist",
    ),
    Mutation(
        "M49",
        "orchestrator",
        "_claim_phase_one",
        "cmp_swap",
        match="NotEq",
        description="ignore the request fingerprint",
    ),
    Mutation(
        "M50",
        "orchestrator",
        "_claim_phase_one",
        "cmp_swap",
        match="Eq",
        description="never replay a completed claim",
    ),
    Mutation(
        "M51",
        "orchestrator",
        "_seal_phase_three",
        "int_delta",
        match=1,
        arg=-1,
        description="sequence starts at zero",
    ),
    Mutation(
        "M52",
        "orchestrator",
        "*",
        "module_assign",
        match="ZERO_SHA256",
        arg="1111111111111111111111111111111111111111111111111111111111111111",
        description="wrong genesis hash",
    ),
    Mutation(
        "M53",
        "orchestrator",
        "verify_full_media_passport",
        "negate_if",
        match=None,
        description="skip the HMAC check",
    ),
    Mutation(
        "M54",
        "orchestrator",
        "verify_full_media_passport",
        "cmp_swap",
        match="NotEq",
        description="invert the record hash check",
    ),
    Mutation(
        "M55",
        "orchestrator",
        "verify_full_media_passport",
        "cmp_swap",
        match="Gt",
        description="treat genesis as a chain link",
    ),
    Mutation(
        "M56",
        "orchestrator",
        "verify_full_media_passport",
        "str_set",
        match="CAS_ARTIFACT_CORRUPTED",
        arg="CAS_ARTIFACT_OK",
        description="mislabel a corrupted CAS",
    ),
    Mutation(
        "M57",
        "orchestrator",
        "verify_full_media_passport",
        "negate_if",
        match=None,
        index=2,
        description="skip the independent decode",
    ),
    Mutation(
        "M58",
        "orchestrator",
        "gc_unreferenced_cas_blobs",
        "negate_if",
        match="startswith",
        description="delete hidden files",
    ),
    Mutation(
        "M59",
        "orchestrator",
        "gc_unreferenced_cas_blobs",
        "cmp_swap",
        match="In",
        description="delete referenced blobs",
    ),
    Mutation(
        "M60",
        "orchestrator",
        "_apply_crossfade",
        "dict_delta",
        match="dissolve_24f",
        arg=-24,
        description="disable the 24-frame dissolve",
    ),
    Mutation(
        "M61",
        "orchestrator",
        "_apply_crossfade",
        "float_all",
        match=0.5,
        arg=0.0,
        description="flat crossfade ramp",
    ),
    Mutation(
        "M62",
        "orchestrator",
        "_encode_to_cas",
        "negate_if",
        match=None,
        description="accept a non-regular CAS entry",
    ),
    Mutation(
        "M63",
        "orchestrator",
        "_compute_request_sha256",
        "dict_set",
        match="operations",
        arg=[],
        description="drop the op order from the fingerprint",
    ),
    Mutation(
        "M64",
        "orchestrator",
        "accept_or_reject_revision",
        "cmp_swap",
        match="NotIn",
        description="reject a valid decision",
    ),
    Mutation(
        "M65",
        "orchestrator",
        "_load_or_create_key",
        "negate_if",
        match=None,
        description="ignore the configured key",
    ),
    Mutation(
        "M66",
        "orchestrator",
        "_load_or_create_key",
        "boolop_swap",
        description="require both key conditions",
    ),
    Mutation(
        "M67",
        "api",
        "_require_project",
        "cmp_swap",
        match="NotIn",
        description="invert the project allowlist",
    ),
    Mutation(
        "M68",
        "orchestrator",
        "_claim_phase_one",
        "cmp_swap",
        match="NotEq",
        index=1,
        description="ignore replay actor ownership",
    ),
    Mutation(
        "M69",
        "api",
        "_http_exception",
        "int_delta",
        match=409,
        arg=-9,
        description="map a conflict to 400",
    ),
    Mutation(
        "M70",
        "api",
        "_http_exception",
        "int_delta",
        match=403,
        arg=-2,
        index=1,
        description="map forbidden (ActorNotAuthorized) to 401",
    ),
    # --- Wave 9 actor-identity hardening (round 381C): X1..X7 ---------------
    Mutation(
        "M71",
        "orchestrator",
        "_require_actor",
        "drop_if",
        match="actor.role",
        description="X1: accept a claimed role that disagrees with the DB role",
    ),
    Mutation(
        "M72",
        "orchestrator",
        "_seal_phase_three",
        "kwarg_expr",
        match="actor_role",
        arg="actor.role",
        description="X2: seal the passport with the claimed role, not the DB role",
    ),
    Mutation(
        "M73",
        "orchestrator",
        "_seal_phase_three",
        "drop_if",
        match="ACTIVE",
        description="X3: skip the seal status re-verification",
    ),
    Mutation(
        "M74",
        "orchestrator",
        "accept_or_reject_revision",
        "replace_stmt",
        match="self._require_actor(connection, actor)",
        arg="pass",
        description="X4: record a decision without re-checking the actor role",
    ),
    Mutation(
        "M75",
        "api",
        "_caller_actor",
        "kwarg_expr",
        match="header_role",
        arg='request.headers.get("X-Studio-Caller-Role", "")',
        description="X5: take the actor role from the caller header again",
    ),
    Mutation(
        "M76",
        "orchestrator",
        "_claim_phase_one",
        "replace_stmt",
        match="db_role = self._require_actor(connection, actor)",
        arg="db_role = actor.role",
        description="X6: replay before the in-transaction actor re-check",
    ),
    Mutation(
        "M77",
        "orchestrator",
        "_seal_phase_three",
        "drop_if",
        match="captured_role",
        description="X7: seal re-check compares status only (role equality dropped)",
    ),
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", nargs="*", default=None, help="run only these mutant ids")
    parser.add_argument("--timeout", type=float, default=300.0, help="per-mutant timeout")
    args = parser.parse_args()

    selected = [m for m in MUTATIONS if not args.only or m.id in set(args.only)]
    if len(MUTATIONS) != 77:
        print(f"campaign definition error: expected 77 mutants, found {len(MUTATIONS)}")
        return 2
    _preflight()
    originals: dict[Path, bytes] = {}
    digests: dict[Path, str] = {}
    for relative in MODULES.values():
        path = ROOT / relative
        payload = path.read_bytes()
        originals[path] = payload
        digests[path] = hashlib.sha256(payload).hexdigest()
    extensions_before = extension_digests()

    results: list[tuple[Mutation, str, str]] = []
    started = time.monotonic()
    try:
        for mutation in selected:
            path = ROOT / MODULES[mutation.module]
            original = originals[path]
            try:
                mutant = apply_mutation(original.decode("utf-8"), mutation)
            except Exception as exc:  # noqa: BLE001 - report, do not abort the campaign
                results.append((mutation, "INVALID", f"{type(exc).__name__}: {exc}"))
                continue
            if mutant.encode("utf-8") == original:
                results.append((mutation, "INVALID", "mutation produced identical source"))
                continue
            try:
                path.write_text(mutant, encoding="utf-8")
                purge_caches()
                code, tail = _run_tests(args.timeout)
                status = "VALID_KILL" if code != 0 else "SURVIVED"
                results.append((mutation, status, tail))
            finally:
                path.write_bytes(original)
                purge_caches()
                if hashlib.sha256(path.read_bytes()).hexdigest() != digests[path]:
                    raise SystemExit(f"restoration failed for {path}")
    finally:
        for path, payload in originals.items():
            if path.read_bytes() != payload:
                path.write_bytes(payload)

    extensions_after = extension_digests()
    if extensions_before != extensions_after:
        print("C-extension digests changed during the campaign")
        return 3

    killed = sum(1 for _, status, _ in results if status == "VALID_KILL")
    survived = [m.id for m, status, _ in results if status == "SURVIVED"]
    invalid = [m.id for m, status, _ in results if status == "INVALID"]
    for mutation, status, detail in results:
        print(f"{mutation.id} {status:10} {mutation.description}  [{detail[:120]}]")
    elapsed = time.monotonic() - started
    print(
        f"\n{len(results)} mutants · {killed} VALID_KILL "
        f"({100.0 * killed / max(len(results), 1):.1f}%) · "
        f"survived={survived} · invalid={invalid} · {elapsed:.1f}s"
    )
    return 0 if killed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
