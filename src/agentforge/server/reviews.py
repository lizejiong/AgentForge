"""Run review endpoints for standalone and requirement-scoped runs."""

from fastapi import APIRouter, HTTPException

from agentforge.reviews.service import PublishOptions, PublishRequest, RestoreOptions, ReviewService


def build_review_router(for_run) -> APIRouter:
    router = APIRouter(prefix="/api/runs/{run_id}/reviews")
    service = ReviewService(for_run)

    def respond(fn, *args):
        try:
            return fn(*args)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.get("")
    def list_reviews(run_id: str):
        return respond(service.list, run_id)

    @router.post("", status_code=202)
    async def start_review(run_id: str):
        return respond(service.start, run_id)

    suggestion_path = "/{review_id}/suggestions/{suggestion_id}"

    @router.post(suggestion_path + "/preview")
    def preview(run_id: str, review_id: str, suggestion_id: str, options: PublishOptions):
        return respond(service.preview, run_id, review_id, suggestion_id, options)

    @router.post(suggestion_path + "/publish")
    def publish(run_id: str, review_id: str, suggestion_id: str, request: PublishRequest):
        return respond(service.publish, run_id, review_id, suggestion_id, request)

    @router.get(suggestion_path + "/versions")
    def history(run_id: str, review_id: str, suggestion_id: str):
        return respond(service.history, run_id, review_id, suggestion_id)

    @router.post(suggestion_path + "/restore")
    def restore(run_id: str, review_id: str, suggestion_id: str, request: RestoreOptions):
        return respond(service.restore, run_id, review_id, suggestion_id, request)

    @router.post(suggestion_path + "/pull-request", status_code=202)
    async def create_pr(run_id: str, review_id: str, suggestion_id: str):
        return respond(service.create_pr, run_id, review_id, suggestion_id)

    return router
