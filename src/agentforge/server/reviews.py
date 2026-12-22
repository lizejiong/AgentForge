"""Requirement and standalone run review endpoints."""

from fastapi import APIRouter, HTTPException

from agentforge.requirements.controller import RequirementController
from agentforge.reviews.report import Subject
from agentforge.reviews.service import (
    PublishOptions,
    PublishRequest,
    RequirementOwnedRunError,
    RestoreOptions,
    ReviewService,
)


def build_review_router(
    requirements: RequirementController,
    *,
    service: ReviewService | None = None,
    enable_self_pr: bool = True,
) -> APIRouter:
    router = APIRouter()
    review_service = service or ReviewService(requirements)

    def _require_self_pr() -> None:
        if not enable_self_pr:
            raise HTTPException(
                status_code=403,
                detail="当前单机部署已关闭源码草稿 PR 功能（设置 AGENTFORGE_ENABLE_SELF_PR=true 可启用）。",
            )

    def respond(fn, *args):
        try:
            return fn(*args)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RequirementOwnedRunError as exc:
            raise HTTPException(
                status_code=409,
                detail={"message": str(exc), "requirement_id": exc.requirement_id},
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    # -- Requirement-level review endpoints --
    req_prefix = "/api/requirements/{requirement_id}/reviews"
    req_suggestion = req_prefix + "/{review_id}/suggestions/{suggestion_id}"

    @router.get(req_prefix)
    def list_requirement_reviews(requirement_id: str):
        return respond(review_service.list, Subject(kind="requirement", id=requirement_id))

    @router.post(req_prefix, status_code=202)
    async def start_requirement_review(requirement_id: str):
        return respond(review_service.start, Subject(kind="requirement", id=requirement_id))

    @router.post(req_suggestion + "/preview")
    def preview_requirement_suggestion(
        requirement_id: str, review_id: str, suggestion_id: str, options: PublishOptions
    ):
        return respond(
            review_service.preview,
            Subject(kind="requirement", id=requirement_id),
            review_id,
            suggestion_id,
            options,
        )

    @router.post(req_suggestion + "/publish")
    def publish_requirement_suggestion(
        requirement_id: str, review_id: str, suggestion_id: str, request: PublishRequest
    ):
        return respond(
            review_service.publish,
            Subject(kind="requirement", id=requirement_id),
            review_id,
            suggestion_id,
            request,
        )

    @router.get(req_suggestion + "/versions")
    def requirement_suggestion_history(requirement_id: str, review_id: str, suggestion_id: str):
        return respond(
            review_service.history,
            Subject(kind="requirement", id=requirement_id),
            review_id,
            suggestion_id,
        )

    @router.post(req_suggestion + "/restore")
    def restore_requirement_suggestion(
        requirement_id: str, review_id: str, suggestion_id: str, request: RestoreOptions
    ):
        return respond(
            review_service.restore,
            Subject(kind="requirement", id=requirement_id),
            review_id,
            suggestion_id,
            request,
        )

    @router.post(req_suggestion + "/pull-request", status_code=202)
    async def create_requirement_pr(requirement_id: str, review_id: str, suggestion_id: str):
        _require_self_pr()
        return respond(
            review_service.create_pr,
            Subject(kind="requirement", id=requirement_id),
            review_id,
            suggestion_id,
        )

    # -- Standalone run review endpoints --
    run_prefix = "/api/runs/{run_id}/reviews"
    run_suggestion = run_prefix + "/{review_id}/suggestions/{suggestion_id}"

    @router.get(run_prefix)
    def list_run_reviews(run_id: str):
        return respond(review_service.list, Subject(kind="run", id=run_id))

    @router.post(run_prefix, status_code=202)
    async def start_run_review(run_id: str):
        return respond(review_service.start, Subject(kind="run", id=run_id))

    @router.post(run_suggestion + "/preview")
    def preview_run_suggestion(
        run_id: str, review_id: str, suggestion_id: str, options: PublishOptions
    ):
        return respond(
            review_service.preview, Subject(kind="run", id=run_id), review_id, suggestion_id, options
        )

    @router.post(run_suggestion + "/publish")
    def publish_run_suggestion(
        run_id: str, review_id: str, suggestion_id: str, request: PublishRequest
    ):
        return respond(
            review_service.publish, Subject(kind="run", id=run_id), review_id, suggestion_id, request
        )

    @router.get(run_suggestion + "/versions")
    def run_suggestion_history(run_id: str, review_id: str, suggestion_id: str):
        return respond(review_service.history, Subject(kind="run", id=run_id), review_id, suggestion_id)

    @router.post(run_suggestion + "/restore")
    def restore_run_suggestion(
        run_id: str, review_id: str, suggestion_id: str, request: RestoreOptions
    ):
        return respond(
            review_service.restore, Subject(kind="run", id=run_id), review_id, suggestion_id, request
        )

    @router.post(run_suggestion + "/pull-request", status_code=202)
    async def create_run_pr(run_id: str, review_id: str, suggestion_id: str):
        _require_self_pr()
        return respond(review_service.create_pr, Subject(kind="run", id=run_id), review_id, suggestion_id)

    # -- Run coverage reverse lookup --
    @router.get("/api/runs/{run_id}/review-coverage")
    def run_review_coverage(run_id: str):
        return respond(review_service.coverage, run_id)

    return router
