"""Deterministic engineering gates: PlanGate, ScopeGuard, TestScope, TestRegression, DiffSecrets, BASIC, EvidenceSufficiency, ReportValidity."""

from __future__ import annotations

import difflib
import re
import shutil
import subprocess
import tempfile
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path

import pathspec

from agentforge.contracts.impl import TaskDAGArtifact
from agentforge.contracts.verify import ACVerdict, AuditDraft, TestReportArtifact
from agentforge.kernel.git_manager import GitManager


@dataclass
class GateResult:
    passed: bool
    gate_name: str
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    details: dict = field(default_factory=dict)


def _norm_rel(rel_path: str) -> str:
    p = rel_path.strip()
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _build_spec(patterns: list[str]) -> pathspec.PathSpec:
    return pathspec.PathSpec.from_lines("gitignore", patterns)


def matches_patterns(rel_path: str, patterns: list[str]) -> bool:
    norm = _norm_rel(rel_path)
    spec = _build_spec(patterns)
    return spec.match_file(norm)


# ---------------------------------------------------------------------------
# 1. Plan Gate (FR-S2-04 & TD §7.1)
# ---------------------------------------------------------------------------
def run_plan_gate(
    dag: TaskDAGArtifact,
    required_acs: list[str],
    require_tasks_acs: bool = False,
) -> GateResult:
    """Validate TaskDAG: unique IDs, no cycles (Kahn topological sort), wave calculation,
    100% required AC coverage, and zero same-wave expected_files overlap.
    Mutates `task.wave` in-place when valid.
    """
    errors: list[str] = []
    if not dag.tasks:
        return GateResult(passed=False, gate_name="plan_gate", errors=["TaskDAG must contain at least one TASK-*"])

    effective_required_acs = list(required_acs)
    if require_tasks_acs:
        if not dag.acceptance_criteria:
            errors.append("In --lite or manual mode, tasks.yaml must declare at least one acceptance_criteria (AC-*)")
        else:
            effective_required_acs = [ac.id for ac in dag.acceptance_criteria if ac.required]
            if not effective_required_acs:
                errors.append("tasks.yaml must declare at least one required AC-*")

    task_map = {}
    for t in dag.tasks:
        if t.id in task_map:
            errors.append(f"Duplicate task ID: {t.id}")
        task_map[t.id] = t

    # Dependency existence & Kahn's algorithm for cycle detection + wave calculation
    in_degree: dict[str, int] = {tid: 0 for tid in task_map}
    dependents: dict[str, list[str]] = defaultdict(list)

    for tid, task in task_map.items():
        for dep in task.depends_on:
            if dep == tid:
                errors.append(f"Task {tid} cannot depend on itself")
            elif dep not in task_map:
                errors.append(f"Task {tid} depends on unknown task '{dep}'")
            else:
                dependents[dep].append(tid)
                in_degree[tid] += 1

    if errors:
        return GateResult(passed=False, gate_name="plan_gate", errors=errors)

    # Kahn topological layering -> waves (1-indexed)
    queue: deque[str] = deque(sorted(tid for tid, deg in in_degree.items() if deg == 0))
    wave_of: dict[str, int] = {}
    visited = 0
    current_wave = 0

    while queue:
        current_wave += 1
        wave_size = len(queue)
        next_layer: list[str] = []
        for _ in range(wave_size):
            tid = queue.popleft()
            wave_of[tid] = current_wave
            visited += 1
            for nxt in sorted(dependents[tid]):
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    next_layer.append(nxt)
        for nxt in sorted(next_layer):
            queue.append(nxt)

    if visited != len(task_map):
        cyclic = sorted(tid for tid in task_map if tid not in wave_of)
        errors.append(f"TaskDAG contains dependency cycle involving: {', '.join(cyclic)}")
        return GateResult(passed=False, gate_name="plan_gate", errors=errors)

    # Assign computed waves
    waves: dict[int, list[str]] = defaultdict(list)
    for tid, w in wave_of.items():
        task_map[tid].wave = w
        waves[w].append(tid)

    # Check required AC coverage (100% of required ACs must be referenced by at least one task)
    covered_acs: set[str] = set()
    for t in dag.tasks:
        covered_acs.update(t.ac_refs)
    missing_acs = [ac for ac in effective_required_acs if ac not in covered_acs]
    if missing_acs:
        errors.append(f"Required ACs not covered by any task: {', '.join(missing_acs)}")

    # Check same-wave expected_files overlap
    for w, tids in sorted(waves.items()):
        file_owners: dict[str, list[str]] = defaultdict(list)
        for tid in tids:
            for ef in task_map[tid].expected_files:
                norm_ef = _norm_rel(ef)
                file_owners[norm_ef].append(tid)
        for fpath, owners in sorted(file_owners.items()):
            if len(owners) > 1:
                errors.append(
                    f"Wave {w} file overlap on '{fpath}' between tasks {', '.join(owners)}; "
                    "add depends_on to serialize them."
                )

    return GateResult(
        passed=len(errors) == 0,
        gate_name="plan_gate",
        errors=errors,
        details={"waves": {str(w): tids for w, tids in sorted(waves.items())}},
    )


