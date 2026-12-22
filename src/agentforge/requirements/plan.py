"""Deterministic checks for the unified enterprise delivery plan."""

from graphlib import CycleError, TopologicalSorter
from typing import TypeVar

from agentforge.requirements.models import AcceptanceItem, DeliveryPlan, RequirementRecord

T = TypeVar("T")


def _unique(values: list[T], label: str) -> set[T]:
    result = set(values)
    if len(result) != len(values):
        raise ValueError(f"Duplicate {label} in the delivery plan.")
    return result


def repository_acceptance(plan: DeliveryPlan, repo_id: str) -> list[AcceptanceItem]:
    return [ac for ac in plan.acceptance if ac.scope == "repository" and ac.repo_ids == [repo_id]]


def verify_plan_structure(record: RequirementRecord, plan: DeliveryPlan) -> None:
    """Validate all structural invariants of a DeliveryPlan (excluding unresolved clarifications)."""
    candidates = {r.repo_id: r for r in record.candidates}
    roles = {r.repo_id: r.role for r in plan.repositories}
    _unique([r.repo_id for r in plan.repositories], "repository")
    for repo_id, role in roles.items():
        if repo_id not in candidates:
            raise ValueError(f"Repository {repo_id} is outside the selected candidates.")
        candidate_role = candidates[repo_id].role
        if candidate_role != "suggest" and candidate_role != role:
            raise ValueError(f"Repository {repo_id} was selected as {candidate_role}.")
    omitted = {r.repo_id for r in record.candidates if r.role != "suggest"} - roles.keys()
    if omitted:
        raise ValueError(
            "Selected repositories are missing from the plan: " + ", ".join(sorted(omitted))
        )

    writable = {repo for repo, role in roles.items() if role == "write"}
    if not writable:
        raise ValueError("Select at least one repository to implement the requirement.")
    requirement_ids = _unique([item.id for item in plan.requirements], "requirement ID")
    _unique([ac.id for ac in plan.acceptance], "acceptance ID")

    for item in plan.requirements:
        item_repos = _unique(item.repo_ids, f"repository in {item.id}")
        if not item_repos <= roles.keys():
            raise ValueError(f"{item.id} references a repository outside the plan.")

    covered: set[str] = set()
    for ac in plan.acceptance:
        repos = _unique(ac.repo_ids, f"repository in {ac.id}")
        if not set(ac.req_ids) <= requirement_ids:
            raise ValueError(f"{ac.id} references a requirement outside the plan.")
        if not repos <= roles.keys():
            raise ValueError(f"{ac.id} references a repository outside the plan.")
        if ac.scope == "repository" and (len(repos) != 1 or not repos <= writable):
            raise ValueError(
                f"{ac.id} needs exactly one writable repository for repository acceptance."
            )
        if ac.scope == "integration" and not repos & writable:
            raise ValueError(f"{ac.id} needs a writable repository in the integration check.")
        covered.update(ac.req_ids)
    if requirement_ids - covered:
        raise ValueError(
            "Requirements missing acceptance criteria: "
            + ", ".join(sorted(requirement_ids - covered))
        )
    for repo_id in writable:
        if not any(ac.required for ac in repository_acceptance(plan, repo_id)):
            raise ValueError(f"Repository {repo_id} needs a required local acceptance criterion.")

    _unique([item.id for item in plan.clarifications if item.id], "clarification ID")
    _unique([contract.id for contract in plan.contracts], "contract ID")
    if any(not set(contract.repo_ids) <= roles.keys() for contract in plan.contracts):
        raise ValueError("A shared contract references a repository outside the plan.")
    verify_repository_dependencies(plan)
    if plan.e2e_test_plan is not None and plan.e2e_test_plan.enabled:
        if plan.e2e_test_plan.target_repo_id not in writable:
            raise ValueError(
                f"E2E target_repo_id {plan.e2e_test_plan.target_repo_id!r} must be a writable repository in the plan."
            )
        ac_id_set = {ac.id for ac in plan.acceptance}
        for case in plan.e2e_test_plan.cases:
            if not set(case.ac_ids) <= ac_id_set:
                raise ValueError(
                    f"E2E case {case.case_id} references unknown acceptance criteria: {sorted(set(case.ac_ids) - ac_id_set)}"
                )


def verify_plan(record: RequirementRecord, plan: DeliveryPlan) -> None:
    verify_plan_structure(record, plan)
    for clarification in plan.clarifications:
        if (
            not clarification.decision.strip()
            or clarification.decision_audit is None
            or clarification.decision_audit.revision != record.version
        ):
            raise ValueError(
                f"Resolve the clarification before approving: {clarification.question}"
            )


def verify_repository_dependencies(plan: DeliveryPlan) -> None:
    """Check repository execution ordering edges independently of unresolved business questions."""
    graph: dict[str, set[str]] = {
        repo.repo_id: set() for repo in plan.repositories if repo.role == "write"
    }
    for dependency in plan.dependencies:
        participants = {dependency.producer, dependency.consumer}
        if len(participants) != 2 or not participants <= graph.keys():
            raise ValueError(
                f"Dependency {dependency.producer} → {dependency.consumer} must link two different writable repositories."
            )
        graph[dependency.consumer].add(dependency.producer)
    try:
        tuple(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        raise ValueError(
            "Repository execution dependencies contain a cycle: " + " → ".join(exc.args[1])
        ) from exc
