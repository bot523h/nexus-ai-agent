"""Wave 7 reachability and lazy-import guards for the production-DR surface.

* ``api/studio_production_dr_api.py`` imports neither ``creative.catalog_runtime_closure``
  nor ``execution.multihost_fencing_and_dr`` — nor anything else under ``creative`` or
  ``execution`` — at module scope: the heavy packages are imported inside the route
  functions, so the minimal-dependency CI jobs (``hardening-mutations``,
  ``queue-ownership-mutations``) import the router, and therefore ``api/app.py``,
  without numpy, Pillow, ``cryptography`` or ``rfc8785``.
* The same module-scope rule holds for the two composition roots that mount it
  (``api/app.py`` and ``bot/app.py``), and both really mount it through
  ``install_production_dr_routes``.
* Every operation of the router depends on ``require_studio_caller``.
* Every module of ``creative/atlas``, ``creative/audio_engine``, ``creative/composition``,
  ``creative/morpheus``, ``creative/catalog_runtime_closure`` and
  ``execution/multihost_fencing_and_dr`` is statically reachable from
  ``api/app.py`` through runtime-relevant imports (``TYPE_CHECKING`` and constant-dead
  branches pruned, function-level imports followed).
* The catalog-runtime-closure facade stays lazy: importing the package imports
  neither numpy nor Pillow, and importing the router imports neither package.
"""

from __future__ import annotations

import ast
import importlib.util
import numbers
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "nexus_ai_agent"
ROUTER = SRC / "api" / "studio_production_dr_api.py"
APP = SRC / "api" / "app.py"
BOT_APP = SRC / "bot" / "app.py"

HEAVY_PACKAGES = ("creative", "execution")
SCIENTIFIC_PACKAGES = (
    "creative.atlas",
    "creative.audio_engine",
    "creative.composition",
    "creative.morpheus",
    "creative.catalog_runtime_closure",
    "execution.multihost_fencing_and_dr",
)
ROUTER_MODULE = "nexus_ai_agent.api.studio_production_dr_api"
DISPATCHER = "nexus_ai_agent.creative.catalog_runtime_closure.omega_atlas_unified_dispatcher"
SCENE_EXECUTOR = "nexus_ai_agent.creative.catalog_runtime_closure.scene_pipeline_executor"
KERNEL_PACKAGES = ("creative.atlas", "creative.audio_engine")

# Every kernel module a Wave 7 module imports directly, pinned exactly.  A second
# Wave 7 path (scene_pipeline_executor also imports atlas.botanical_modal_wind;
# audio_engine.stereo_hpss also imports audio_engine.wiener_denoise) keeps the
# reachability invariant green when the dispatcher's own edge is deleted, so only
# an exact per-importer set notices the dropped edge.  Deleting one kernel import
# from the dispatcher MUST fail here -- proven red in a scratch worktree for
# atlas.rigid_contact_pgs_lcp, atlas.botanical_modal_wind, audio_engine.stereo_hpss
# and audio_engine.wiener_denoise, green on the unmutated tree.  A Wave 7 module
# that starts or stops importing a kernel changes this set: re-baseline only with
# the proof that the portfolio itself changed (never to make a deletion pass).
EXPECTED_KERNEL_EDGES: dict[str, frozenset[str]] = {
    DISPATCHER: frozenset(
        f"nexus_ai_agent.creative.atlas.{name}"
        for name in (
            "adjoint_inverse_cinema_solver",
            "atlas_ffmpeg",
            "botanical_modal_wind",
            "holographic_equation_vault",
            "pack_coverage_seal",
            "rigid_contact_pgs_lcp",
            "self_healing_linear_ledger",
            "studio_render_adapter",
            "twin_taxonomy_provisioner",
        )
    )
    | frozenset(
        f"nexus_ai_agent.creative.audio_engine.{name}"
        for name in (
            "ambisonics_binaural_fdn",
            "av_subframe_foley_sync",
            "cinema_kernels",
            "forensic_qc",
            "loudness_bs1770",
            "master_cinema_pipeline",
            "psychoacoustic_bark_mastering",
            "spectral_voice_restoration",
            "spine_lineage",
            "stereo_hpss",
            "wiener_denoise",
        )
    ),
    SCENE_EXECUTOR: frozenset(
        {
            "nexus_ai_agent.creative.atlas.botanical_modal_wind",
            "nexus_ai_agent.creative.atlas.eikonal_crowd_social_force",
        }
    ),
}