# ---------------------------------------------------------------------------
# 2. Scope Guard & Test Scope Guard (FR-S2-07, FR-S3-03, FR-S3-05)
# ---------------------------------------------------------------------------
def run_scope_guard(
    changed_files: list[str],
    protected_paths: list[str],
    run_slug: str,
    allow_spec_edit: bool = False,
) -> GateResult:
    """Block downstream edits to spec/* and configured protected_paths."""
    errors: list[str] = []
    spec_prefix = f".agentforge/runs/{run_slug}/spec/"
    for f in changed_files:
        norm = _norm_rel(f)
        if not allow_spec_edit and norm.startswith(spec_prefix):
            errors.append(f"Scope violation: downstream step modified protected spec artifact '{norm}'")
        elif matches_patterns(norm, protected_paths):
            errors.append(f"Scope violation: modified protected path '{norm}'")
    return GateResult(passed=len(errors) == 0, gate_name="scope_guard", errors=errors)


def run_test_scope_guard(
    changed_files: list[str],
    test_file_patterns: list[str],
    run_slug: str,
) -> GateResult:
    """FR-S3-05: Allow ONLY files matching test_file_patterns (supporting same-directory test files
    like service_test.go while blocking service.go and spec/*).
    """
    errors: list[str] = []
    spec_prefix = f".agentforge/runs/{run_slug}/spec/"
    for f in changed_files:
        norm = _norm_rel(f)
        if norm.startswith(spec_prefix):
            errors.append(f"Test scope violation: cannot modify spec file '{norm}'")
        elif not matches_patterns(norm, test_file_patterns):
            errors.append(
                f"Test scope violation: '{norm}' does not match allowed test_file_patterns "
                "(production code modifications are forbidden during S3-TestGen)"
            )
    return GateResult(passed=len(errors) == 0, gate_name="test_scope_guard", errors=errors)


# ---------------------------------------------------------------------------
# 3. Test Regression Guard (TD §7.1 - reused in Stage 2 & Stage 3)
# ---------------------------------------------------------------------------
_SKIP_ONLY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("js_skip_only", re.compile(r"\b(?:it|test|describe|context)\.(?:skip|only)\s*\(")),
    ("js_xit_xdescribe", re.compile(r"\b(?:xit|xdescribe|fit|fdescribe)\s*\(")),
    ("pytest_skip_xfail", re.compile(r"@pytest\.mark\.(?:skip|skipif|xfail)\b")),
    ("unittest_skip", re.compile(r"@?unittest\.skip(?:If|Unless)?\b")),
    ("go_t_skip", re.compile(r"\bt\.Skip(?:f|Now)?\s*\(")),
]

_TEST_FUNC_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"^\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\s*\("),
    re.compile(r"^\s*func\s+(Test[A-Za-z0-9_]+)\s*\("),
    re.compile(r"^\s*(?:it|test)\s*\(\s*['\"]([^'\"]+)['\"]"),
]


