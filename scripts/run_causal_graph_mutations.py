"""Serial, isolated AST mutations of bounded causal analysis.

Run from the repository root with the project's test environment installed.
A mutant is a kill only for pytest exit code 1 with failed tests and no errors.
All mutations happen in a temporary source copy, never the checkout.
"""

from __future__ import annotations

import ast
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
SOURCE = Path("nexus_ai_agent/memory/causal_graph.py")
TEST = ROOT / "tests/unit/memory/test_causal_graph.py"

# Each original and replacement is a single AST statement. Occurrence is
# one-based where an identical direction transition appears more than once.
MUTANTS = (
    (
        "upward_direction",
        "queue.extend((parent, True) for parent in parents[node])",
        "queue.extend((parent, False) for parent in parents[node])",
        1,
    ),
    (
        "downward_direction",
        "queue.extend((child, False) for child in children[node])",
        "queue.extend((child, True) for child in children[node])",
        1,
    ),
    (
        "collider_activation",
        "if node in ancestors_of_observed:\n"
        "    queue.extend((parent, True) for parent in parents[node])",
        "if False:\n    queue.extend((parent, True) for parent in parents[node])",
        1,
    ),
    (
        "observed_ancestors",
        "ancestors_of_observed = _reachable(zs, parents)",
        "ancestors_of_observed = set()",
        1,
    ),
    (
        "exposure_edge_removal",
        "if parent not in excluded_outgoing:\n"
        "    parents[child].append(parent)\n    children[parent].append(child)",
        "if True:\n    parents[child].append(parent)\n    children[parent].append(child)",
        1,
    ),
    (
        "descendant_exclusion",
        "eligible = sorted(set(graph.nodes) - descendants - ys)",
        "eligible = sorted(set(graph.nodes) - xs - ys)",
        1,
    ),
    (
        "candidate_ordering",
        "eligible = sorted(set(graph.nodes) - descendants - ys)",
        "eligible = sorted(set(graph.nodes) - descendants - ys, reverse=True)",
        1,
    ),
    (
        "budget_boundary",
        "if evaluations == max_evaluations:\n"
        "    return BackdoorSearchResult(SearchStatus.SEARCH_BUDGET_EXHAUSTED, "
        "None, evaluations, len(eligible))",
        "if evaluations > max_evaluations:\n"
        "    return BackdoorSearchResult(SearchStatus.SEARCH_BUDGET_EXHAUSTED, "
        "None, evaluations, len(eligible))",
        1,
    ),
    (
        "exhaustion_status",
        "return BackdoorSearchResult(SearchStatus.SEARCH_BUDGET_EXHAUSTED, "
        "None, evaluations, len(eligible))",
        "return BackdoorSearchResult(SearchStatus.NO_VALID_SET, None, evaluations, len(eligible))",
        1,
    ),
    (
        "exhaustive_status",
        "return BackdoorSearchResult(SearchStatus.NO_VALID_SET, None, evaluations, len(eligible))",
        "return BackdoorSearchResult(SearchStatus.SEARCH_BUDGET_EXHAUSTED, "
        "None, evaluations, len(eligible))",
        1,
    ),
)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class ReplaceStatement(ast.NodeTransformer):
    def __init__(self, original: str, replacement: str, occurrence: int) -> None:
        self.original = ast.dump(ast.parse(original).body[0], include_attributes=False)
        self.replacement = ast.parse(replacement).body[0]
        self.occurrence = occurrence
        self.matches = 0
        self.replaced = 0

    def generic_visit(self, node: ast.AST) -> ast.AST:
        if isinstance(node, ast.stmt) and ast.dump(node, include_attributes=False) == self.original:
            self.matches += 1
            if self.matches == self.occurrence:
                self.replaced += 1
                return ast.copy_location(self.replacement, node)
        return super().generic_visit(node)


def run_tests(source_root: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(source_root)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-o", "addopts=", "--noconftest", str(TEST)],
        cwd=ROOT,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=120,
        check=False,
    )


def main() -> int:
    original_path = ROOT / "src" / SOURCE
    original_bytes = original_path.read_bytes()
    before = digest(original_path)
    print(f"source_sha256_before={before}", flush=True)
    killed = 0
    try:
        with tempfile.TemporaryDirectory(prefix="nexus-causal-mutants-") as temp:
            source_root = Path(temp) / "src"
            shutil.copytree(
                ROOT / "src", source_root, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
            )
            target = source_root / SOURCE
            baseline = run_tests(source_root)
            if baseline.returncode != 0:
                print("BASELINE_FAILED\n" + baseline.stdout, flush=True)
                return 1
            for name, old, new, occurrence in MUTANTS:
                tree = ast.parse(original_bytes.decode("utf-8"))
                transformer = ReplaceStatement(old, new, occurrence)
                transformed = transformer.visit(tree)
                if transformer.replaced != 1:
                    print(f"INVALID {name}: target not uniquely replaced", flush=True)
                    continue
                ast.fix_missing_locations(transformed)
                try:
                    compile(transformed, str(target), "exec")
                    target.write_text(ast.unparse(transformed) + "\n", encoding="utf-8")
                    result = run_tests(source_root)
                except (SyntaxError, subprocess.TimeoutExpired) as exc:
                    print(f"INVALID_OR_NOT_RUN {name}: {exc}", flush=True)
                    continue
                finally:
                    target.write_bytes(original_bytes)
                    shutil.rmtree(target.parent / "__pycache__", ignore_errors=True)
                    if digest(target) != before:
                        raise RuntimeError("temporary source restoration failed")
                if (
                    result.returncode == 1
                    and "FAILED " in result.stdout
                    and "ERROR " not in result.stdout
                ):
                    killed += 1
                    print(f"VALID_KILL {name}", flush=True)
                else:
                    print(
                        f"SURVIVED_OR_INVALID {name} exit={result.returncode}\n{result.stdout}",
                        flush=True,
                    )
    finally:
        after = digest(original_path)
        print(f"source_sha256_after={after}", flush=True)
    print(f"VALID_KILL={killed}/{len(MUTANTS)}", flush=True)
    return 0 if before == after and killed == len(MUTANTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