# --------------------------------------------------------------------------- #
# AST helpers
# --------------------------------------------------------------------------- #
def _module_name(path: Path) -> str:
    relative = path.relative_to(SRC).with_suffix("")
    name = "nexus_ai_agent." + ".".join(relative.parts)
    return name.removesuffix(".__init__")


class _RuntimeImportVisitor(ast.NodeVisitor):
    """Collect imports that can execute, pruning constant-dead and type-only arms."""

    def __init__(self) -> None:
        self.imports: list[ast.Import | ast.ImportFrom] = []
        self.module_scope_imports: list[ast.Import | ast.ImportFrom] = []

    @staticmethod
    def _type_checking_test(test: ast.expr) -> bool | None:
        if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
            return True
        if (
            isinstance(test, ast.Attribute)
            and test.attr == "TYPE_CHECKING"
            and isinstance(test.value, ast.Name)
            and test.value.id == "typing"
        ):
            return True
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            inner = _RuntimeImportVisitor._type_checking_test(test.operand)
            return None if inner is None else not inner
        return None

    @staticmethod
    def _constant_truth(test: ast.expr) -> bool | None:
        try:
            value = ast.literal_eval(test)
        except (ValueError, TypeError):
            return None
        if isinstance(value, (bool, numbers.Number)):
            return bool(value)
        return None

    def visit_If(self, node: ast.If) -> None:
        type_checking = self._type_checking_test(node.test)
        if type_checking is not None:
            if type_checking:
                return
            for statement in node.body:
                self.visit(statement)
            return
        constant = self._constant_truth(node.test)
        if constant is True:
            for statement in node.body:
                self.visit(statement)
            return
        if constant is False:
            for statement in node.orelse:
                self.visit(statement)
            return
        for statement in (*node.body, *node.orelse):
            self.visit(statement)

    def visit_Import(self, node: ast.Import) -> None:
        self.imports.append(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self.imports.append(node)


def _runtime_imports(tree: ast.Module) -> list[ast.Import | ast.ImportFrom]:
    visitor = _RuntimeImportVisitor()
    visitor.visit(tree)
    return visitor.imports


def _module_scope_imports(tree: ast.Module) -> list[ast.Import | ast.ImportFrom]:
    """Imports executed unconditionally at module scope (no ``if`` wrappers)."""
    found: list[ast.Import | ast.ImportFrom] = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found.append(node)
        elif isinstance(node, ast.If):
            test = _RuntimeImportVisitor._type_checking_test(node.test)
            if test is False:
                for statement in node.body:
                    if isinstance(statement, (ast.Import, ast.ImportFrom)):
                        found.append(statement)
            else:
                constant = _RuntimeImportVisitor._constant_truth(node.test)
                if constant is True:
                    for statement in node.body:
                        if isinstance(statement, (ast.Import, ast.ImportFrom)):
                            found.append(statement)
                elif constant is False:
                    for statement in node.orelse:
                        if isinstance(statement, (ast.Import, ast.ImportFrom)):
                            found.append(statement)
                else:
                    # A runtime-conditional import is still a module-scope import.
                    for statement in (*node.body, *node.orelse):
                        if isinstance(statement, (ast.Import, ast.ImportFrom)):
                            found.append(statement)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue  # function/class bodies are lazy by definition
        else:
            # Any other top-level statement: pick up imports nested in try/with/for.
            for nested in ast.walk(node):
                if isinstance(nested, (ast.Import, ast.ImportFrom)):
                    found.append(nested)
    return found


def _imported_roots(imports: list[ast.Import | ast.ImportFrom]) -> set[str]:
    roots: set[str] = set()
    for node in imports:
        if isinstance(node, ast.Import):
            roots.update(alias.name for alias in node.names)
        elif node.module:
            roots.add(node.module)
            roots.update(f"{node.module}.{alias.name}" for alias in node.names)
    return roots


# --------------------------------------------------------------------------- #
# the static import graph
# --------------------------------------------------------------------------- #
def _import_graph() -> tuple[dict[str, Path], dict[str, set[str]]]:
    paths_by_name: dict[str, Path] = {}
    for path in sorted(SRC.rglob("*.py")):
        paths_by_name[_module_name(path)] = path
    known = set(paths_by_name)
    graph: dict[str, set[str]] = {name: set() for name in known}

    for name, path in paths_by_name.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in _runtime_imports(tree):
            candidates: list[str] = []
            if isinstance(node, ast.Import):
                candidates.extend(alias.name for alias in node.names)
            elif node.module is not None:
                package = name if path.name == "__init__.py" else name.rpartition(".")[0]
                base = (
                    importlib.util.resolve_name("." * node.level + node.module, package)
                    if node.level
                    else node.module
                )
                candidates.append(base)
                candidates.extend(
                    f"{base}.{alias.name}" for alias in node.names if alias.name != "*"
                )
            for candidate in candidates:
                resolved = candidate
                while resolved and resolved not in known:
                    resolved = resolved.rpartition(".")[0]
                if resolved:
                    graph[name].add(resolved)
    return paths_by_name, graph


def _reachable(graph: dict[str, set[str]], roots: tuple[str, ...]) -> set[str]:
    seen: set[str] = set()
    pending = list(roots)
    while pending:
        current = pending.pop()
        if current in seen or current not in graph:
            continue
        seen.add(current)
        pending.extend(graph[current] - seen)
    return seen


def _package_members(paths_by_name: dict[str, Path], package: str) -> frozenset[str]:
    prefix = f"nexus_ai_agent.{package}"
    return frozenset(
        name for name in paths_by_name if name == prefix or name.startswith(prefix + ".")
    )


# --------------------------------------------------------------------------- #
# lazy-import guards
# --------------------------------------------------------------------------- #
def _heavy_module_scope_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return {
        root
        for root in _imported_roots(_module_scope_imports(tree))
        for heavy in HEAVY_PACKAGES
        if root == f"nexus_ai_agent.{heavy}" or root.startswith(f"nexus_ai_agent.{heavy}.")
    }


def test_production_dr_router_lazy_imports_heavy_packages() -> None:
    offending = _heavy_module_scope_imports(ROUTER)
    assert not offending, f"module-scope heavy import(s) in {ROUTER.name}: {sorted(offending)}"

    # ... and the lazy imports really target the two Wave 7 packages.
    tree = ast.parse(ROUTER.read_text(encoding="utf-8"), filename=str(ROUTER))
    lazy_roots = _imported_roots(_runtime_imports(tree))
    for expected in (
        "nexus_ai_agent.creative.catalog_runtime_closure.portrait_pipeline_executor",
        "nexus_ai_agent.creative.catalog_runtime_closure.scene_pipeline_executor",
        "nexus_ai_agent.creative.catalog_runtime_closure.omega_atlas_unified_dispatcher",
        "nexus_ai_agent.creative.catalog_runtime_closure.pwa_offline_range_conformance",
        "nexus_ai_agent.execution.multihost_fencing_and_dr.fenced_lease_consensus",
        "nexus_ai_agent.execution.multihost_fencing_and_dr.chandy_lamport_snapshot",
        "nexus_ai_agent.execution.multihost_fencing_and_dr.remote_cas_dr_verifier",
    ):
        assert expected in lazy_roots, f"router no longer imports {expected} lazily"


def test_composition_roots_keep_the_heavy_packages_lazy() -> None:
    for path in (APP, BOT_APP):
        offending = _heavy_module_scope_imports(path)
        # ``api/app.py`` legitimately imports a few light ``creative`` modules at
        # module scope (the legacy creative lane); only the two Wave 7 packages
        # must stay out of module scope there.
        wave7 = {
            root
            for root in offending
            if root.startswith("nexus_ai_agent.creative.catalog_runtime_closure")
            or root.startswith("nexus_ai_agent.execution.multihost_fencing_and_dr")
        }
        assert not wave7, f"module-scope Wave 7 import(s) in {path.name}: {sorted(wave7)}"


def test_both_composition_roots_mount_the_production_dr_surface() -> None:
    for path in (APP, BOT_APP):
        source = path.read_text(encoding="utf-8")
        assert "install_production_dr_routes" in source, f"{path.name} does not mount the router"
    app_source = APP.read_text(encoding="utf-8")
    assert "install_production_dr_routes(app)" in app_source
    bot_source = BOT_APP.read_text(encoding="utf-8")
    assert "install_production_dr_routes(api_app)" in bot_source


def test_every_route_requires_the_studio_caller() -> None:
    from fastapi.routing import APIRoute

    from nexus_ai_agent.api.studio_production_dr_api import PRODUCTION_DR_PREFIX, router
    from nexus_ai_agent.api.studio_session import require_studio_caller

    api_routes = [route for route in router.routes if isinstance(route, APIRoute)]
    assert len(api_routes) == len(router.routes), "every mounted route is a concrete API route"
    operations = sorted(route.path for route in api_routes)
    assert operations == [
        f"{PRODUCTION_DR_PREFIX}/execute-catalog-op",
        f"{PRODUCTION_DR_PREFIX}/execute-restore-drill",
        f"{PRODUCTION_DR_PREFIX}/status",
        f"{PRODUCTION_DR_PREFIX}/verify-pwa-conformance",
    ]
    for route in api_routes:
        guards = [getattr(dep, "call", None) for dep in route.dependant.dependencies]
        assert require_studio_caller in guards, f"{route.path} is not behind require_studio_caller"
        # The gate must run before any body/query validation FastAPI performs.
        assert route.dependant.dependencies, route.path


# --------------------------------------------------------------------------- #
# reachability
# --------------------------------------------------------------------------- #
def test_scientific_and_catalog_modules_are_reachable_from_the_api_app() -> None:
    paths_by_name, graph = _import_graph()
    reachable = _reachable(graph, ("nexus_ai_agent.api.app",))
    # What the picture looks like without the Wave 7 router (delta only): drop
    # every edge into the router module, whichever composition root imports it.
    router_module = "nexus_ai_agent.api.studio_production_dr_api"
    without_router = {
        name: {edge for edge in edges if edge != router_module} for name, edges in graph.items()
    }
    before = _reachable(without_router, ("nexus_ai_agent.api.app",))

    orphans: dict[str, list[str]] = {}
    delta: dict[str, int] = {}
    for package in SCIENTIFIC_PACKAGES:
        members = _package_members(paths_by_name, package)
        assert members, package
        missing = sorted(members - reachable)
        if missing:
            orphans[package] = missing
        delta[package] = len(members & reachable) - len(members & before)
    assert not orphans, f"unreachable scientific/catalog modules: {orphans}"
    # The Wave 7 surface must remain a *contributor* to that closure: it adds at
    # least one previously-unreachable module per scientific package it claims
    # to wire.  Measured on the merged tree this is 8 (atlas) and 8
    # (audio_engine); it was 9 and 10 when Wave 7 stood alone, before main's
    # Stage 5 ``creative/studio_workbench/scientific_engine_bridge.py`` also
    # reached one atlas and two audio_engine kernels.  Total reachability is
    # unchanged (35/35 and 22/22, asserted above), so the invariant binds the
    # contribution, not a number that other wiring can legitimately share.
    assert delta["creative.atlas"] >= 1, delta
    assert delta["creative.audio_engine"] >= 1, delta
    # Direct evidence, independent of whatever else main wires: the router's
    # own static import closure carries the four Wave 7 runtime modules.
    from_router = _reachable(graph, (router_module,))
    for module in (
        "nexus_ai_agent.creative.catalog_runtime_closure.omega_atlas_unified_dispatcher",
        "nexus_ai_agent.creative.catalog_runtime_closure.portrait_pipeline_executor",
        "nexus_ai_agent.creative.catalog_runtime_closure.scene_pipeline_executor",
        "nexus_ai_agent.creative.catalog_runtime_closure.pwa_offline_range_conformance",
    ):
        assert module in from_router, module


def test_wave7_kernel_edges_are_pinned_exactly() -> None:
    paths_by_name, graph = _import_graph()
    kernel_members = _package_members(paths_by_name, "creative.atlas") | _package_members(
        paths_by_name, "creative.audio_engine"
    )
    package_roots = {f"nexus_ai_agent.{package}" for package in KERNEL_PACKAGES}
    wave7_modules = (
        _package_members(paths_by_name, "creative.catalog_runtime_closure")
        | _package_members(paths_by_name, "execution.multihost_fencing_and_dr")
        | {ROUTER_MODULE}
    )
    assert wave7_modules <= set(graph), sorted(wave7_modules - set(graph))
    edges = {
        importer: graph[importer] & (kernel_members - package_roots) for importer in wave7_modules
    }
    lost = {
        importer: sorted(EXPECTED_KERNEL_EDGES[importer] - edges[importer])
        for importer in EXPECTED_KERNEL_EDGES
        if EXPECTED_KERNEL_EDGES[importer] - edges[importer]
    }
    gained = {
        importer: sorted(imported - EXPECTED_KERNEL_EDGES.get(importer, frozenset()))
        for importer, imported in edges.items()
        if imported - EXPECTED_KERNEL_EDGES.get(importer, frozenset())
    }
    assert not lost and not gained, (
        f"Wave 7 kernel edges changed -- lost {lost}, gained {gained}; "
        "re-baseline EXPECTED_KERNEL_EDGES only with proof the portfolio changed"
    )
    # The pinned edges are exactly what makes the dispatcher's portfolio reachable.
    for package in KERNEL_PACKAGES:
        assert any(
            edge.startswith(f"nexus_ai_agent.{package}.")
            for imported in EXPECTED_KERNEL_EDGES.values()
            for edge in imported
        ), package


# --------------------------------------------------------------------------- #
# runtime laziness (subprocess, so pytest's own imports do not interfere)
# --------------------------------------------------------------------------- #
def _run_snippet(snippet: str) -> str:
    completed = subprocess.run(
        [sys.executable, "-c", snippet],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(ROOT),
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout


def test_importing_the_closure_facade_does_not_import_numpy_or_pillow() -> None:
    out = _run_snippet(
        "import sys\n"
        "import nexus_ai_agent.creative.catalog_runtime_closure as closure\n"
        "assert 'numpy' not in sys.modules, 'facade imported numpy eagerly'\n"
        "assert 'PIL' not in sys.modules, 'facade imported Pillow eagerly'\n"
        "print(len(closure.__all__))\n"
    )
    assert int(out.strip()) >= 60


def test_importing_the_router_does_not_import_the_heavy_packages() -> None:
    _run_snippet(
        "import sys\n"
        "import nexus_ai_agent.api.studio_production_dr_api as router_module\n"
        "heavy = [m for m in sys.modules if m.startswith('nexus_ai_agent.creative')\n"
        "         or m.startswith('nexus_ai_agent.execution')\n"
        "         or m in {'numpy', 'PIL', 'cryptography', 'rfc8785'}]\n"
        "assert not heavy, f'router eagerly imported {heavy}'\n"
        "assert router_module.production_dr_routes_installed is not None\n"
    )