def _extract_test_func_name(line: str) -> str | None:
    for pat in _TEST_FUNC_PATTERNS:
        m = pat.search(line)
        if m:
            return m.group(1)
    return None


def parse_unified_diff_by_file(diff_text: str) -> dict[str, tuple[list[str], list[str]]]:
    """Parse `git diff -M -U0` into {file_path: (added_lines, removed_lines)}."""
    result: dict[str, tuple[list[str], list[str]]] = {}
    old_file: str | None = None
    current_file: str | None = None
    in_hunk = False

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            old_file = None
            current_file = None
            in_hunk = False
        elif line.startswith("--- "):
            raw = line[4:].strip()
            if raw == "/dev/null":
                old_file = None
            else:
                old_file = raw[2:] if raw.startswith("a/") else raw
        elif line.startswith("+++ "):
            raw = line[4:].strip()
            if raw == "/dev/null":
                current_file = old_file
            else:
                current_file = raw[2:] if raw.startswith("b/") else raw
            if current_file is not None:
                result.setdefault(current_file, ([], []))
        elif line.startswith("@@ "):
            in_hunk = True
        elif in_hunk and current_file is not None:
            if line.startswith("+") and not line.startswith("+++"):
                result[current_file][0].append(line[1:])
            elif line.startswith("-") and not line.startswith("---"):
                result[current_file][1].append(line[1:])
    return result


_ASSERTION_LINE_RE = re.compile(
    r"\b(?:expect|assert|assertEqual|assertTrue|assertFalse|assertRaises|t\.Error|t\.Fatal|require\.|assert\.)\b"
)


def _parse_unified_diff_hunks(diff_text: str) -> dict[str, list[tuple[list[str], list[str]]]]:
    """Parse unified diff into {file_path: [(added_lines, removed_lines), ...]} per hunk."""
    result: dict[str, list[tuple[list[str], list[str]]]] = {}
    current_file: str | None = None
    current_hunk: tuple[list[str], list[str]] | None = None
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 4:
                current_file = parts[3][2:] if parts[3].startswith("b/") else parts[3]
                result.setdefault(current_file, [])
                current_hunk = None
        elif line.startswith("+++ "):
            p = line[4:].strip()
            if p != "/dev/null":
                current_file = p[2:] if p.startswith("b/") else p
                result.setdefault(current_file, [])
        elif line.startswith("@@ ") and current_file is not None:
            current_hunk = ([], [])
            result[current_file].append(current_hunk)
        elif current_file is not None and current_hunk is not None:
            if line.startswith("+") and not line.startswith("+++"):
                current_hunk[0].append(line[1:])
            elif line.startswith("-") and not line.startswith("---"):
                current_hunk[1].append(line[1:])
    return result


