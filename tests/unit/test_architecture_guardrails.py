"""Static AST architecture and source-size guardrails for AgentForge.

Runs purely via stdlib `ast` and `pathlib` so it works identically on POSIX and Windows.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "agentforge"

MAX_PRODUCTION_SOURCE_LINES = 500

# Ratchet-only legacy budgets for pre-existing oversized modules.
# Rules:
# 1. Never add new files here.
# 2. Never raise an existing budget; only shrink or delete entries as modules are split.
LEGACY_SIZE_BUDGETS: dict[str, int] = {
    "reviews/service.py": 1366,
    "stages/stage2.py": 1135,
    "control/controller.py": 1025,
    "stages/stage3.py": 990,
    "kernel/git_manager.py": 785,
    "kernel/gates.py": 716,
    "kernel/store.py": 696,
    "server/managed_config.py": 526,
}

WEB_AND_CLI_FRAMEWORKS = frozenset({"fastapi", "starlette", "uvicorn", "typer", "rich", "click"})

EXTERNAL_RUNTIME_CALLERS = frozenset(
    {"adapters", "stages", "engine", "control", "requirements", "reviews", "server", "cli"}
)

FORBIDDEN_TOP_LEVEL_IMPORTS: dict[str, frozenset[str]] = {
    "contracts": WEB_AND_CLI_FRAMEWORKS,
    "config": WEB_AND_CLI_FRAMEWORKS,
    "kernel": WEB_AND_CLI_FRAMEWORKS,
    "prompts": WEB_AND_CLI_FRAMEWORKS,
    "adapters": WEB_AND_CLI_FRAMEWORKS,
    "mcp_runtime": WEB_AND_CLI_FRAMEWORKS,
    "external_gate": WEB_AND_CLI_FRAMEWORKS,
    "stages": WEB_AND_CLI_FRAMEWORKS,
    "engine": WEB_AND_CLI_FRAMEWORKS,
    "control": WEB_AND_CLI_FRAMEWORKS,
    "requirements": WEB_AND_CLI_FRAMEWORKS,
    "reviews": WEB_AND_CLI_FRAMEWORKS,
}

FORBIDDEN_INTERNAL_IMPORTS: dict[str, frozenset[str]] = {
    "contracts": frozenset(
        {
            "config",
            "kernel",
            "prompts",
            "adapters",
            "mcp_runtime",
            "external_gate",
            "stages",
            "engine",
            "control",
            "requirements",
            "reviews",
            "server",
            "cli",
        }
    ),
    "config": frozenset(
        {
            "contracts",
            "kernel",
            "prompts",
            "adapters",
            "mcp_runtime",
            "external_gate",
            "stages",
            "engine",
            "control",
            "requirements",
            "reviews",
            "server",
            "cli",
        }
    ),
    "kernel": EXTERNAL_RUNTIME_CALLERS | {"mcp_runtime", "external_gate"},
    "prompts": EXTERNAL_RUNTIME_CALLERS | {"mcp_runtime", "external_gate"},
    "adapters": frozenset(
        {"stages", "engine", "control", "requirements", "reviews", "external_gate", "server", "cli"}
    ),
    "mcp_runtime": EXTERNAL_RUNTIME_CALLERS | {"external_gate"},
    "external_gate": EXTERNAL_RUNTIME_CALLERS,
    "stages": frozenset({"server", "cli"}),
    "engine": frozenset({"server", "cli"}),
    "control": frozenset({"server", "cli"}),
    "requirements": frozenset({"server", "cli"}),
    "reviews": frozenset({"server", "cli"}),
    "server": frozenset({"cli"}),
}


def _iter_imported_modules_from_source(source: str, rel: Path) -> list[tuple[int, str]]:
    tree = ast.parse(source, filename=rel.as_posix())
    # Current package parts, e.g. ("agentforge", "requirements") for requirements/controller.py
    pkg_parts = ("agentforge", *rel.parts[:-1])
    imports: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                up = node.level - 1
                base_parts = pkg_parts[:-up] if up > 0 else pkg_parts
                base = ".".join(base_parts)
                if node.module:
                    resolved = f"{base}.{node.module}" if base else node.module
                    imports.append((node.lineno, resolved))
                else:
                    for alias in node.names:
                        resolved = f"{base}.{alias.name}" if base else alias.name
                        imports.append((node.lineno, resolved))
            elif node.module:
                imports.append((node.lineno, node.module))
                if node.module == "agentforge":
                    for alias in node.names:
                        imports.append((node.lineno, f"agentforge.{alias.name}"))
    return imports


def _check_source_layer_violations(source: str, rel: Path) -> list[str]:
    if len(rel.parts) < 2:
        return []
    pkg = rel.parts[0]
    forbidden_ext = FORBIDDEN_TOP_LEVEL_IMPORTS.get(pkg, frozenset())
    forbidden_int = FORBIDDEN_INTERNAL_IMPORTS.get(pkg, frozenset())
    if not forbidden_ext and not forbidden_int:
        return []

    violations: list[str] = []
    for lineno, module in _iter_imported_modules_from_source(source, rel):
        top = module.split(".")[0]
        if top in forbidden_ext:
            violations.append(
                f"{rel.as_posix()}:{lineno} imports forbidden framework '{module}'"
            )
        elif top == "agentforge":
            parts = module.split(".")
            if len(parts) >= 2 and parts[1] in forbidden_int:
                violations.append(
                    f"{rel.as_posix()}:{lineno} violates layer boundary importing '{module}'"
                )
    return violations


def test_layered_architecture_dependencies() -> None:
    violations: list[str] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        rel = path.relative_to(SRC_ROOT)
        violations.extend(_check_source_layer_violations(path.read_text(encoding="utf-8"), rel))
    assert violations == [], "Architecture boundary violations:\n" + "\n".join(violations)


def test_architecture_guardrail_catches_relative_and_root_imports() -> None:
    rel = Path("requirements/sample.py")
    assert _check_source_layer_violations("from ..server import app\n", rel)
    assert _check_source_layer_violations("from .. import server\n", rel)
    assert _check_source_layer_violations("from agentforge import server\n", rel)
    assert not _check_source_layer_violations("from .models import DeliveryPlan\n", rel)
    assert not _check_source_layer_violations("from ..kernel.store import EventLog\n", rel)
    assert _check_source_layer_violations("from ..requirements import controller\n", Path("mcp_runtime/client.py"))
    assert _check_source_layer_violations("from ..external_gate import gate\n", Path("kernel/run.py"))
    assert not _check_source_layer_violations("from ..mcp_runtime import client\n", Path("external_gate/gate.py"))


def test_production_python_modules_respect_size_guardrails() -> None:
    oversized: list[str] = []
    stale_budgets: list[str] = []
    seen_rel_paths: set[str] = set()

    for path in sorted(SRC_ROOT.rglob("*.py")):
        rel = path.relative_to(SRC_ROOT).as_posix()
        seen_rel_paths.add(rel)
        line_count = len(path.read_text(encoding="utf-8").splitlines())
        budget = LEGACY_SIZE_BUDGETS.get(rel)
        if budget is None:
            if line_count > MAX_PRODUCTION_SOURCE_LINES:
                oversized.append(f"{rel} ({line_count} > {MAX_PRODUCTION_SOURCE_LINES})")
        else:
            if line_count > budget:
                oversized.append(f"{rel} ({line_count} > legacy budget {budget})")
            elif line_count <= MAX_PRODUCTION_SOURCE_LINES:
                stale_budgets.append(
                    f"{rel} ({line_count} <= {MAX_PRODUCTION_SOURCE_LINES}; remove from LEGACY_SIZE_BUDGETS)"
                )

    for rel in sorted(set(LEGACY_SIZE_BUDGETS) - seen_rel_paths):
        stale_budgets.append(f"{rel} (file removed; remove from LEGACY_SIZE_BUDGETS)")

    assert not oversized, "Production modules exceed line budget:\n" + "\n".join(oversized)
    assert not stale_budgets, "Legacy size budgets need cleanup:\n" + "\n".join(stale_budgets)
