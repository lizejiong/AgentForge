"""Coordinate an approved requirement without taking ownership of its child Runs."""

from __future__ import annotations

import asyncio
from pathlib import Path

from agentforge.control.controller import WorkflowController
from agentforge.e2e.models import E2eRunSummary
from agentforge.e2e.runner import E2eRunner
from agentforge.kernel.store import EventLog
from agentforge.requirements._acceptance import RequirementAcceptanceMixin
from agentforge.requirements._analysis import (
    DEPENDENCY_RULES,
    CandidateSelection,
    DependencyRepair,
    RequirementAnalysisMixin,
)
from agentforge.requirements._catalog import RequirementCatalogMixin
from agentforge.requirements._dispatch import RequirementDispatchMixin
from agentforge.requirements._e2e import RequirementE2eMixin
from agentforge.requirements._external_delivery import RequirementExternalDeliveryMixin
from agentforge.requirements._external_evidence import RequirementExternalEvidenceMixin
from agentforge.requirements._external_prod import RequirementExternalProductionMixin
from agentforge.requirements._external_sources import RequirementExternalSourcesMixin
from agentforge.requirements._integration import RequirementIntegrationMixin
from agentforge.requirements._managed_repos import ManagedRepositoryMixin
from agentforge.requirements._repo_delivery import RequirementRepoDeliveryMixin
from agentforge.requirements._spec_lifecycle import RequirementSpecLifecycleMixin
from agentforge.requirements._status import RequirementStatusMixin
from agentforge.requirements.store import RequirementStore
from agentforge.requirements.workspace import export_commit

__all__ = [
    "DEPENDENCY_RULES",
    "CandidateSelection",
    "DependencyRepair",
    "RequirementController",
    "export_commit",
]


class RequirementController(
    RequirementCatalogMixin,
    ManagedRepositoryMixin,
    RequirementExternalSourcesMixin,
    RequirementExternalEvidenceMixin,
    RequirementExternalDeliveryMixin,
    RequirementExternalProductionMixin,
    RequirementAnalysisMixin,
    RequirementSpecLifecycleMixin,
    RequirementDispatchMixin,
    RequirementStatusMixin,
    RequirementRepoDeliveryMixin,
    RequirementAcceptanceMixin,
    RequirementIntegrationMixin,
    RequirementE2eMixin,
):
    def __init__(self, workflow: WorkflowController, store: RequirementStore | None = None) -> None:
        self.workflow = workflow
        self.store = store or RequirementStore()
        self._controllers: dict[Path, WorkflowController] = {}
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._rescan_needed: set[str] = set()
        self.e2e_runner = E2eRunner(self.store)
        self._e2e_tasks: dict[tuple[str, str], asyncio.Task[E2eRunSummary]] = {}

    def _export_commit(self, *args, **kwargs):
        return export_commit(*args, **kwargs)

    def event_log_path(self, requirement_id: str) -> Path:
        return self.store.root / "requirements" / requirement_id / "events.jsonl"

    def analysis_configuration_path(self, requirement_id: str) -> Path:
        return self.store.root / "analysis" / "runs" / requirement_id / "configuration_snapshot.json"

    def is_dispatching(self, requirement_id: str) -> bool:
        worker = self._workers.get(requirement_id)
        return worker is not None and not worker.done()

    def _event_log(self, requirement_id: str) -> EventLog:
        return EventLog(self.event_log_path(requirement_id), run_id=requirement_id)
