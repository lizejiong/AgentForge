"""Background job tracker for long-running requirement operations (prevents reverse-proxy 504s)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any, Literal

from pydantic import BaseModel

from agentforge.kernel.redactor import redact_text
from agentforge.kernel.store import new_id, utc_now_iso

JobKind = Literal["analyze", "td", "integration_feedback", "clone", "fetch", "create"]
JobStatus = Literal["running", "completed", "failed"]


class RequirementJob(BaseModel):
    job_id: str
    requirement_id: str
    kind: JobKind
    status: JobStatus
    started_at: str
    finished_at: str | None = None
    error: str | None = None
    result: Any = None


class JobConflictError(RuntimeError):
    """Raised when an identical long-running job is already executing for this requirement."""


class RequirementJobManager:
    """In-process tracker for async requirement-level LLM/triage jobs."""

    def __init__(self, *, max_history_per_req: int = 20) -> None:
        self._max_history = max_history_per_req
        self._active_tasks: dict[tuple[str, JobKind], asyncio.Task[None]] = {}
        self._jobs: dict[str, RequirementJob] = {}
        self._by_requirement: dict[str, list[str]] = {}

    def is_running(self, requirement_id: str, kind: JobKind) -> bool:
        task = self._active_tasks.get((requirement_id, kind))
        return task is not None and not task.done()

    def running_job(self, requirement_id: str, kind: JobKind) -> RequirementJob | None:
        if self.is_running(requirement_id, kind):
            return next((job for job in self.list_for_requirement(requirement_id)
                         if job.kind == kind and job.status == "running"), None)
        return None

    def active_count(self) -> int:
        return sum(1 for task in self._active_tasks.values() if not task.done())

    def get(self, job_id: str) -> RequirementJob | None:
        return self._jobs.get(job_id)

    def list_for_requirement(self, requirement_id: str) -> list[RequirementJob]:
        ids = self._by_requirement.get(requirement_id, [])
        return [self._jobs[jid] for jid in reversed(ids) if jid in self._jobs]

    def start(
        self,
        requirement_id: str,
        kind: JobKind,
        coro_factory: Callable[[], Awaitable[Any]],
        *,
        event_log: Any = None,
    ) -> RequirementJob:
        key = (requirement_id, kind)
        if self.is_running(requirement_id, kind):
            labels = {
                "analyze": "需求分析",
                "td": "技术设计 (TD) 生成",
                "integration_feedback": "跨仓联调问题分诊",
            }
            raise JobConflictError(f"当前需求已有正在执行的{labels.get(kind, kind)}任务，请等待完成。")

        job = RequirementJob(
            job_id=new_id("job"),
            requirement_id=requirement_id,
            kind=kind,
            status="running",
            started_at=utc_now_iso(),
        )
        self._jobs[job.job_id] = job
        history = self._by_requirement.setdefault(requirement_id, [])
        history.append(job.job_id)
        if len(history) > self._max_history:
            for stale_id in history[:-self._max_history]:
                self._jobs.pop(stale_id, None)
            del history[:-self._max_history]

        async def _runner() -> None:
            try:
                result = await coro_factory()
                self._jobs[job.job_id] = job.model_copy(
                    update={"status": "completed", "finished_at": utc_now_iso(), "result": result if kind in {"clone", "fetch", "create"} else None}
                )
                if event_log is not None:
                    event_log.append(
                        "requirement.job_finished",
                        step_key=f"R-Job:{kind}",
                        payload={
                            "job_id": job.job_id,
                            "kind": kind,
                            "status": "completed",
                            "message": f"后台任务已完成（{kind}）",
                        },
                    )
            except asyncio.CancelledError:
                self._jobs[job.job_id] = job.model_copy(
                    update={
                        "status": "failed",
                        "finished_at": utc_now_iso(),
                        "error": "服务停止，后台任务已中断。",
                    }
                )
                raise
            except Exception as exc:
                err_msg = redact_text(str(exc))[:1200]
                self._jobs[job.job_id] = job.model_copy(
                    update={
                        "status": "failed",
                        "finished_at": utc_now_iso(),
                        "error": err_msg,
                    }
                )
                if event_log is not None:
                    event_log.append(
                        "requirement.job_failed",
                        step_key=f"R-Job:{kind}",
                        payload={
                            "job_id": job.job_id,
                            "kind": kind,
                            "status": "failed",
                            "error": err_msg,
                            "message": f"后台任务执行失败：{err_msg}",
                        },
                    )
            finally:
                if self._active_tasks.get(key) is asyncio.current_task():
                    self._active_tasks.pop(key, None)

        self._active_tasks[key] = asyncio.create_task(_runner())
        return job

    async def shutdown(self, timeout_sec: float = 5.0) -> None:
        tasks = [task for task in self._active_tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            with suppress(Exception):
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=timeout_sec,
                )
        self._active_tasks.clear()