def run_test_regression_guard(
    diff_text: str,
    test_file_patterns: list[str],
) -> GateResult:
    """Scan ONLY changed files matching test_file_patterns for added skip/only/xfail markers
    or deleted test functions without same-name replacement (TD §7.1).

    High-confidence test renames (same-hunk replacement or similarity >= 0.65) are downgraded
    to warnings ONLY when all anti-cheat guardrails hold:
      1. No skip/only/xfail markers were added in the file;
      2. Total test count in the file did not decrease (added >= removed);
      3. Assertions in the file were not net-reduced.
    """
    by_file = parse_unified_diff_by_file(diff_text)
    hunks_by_file = _parse_unified_diff_hunks(diff_text)
    errors: list[str] = []
    warnings: list[str] = []
    renamed_tests: list[dict[str, str]] = []

    for fpath, (added, removed) in by_file.items():
        if not matches_patterns(fpath, test_file_patterns):
            continue

        # 1. Detect newly added skip/only/xfail directives (always hard error)
        file_skip_errors: list[str] = []
        for line in added:
            for label, pat in _SKIP_ONLY_PATTERNS:
                if pat.search(line):
                    file_skip_errors.append(
                        f"测试防退化拦截：文件「{fpath}」新增了跳过/仅跑标记（{label}）：{line.strip()}"
                    )
        errors.extend(file_skip_errors)

        # 2. Detect removed test declarations vs added declarations
        removed_funcs = {name for line in removed if (name := _extract_test_func_name(line))}
        added_funcs = {name for line in added if (name := _extract_test_func_name(line))}
        deleted_only = sorted(removed_funcs - added_funcs)
        added_only = sorted(added_funcs - removed_funcs)
        if not deleted_only:
            continue

        # Anti-cheat guardrails for rename downgrade
        removed_asserts = sum(1 for line in removed if _ASSERTION_LINE_RE.search(line))
        added_asserts = sum(1 for line in added if _ASSERTION_LINE_RE.search(line))
        guardrails_ok = (
            len(file_skip_errors) == 0
            and len(added_funcs) >= len(removed_funcs)
            and added_asserts >= removed_asserts
        )

        matched_deleted: set[str] = set()
        matched_added: set[str] = set()

        if guardrails_ok and added_only:
            # Signal 1: Same-hunk in-place rename (strongest signal)
            for h_added, h_removed in hunks_by_file.get(fpath, []):
                h_del = [
                    name
                    for line in h_removed
                    if (name := _extract_test_func_name(line))
                    and name in deleted_only
                    and name not in matched_deleted
                ]
                h_add = [
                    name
                    for line in h_added
                    if (name := _extract_test_func_name(line))
                    and name in added_only
                    and name not in matched_added
                ]
                h_rem_asserts = sum(1 for line in h_removed if _ASSERTION_LINE_RE.search(line))
                h_add_asserts = sum(1 for line in h_added if _ASSERTION_LINE_RE.search(line))
                if h_del and h_add and h_add_asserts >= h_rem_asserts:
                    # Pair best matches within this hunk
                    for old_fn in h_del:
                        best_new: str | None = None
                        best_score = 0.0
                        for new_fn in h_add:
                            if new_fn in matched_added:
                                continue
                            score = difflib.SequenceMatcher(None, old_fn.lower(), new_fn.lower()).ratio()
                            if score > best_score:
                                best_score = score
                                best_new = new_fn
                        # In same hunk, accept >= 0.45 similarity (or exact 1-to-1 in-place header edit)
                        if best_new is not None and (best_score >= 0.45 or (len(h_del) == 1 and len(h_add) == 1)):
                            matched_deleted.add(old_fn)
                            matched_added.add(best_new)
                            renamed_tests.append({"file": fpath, "from": old_fn, "to": best_new})
                            warnings.append(
                                f"检测到测试改名（文件「{fpath}」）：「{old_fn}」→「{best_new}」"
                            )

            # Signal 2: Cross-hunk name similarity (greedy 1-to-1, threshold >= 0.65)
            rem_del = [fn for fn in deleted_only if fn not in matched_deleted]
            rem_add = [fn for fn in added_only if fn not in matched_added]
            candidates: list[tuple[float, str, str]] = []
            for old_fn in rem_del:
                for new_fn in rem_add:
                    score = difflib.SequenceMatcher(None, old_fn.lower(), new_fn.lower()).ratio()
                    if score >= 0.65:
                        candidates.append((score, old_fn, new_fn))
            candidates.sort(key=lambda item: item[0], reverse=True)
            for _, old_fn, new_fn in candidates:
                if old_fn in matched_deleted or new_fn in matched_added:
                    continue
                matched_deleted.add(old_fn)
                matched_added.add(new_fn)
                renamed_tests.append({"file": fpath, "from": old_fn, "to": new_fn})
                warnings.append(
                    f"检测到测试改名（文件「{fpath}」）：「{old_fn}」→「{new_fn}」"
                )

        # Remaining unmatched deleted tests remain hard errors
        for fn in deleted_only:
            if fn not in matched_deleted:
                errors.append(
                    f"测试防退化拦截：文件「{fpath}」中原有用例「{fn}」被删除（未找到同名或高相似度替代用例）"
                )

    return GateResult(
        passed=len(errors) == 0,
        gate_name="test_regression_guard",
        errors=errors,
        warnings=warnings,
        details={"renamed_tests": renamed_tests} if renamed_tests else {},
    )


