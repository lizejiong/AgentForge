"""Cross-repository integration testing and acceptance evidence."""

from __future__ import annotations

import json
import tempfile
from collections.abc import Sequence
from pathlib import Path

from agentforge.config.loader import (
    load_config,
)
from agentforge.kernel.command_runner import CommandRunner
from agentforge.kernel.redactor import redact_text
from agentforge.kernel.store import new_id, utc_now_iso
from agentforge.requirements._managed_repos import RepositoryConflict
from agentforge.requirements.models import (
    AcceptanceItem,
    EvidenceAttachment,
    EvidenceRecord,
    IntegrationEvidence,
    RequirementStatus,
)


class RequirementAcceptanceMixin:
    def _integration_check(
        self, snapshot: RequirementStatus, ac_id: str
    ) -> tuple[AcceptanceItem, dict[str, str]]:
        if snapshot.requirement.plan is None or not snapshot.requirement.approved_at:
            raise ValueError("The requirement has no approved plan.")
        ac = next(
            (
                ac
                for ac in snapshot.requirement.plan.acceptance
                if ac.id == ac_id and ac.scope == "integration"
            ),
            None,
        )
        if ac is None:
            raise KeyError(f"Integration check not found: {ac_id}")
        progress = next(check for check in snapshot.integration if check.ac_id == ac.id)
        if set(progress.expected_versions) != set(ac.repo_ids):
            raise ValueError(f"Wait for a valid verified commit from each repository in {ac_id}.")
        return ac, progress.expected_versions

    def record_evidence(
        self,
        requirement_id: str,
        evidence: IntegrationEvidence,
        images: Sequence[tuple[str, bytes]] = (),
    ) -> RequirementStatus:
        from hashlib import sha256 as _sha256

        from agentforge.requirements.sources import IMAGE_MEDIA_TYPES

        _, expected = self._integration_check(self.status(requirement_id), evidence.ac_id)
        if evidence.versions != expected:
            raise ValueError(
                f"Commit mismatch for {evidence.ac_id}. Expected {expected}. Observed {evidence.versions}."
            )
        attachments: list[EvidenceAttachment] = []
        if images:
            raw_dir = self.store.root / "sources"
            raw_dir.mkdir(parents=True, exist_ok=True)
            for idx, (filename, data) in enumerate(images, start=1):
                if not data:
                    continue
                ext = Path(filename or "screenshot.png").suffix.lower()
                if ext not in IMAGE_MEDIA_TYPES:
                    raise ValueError(
                        f"不支持的证据附件格式：{ext or filename}（仅支持 PNG/JPG/WebP 截图）"
                    )
                digest = _sha256(data).hexdigest()
                target = raw_dir / digest
                if not target.is_file():
                    target.write_bytes(data)
                attachments.append(
                    EvidenceAttachment(
                        attachment_id=new_id("att"),
                        name=filename or f"evidence-{idx}{ext}",
                        media_type=IMAGE_MEDIA_TYPES[ext],
                        sha256=digest,
                    )
                )
        self._save_evidence(
            requirement_id,
            EvidenceRecord(
                **evidence.model_dump(),
                origin="external",
                recorded_at=utc_now_iso(),
                attachments=attachments,
            ),
        )
        return self.status(requirement_id)

    def acceptance_overview(self, requirement_id: str) -> dict:
        import yaml

        from agentforge.contracts.verify import (
            AcceptanceReportArtifact,
            FindingsArtifact,
            TestReportArtifact,
        )

        snapshot = self.status(requirement_id)
        record = snapshot.requirement
        plan = record.plan
        if not record.approved_at or plan is None:
            return {
                "requirement_id": requirement_id,
                "status": snapshot.status,
                "summary": {
                    "repo_total": 0,
                    "repo_verified": 0,
                    "repo_ac_total": 0,
                    "repo_ac_verified": 0,
                    "repo_ac_failed": 0,
                    "integration_required_total": 0,
                    "integration_required_passed": 0,
                    "integration_failed": 0,
                    "test_total": 0,
                    "test_passed": 0,
                    "test_failed": 0,
                    "findings_total": 0,
                    "findings_open": 0,
                    "findings_blocking_open": 0,
                },
                "repositories": [],
            }

        repositories = self._frozen_repositories(record)
        candidates = {c.repo_id: c for c in record.candidates}
        scopes = {r.repo_id: r for r in plan.repositories}
        repo_rows: list[dict] = []

        repo_ac_total = 0
        repo_ac_verified = 0
        repo_ac_failed = 0
        test_total = 0
        test_passed = 0
        test_failed = 0
        findings_total = 0
        findings_open = 0
        findings_blocking_open = 0

        for repo_prog in snapshot.repositories:
            repo_id = repo_prog.repo_id
            scope = scopes.get(repo_id)
            cand = candidates.get(repo_id)
            row: dict = {
                "repo_id": repo_id,
                "role": scope.role if scope else "write",
                "scope": scope.scope if scope else "",
                "run_id": repo_prog.run_id,
                "status": repo_prog.status,
                "branch": repo_prog.branch,
                "base_ref": cand.base_ref if cand else None,
                "base_commit_sha": cand.base_commit_sha if cand else None,
                "submitted_commit_sha": None,
                "verified_commit_sha": repo_prog.verified_commit_sha,
                "report_valid": None,
                "report_validity_detail": None,
                "pause_kind": repo_prog.pause_kind,
                "changed_files_count": 0,
                "acceptance_passed": None,
                "result_line": "",
                "check_scope_line": "",
                "blocking_reasons": [],
                "verdicts": [],
                "fix_trail_count": 0,
                "test_summary": None,
                "findings_summary": None,
                "delivery": (
                    record.deliveries[repo_id].model_dump(mode="json")
                    if repo_id in record.deliveries
                    else None
                ),
            }
            if repo_prog.status == "reference" or not repo_prog.run_id:
                repo_rows.append(row)
                continue

            try:
                ctrl = self._controller(repositories[repo_id])
                snap = ctrl.get_status(repo_prog.run_id)
            except (KeyError, OSError, RepositoryConflict):
                repo_rows.append(row)
                continue

            row["submitted_commit_sha"] = snap.submitted_commit_sha
            row["verified_commit_sha"] = snap.verified_commit_sha
            row["report_valid"] = snap.report_valid
            row["report_validity_detail"] = snap.report_validity_detail

            try:
                diff = ctrl.get_diff(repo_prog.run_id, include_run_artifacts=False)
                row["changed_files_count"] = len(diff.changed_files)
            except Exception:
                pass

            def _load(rel_path: str, cls):
                try:
                    art = ctrl.get_artifact(repo_prog.run_id, rel_path)
                    raw = yaml.safe_load(art.content)
                    return cls.model_validate(raw) if raw else None
                except (FileNotFoundError, ValueError, KeyError):
                    return None

            acc = _load("verify/acceptance-report.yaml", AcceptanceReportArtifact)
            if acc is not None:
                row["acceptance_passed"] = acc.passed
                row["result_line"] = acc.result_line
                row["check_scope_line"] = acc.check_scope_line
                row["blocking_reasons"] = list(acc.blocking_reasons)
                if acc.passed and snap.report_valid is not True:
                    row["acceptance_passed"] = False
                    row["result_line"] = snap.report_validity_detail or "验收报告无效，请重新验收"
                    row["blocking_reasons"].append(row["result_line"])
                row["fix_trail_count"] = len(acc.fix_trail)
                row["verdicts"] = [v.model_dump(mode="json") for v in acc.verdicts]
                for v in acc.verdicts:
                    repo_ac_total += 1
                    if v.status == "Verified":
                        repo_ac_verified += 1
                    elif v.status in ("Failed", "Unverifiable"):
                        repo_ac_failed += 1

            tr = _load("verify/test-report.yaml", TestReportArtifact)
            if tr is not None:
                row["test_summary"] = {
                    "total": tr.summary.total,
                    "passed": tr.summary.passed,
                    "failed": tr.summary.failed,
                    "skipped": tr.summary.skipped,
                    "pass_rate": tr.summary.pass_rate,
                    "duration_ms": tr.duration_ms,
                    "exit_code": tr.exit_code,
                    "parse_mode": tr.parse_mode,
                    "e2e_status": tr.e2e_status,
                }
                test_total += tr.summary.total
                test_passed += tr.summary.passed
                test_failed += tr.summary.failed

            fnd = _load("verify/findings.yaml", FindingsArtifact)
            if fnd is not None:
                items = fnd.findings
                open_items = [f for f in items if f.status == "open"]
                blocking_open = [
                    f for f in open_items if f.severity in ("Blocker", "Critical", "Major")
                ]
                row["findings_summary"] = {
                    "total": len(items),
                    "open": len(open_items),
                    "fixed": sum(1 for f in items if f.status == "fixed"),
                    "verified": sum(1 for f in items if f.status == "verified"),
                    "waived": sum(1 for f in items if f.status == "waived"),
                    "blocking_open": len(blocking_open),
                }
                findings_total += len(items)
                findings_open += len(open_items)
                findings_blocking_open += len(blocking_open)

            repo_rows.append(row)

        writable = [r for r in snapshot.repositories if r.status != "reference"]
        cross = snapshot.cross_repo_integration
        if cross.required:
            int_req_total = 1
            int_req_passed = 1 if cross.status == "passed" else 0
            int_failed = 1 if cross.status == "issue_open" else 0
        else:
            int_req_total = 0
            int_req_passed = 0
            int_failed = 0

        return {
            "requirement_id": requirement_id,
            "status": snapshot.status,
            "summary": {
                "repo_total": len(writable),
                "repo_verified": sum(1 for r in writable if r.status == "COMPLETED"),
                "repo_ac_total": repo_ac_total,
                "repo_ac_verified": repo_ac_verified,
                "repo_ac_failed": repo_ac_failed,
                "integration_required_total": int_req_total,
                "integration_required_passed": int_req_passed,
                "integration_failed": int_failed,
                "test_total": test_total,
                "test_passed": test_passed,
                "test_failed": test_failed,
                "findings_total": findings_total,
                "findings_open": findings_open,
                "findings_blocking_open": findings_blocking_open,
            },
            "repositories": repo_rows,
        }

    async def test_integration(self, requirement_id: str, ac_id: str) -> RequirementStatus:
        snapshot = self.status(requirement_id)
        ac, versions = self._integration_check(snapshot, ac_id)
        if not ac.command:
            raise ValueError(
                f"No automated command was approved for {ac_id}. Submit evidence from the integration environment."
            )
        if await self._observe_external_test(snapshot.requirement, "R-IntegrationBefore"):
            raise ValueError("Test environment does not match approved external evidence")
        repositories = self._frozen_repositories(snapshot.requirement)
        for repo in ac.repo_ids:
            self.validate_frozen_checkout(repositories[repo])
        timeout = load_config(repositories[ac.repo_ids[0]].path).guardrails.command_timeout_sec
        with tempfile.TemporaryDirectory(prefix="af-integration-") as temp:
            workspace = Path(temp)
            for repo, sha in versions.items():
                self._export_commit(repositories[repo].path, sha, workspace / "repos" / repo)
            (workspace / "commit-matrix.json").write_text(
                json.dumps(versions, indent=2), encoding="utf-8"
            )
            result = await CommandRunner(timeout_sec=timeout).run_check(
                ac_id, ac.command, workspace
            )
        if await self._observe_external_test(snapshot.requirement, "R-IntegrationAfter"):
            raise ValueError("Test environment changed during the integration check")
        details = redact_text(f"{result.command}\n{result.excerpt}").strip()
        self._save_evidence(
            requirement_id,
            EvidenceRecord(
                ac_id=ac_id,
                versions=versions,
                passed=result.passed,
                details=details,
                origin="automatic",
                recorded_at=utc_now_iso(),
            ),
        )
        return self.status(requirement_id)

    def _save_evidence(self, requirement_id: str, evidence: EvidenceRecord) -> None:
        self.store.update(
            requirement_id, lambda record: record.evidence.__setitem__(evidence.ac_id, evidence)
        )
        self._event_log(requirement_id).append(
            "requirement.integration_checked",
            step_key=f"R-Integration:{evidence.ac_id}",
            payload={
                "stage": "stage3",
                "ac_id": evidence.ac_id,
                "passed": evidence.passed,
                "origin": evidence.origin,
                "message": f"{evidence.ac_id} 跨仓联调{'通过' if evidence.passed else '失败'}（{'自动命令' if evidence.origin == 'automatic' else '外部录入'}）",
            },
        )