# ---------------------------------------------------------------------------
# 4. Diff Incremental Secret Scanner (TD §7.1)
# ---------------------------------------------------------------------------
_LOCKFILE_EXCLUDES = {
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "uv.lock",
    "poetry.lock",
    "go.sum",
    "Cargo.lock",
}

_HIGH_CONF_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("openai_or_anthropic_key", re.compile(r"\bsk-(?:proj-|ant-api\d+-)?[A-Za-z0-9_\-]{20,}\b")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,}\b")),
    ("private_key_header", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
]


def _scan_with_gitleaks(added_payload: str) -> list[str] | None:
    gitleaks_bin = shutil.which("gitleaks")
    if not gitleaks_bin:
        return None
    try:
        res = subprocess.run(
            [gitleaks_bin, "stdin", "--no-banner", "--redact"],
            input=added_payload,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if res.returncode == 0:
            return []
        return [f"gitleaks detected potential secret in added diff lines: {res.stderr.strip() or res.stdout.strip()}"]
    except Exception:
        return None


def _scan_with_detect_secrets(added_by_file: dict[str, list[str]]) -> list[str]:
    findings: list[str] = []
    try:
        from detect_secrets.core.scan import scan_file
        from detect_secrets.settings import transient_settings
    except Exception:
        return findings

    plugins = [
        {"name": "AWSKeyDetector"},
        {"name": "ArtifactoryDetector"},
        {"name": "AzureStorageKeyDetector"},
        {"name": "GitHubTokenDetector"},
        {"name": "GitLabTokenDetector"},
        {"name": "OpenAIDetector"},
        {"name": "PrivateKeyDetector"},
        {"name": "SlackDetector"},
        {"name": "StripeDetector"},
        {"name": "TwilioKeyDetector"},
    ]
    with tempfile.TemporaryDirectory(prefix="af_sec_") as tmpdir:
        for idx, (fpath, lines) in enumerate(added_by_file.items()):
            if not lines:
                continue
            tmp_file = Path(tmpdir) / f"chunk_{idx}.txt"
            tmp_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
            with transient_settings({"plugins_used": plugins}):
                for secret in scan_file(str(tmp_file)):
                    findings.append(
                        f"Secret detected ({secret.type}) in added lines of '{fpath}' (line offset {secret.line_number})"
                    )
    return findings


def run_diff_secret_scan(diff_text: str) -> GateResult:
    """Scan ONLY newly added lines (`+`) in diff, excluding lockfiles and binaries (TD §7.1)."""
    by_file = parse_unified_diff_by_file(diff_text)
    added_by_file: dict[str, list[str]] = {}
    for fpath, (added, _) in by_file.items():
        if Path(fpath).name in _LOCKFILE_EXCLUDES:
            continue
        if added:
            added_by_file[fpath] = added

    if not added_by_file:
        return GateResult(passed=True, gate_name="diff_secret_scan")

    errors: list[str] = []
    # High-confidence built-in patterns first (fast & deterministic)
    for fpath, lines in added_by_file.items():
        for line in lines:
            for label, pat in _HIGH_CONF_SECRET_PATTERNS:
                if pat.search(line):
                    errors.append(f"Secret pattern ({label}) found in added lines of '{fpath}'")

    # Prefer gitleaks stdin if available, otherwise detect-secrets fallback
    payload = "\n".join(
        f"# {fp}\n" + "\n".join(lines) for fp, lines in added_by_file.items()
    )
    gl_res = _scan_with_gitleaks(payload)
    if gl_res is not None:
        errors.extend(gl_res)
    else:
        errors.extend(_scan_with_detect_secrets(added_by_file))

    # Deduplicate while preserving order
    dedup = list(dict.fromkeys(errors))
    return GateResult(passed=len(dedup) == 0, gate_name="diff_secret_scan", errors=dedup)


# ---------------------------------------------------------------------------
# 5. BASIC Placeholder Check (FR-S2-06 & TD §7.1)
# ---------------------------------------------------------------------------
_PLACEHOLDER_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("NotImplementedError", re.compile(r"\bNotImplementedError\b")),
    ("rust_todo", re.compile(r"\btodo!\s*\(")),
    ("js_not_implemented", re.compile(r"""throw\s+new\s+Error\s*\(\s*['"]not implemented['"]\s*\)""", re.IGNORECASE)),
    ("todo_comment", re.compile(r"(?://|#|/\*)\s*(?:TODO|FIXME)\s*:")),
]


def run_placeholder_check(diff_text: str, run_slug: str) -> GateResult:
    """Scan ONLY newly added lines in non-artifact files for explicit placeholders / TODO: / FIXME:."""
    by_file = parse_unified_diff_by_file(diff_text)
    errors: list[str] = []
    art_prefix = f".agentforge/runs/{run_slug}/"
    for fpath, (added, _) in by_file.items():
        norm = _norm_rel(fpath)
        if norm.startswith(art_prefix):
            continue
        for line in added:
            for label, pat in _PLACEHOLDER_PATTERNS:
                if pat.search(line):
                    errors.append(f"Placeholder ({label}) found in added line of '{norm}': {line.strip()[:120]}")
    return GateResult(passed=len(errors) == 0, gate_name="basic_placeholder_check", errors=errors)


# ---------------------------------------------------------------------------
# 6. Evidence Sufficiency & Deterministic Unverifiable Gate (TD §7.2.4)
# ---------------------------------------------------------------------------
CONFIG_GUIDANCE_MSG = (
    "测试命令已执行但缺少可核验的结构化用例/断言证据（parse_mode=raw_output 或未匹配到通过用例）。"
    "请在网页「构建环境」或 `.agentforge/config.yaml` 的 `project.test_report` 中配置结构化测试报告"
    "（如 `format: junit` + `output_path: reports/junit.xml`，或 `jest_json` / `go_json`，"
    "或将 `project.test` 配置为直接测试命令如 `pytest` / `go test ./...` / `npx vitest run` / `npx jest`），补齐证据后重验。"
)

MISSING_TEST_CMD_GUIDANCE = (
    "当前项目未配置也未探测到自动化测试命令，本次未执行自动化测试，无法给出测试通过结论。"
    "请在 `.agentforge/config.yaml` 的 `project.test` 中配置测试命令"
    "（如 `pytest` / `.venv/bin/pytest` / `go test ./...` / `npx vitest run` / `npx jest`），配置后重验。"
)


def enforce_evidence_sufficiency(
    audit_draft: AuditDraft,
    test_report: TestReportArtifact,
    required_acs: list[str],
    optional_acs: list[str] | None = None,
) -> tuple[list[ACVerdict], list[str], str | None]:
    """Deterministically verify every AC verdict against structured test_report.cases[] (TD §7.2.4).

    - Distinguishes 'test command exit_code == 0' from 'AC has verifiable passing case evidence'.
    - When parse_mode == 'raw_output' or 'not_configured', or any referenced case_id is missing/not passed,
      forces that AC verdict to `Unverifiable`.
    - Returns (enforced_verdicts, blocking_reasons, config_guidance_if_needed).
    """
    passed_case_ids = {c.id for c in test_report.cases if c.status == "passed"}
    passed_case_names = {c.name for c in test_report.cases if c.status == "passed"}
    required_set = set(required_acs)

    draft_by_ac = {v.ac_id: v for v in audit_draft.verdicts}
    all_ac_ids = list(dict.fromkeys(list(required_acs) + list(optional_acs or []) + [v.ac_id for v in audit_draft.verdicts]))

    enforced: list[ACVerdict] = []
    blocking: list[str] = []
    needs_guidance = False
    is_not_configured = test_report.parse_mode == "not_configured"
    is_unstructured = test_report.parse_mode in ("raw_output", "not_configured")
    guidance_text = MISSING_TEST_CMD_GUIDANCE if is_not_configured else CONFIG_GUIDANCE_MSG

    for ac_id in all_ac_ids:
        is_req = ac_id in required_set
        v = draft_by_ac.get(ac_id)
        if v is None:
            verdict = ACVerdict(
                ac_id=ac_id,
                required=is_req,
                status="Unverifiable",
                evidence_case_ids=[],
                rationale=(
                    "未执行自动化测试，无法核验该验收标准。"
                    if is_not_configured
                    else "Audit did not produce a verdict for this AC."
                ),
                config_guidance=guidance_text if is_unstructured else None,
            )
            if is_unstructured:
                needs_guidance = True
        elif v.status == "Verified":
            # Deterministic verification: must have structured cases[] AND matching passed case IDs
            has_structured = (not is_unstructured) and len(test_report.cases) > 0
            matched_ids = [
                cid for cid in v.evidence_case_ids
                if cid in passed_case_ids or cid in passed_case_names
            ]
            if not has_structured or not matched_ids:
                needs_guidance = True
                if is_not_configured:
                    reason = "未配置自动化测试命令，未执行自动化测试，引擎强制判为 Unverifiable。"
                elif not has_structured:
                    reason = "测试命令虽然通过（或已运行），但当前为 raw_output 模式缺少可定位的结构化用例证据，引擎强制判为 Unverifiable。"
                else:
                    reason = f"引用的测试证据 {v.evidence_case_ids} 未在结构化通过用例列表中找到，引擎强制判为 Unverifiable。"
                verdict = ACVerdict(
                    ac_id=ac_id,
                    required=is_req,
                    status="Unverifiable",
                    evidence_case_ids=v.evidence_case_ids,
                    rationale=reason,
                    config_guidance=guidance_text,
                )
            else:
                verdict = v.model_copy(update={"required": is_req, "evidence_case_ids": matched_ids})
        else:
            guidance = v.config_guidance
            if v.status == "Unverifiable" and is_unstructured:
                needs_guidance = True
                guidance = guidance or guidance_text
            verdict = v.model_copy(update={"required": is_req, "config_guidance": guidance})

        enforced.append(verdict)
        if is_req and verdict.status != "Verified":
            status_cn = {
                "Failed": "未通过",
                "Unverifiable": "缺少可核验证据",
            }.get(verdict.status, verdict.status)
            blocking.append(f"必选验收项 {ac_id} {status_cn}：{verdict.rationale}")

    return enforced, blocking, (guidance_text if needs_guidance else None)


# ---------------------------------------------------------------------------
# 7. Report Archive Validity Double-Check (TD §7.3)
# ---------------------------------------------------------------------------
REPORT_WHITELIST_FILENAMES = {
    "findings.yaml",
    "test-report.yaml",
    "acceptance-report.yaml",
    "code-review-report.md",
    "test-report.md",
    "acceptance-report.md",
    "delivery-summary.md",
}


def check_report_validity(
    git: GitManager,
    integration_dir: Path,
    run_slug: str,
    verified_commit_sha: str,
) -> tuple[bool, str]:
    """Double-check report validity against verified_commit_sha..HEAD (TD §7.3):
    Valid ONLY if ALL commits in verified_commit_sha..HEAD carry
    `AgentForge-Commit-Kind: report-archive` AND ALL changed paths fall strictly within
    the verify report whitelist (explicitly excluding verification-rules.yaml and any project files).
    """
    head_sha = git.get_head_sha(integration_dir)
    if head_sha == verified_commit_sha:
        return True, "valid"

    if not git.is_ancestor(verified_commit_sha, head_sha, integration_dir):
        return False, "stale: verified_commit_sha is not an ancestor of HEAD"

    commits = git.list_commits(f"{verified_commit_sha}..{head_sha}", integration_dir)
    for c in commits:
        if c.trailers.get("AgentForge-Commit-Kind") != "report-archive":
            return False, f"stale: commit {c.sha[:8]} is not a report-archive commit"

    changed = git.changed_files(verified_commit_sha, head_sha, integration_dir)
    verify_prefix = f".agentforge/runs/{run_slug}/verify/"
    for f in changed:
        norm = _norm_rel(f)
        if not norm.startswith(verify_prefix):
            return False, f"stale: report-archive touched non-verify path '{norm}'"
        fname = norm[len(verify_prefix) :]
        if "/" in fname or fname not in REPORT_WHITELIST_FILENAMES:
            return False, f"stale: report-archive modified non-report file '{norm}'"

    return True, "valid"
