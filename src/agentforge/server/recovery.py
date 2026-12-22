"""Server startup recovery for interrupted runs and graceful shutdown of background tasks."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from pathlib import Path
from typing import Any

from agentforge.kernel.lock import inspect_run_lock
from agentforge.kernel.store import EventLog


def _collect_controllers(requirements: Any) -> list[Any]:
    """Collect unique WorkflowController instances across default workspace and registered repos."""
    controllers: list[Any] = []
    seen_dbs: set[Path] = set()

    def _add(ctrl: Any) -> None:
        store = getattr(ctrl, "store", None)
        db_path = getattr(store, "db_path", None)
        if store is None or db_path is None:
            return
        resolved = Path(db_path).resolve()
        if resolved in seen_dbs or not resolved.is_file():
            return
        seen_dbs.add(resolved)
        controllers.append(ctrl)

    workflow = getattr(requirements, "workflow", None)
    if workflow is not None:
        _add(workflow)

    req_store = getattr(requirements, "store", None)
    if req_store is not None and hasattr(req_store, "projects"):
        for project in req_store.projects():
            for repo in project.repositories:
                try:
                    ctrl = requirements._controller(repo)
                except Exception:
                    continue
                _add(ctrl)
    return controllers


async def recover_interrupted_runs(
    requirements: Any,
    *,
    auto_resume: bool = False,
) -> list[dict[str, str]]:
    """Scan persisted runs whose executor died on restart (status RUNNING/CANCELING, lock unlocked).

    By default marks interrupted RUNNING runs as FAILED with `pause_reason="SERVER_RESTARTED"`
    so the UI stops displaying them as falsely active and enables one-click idempotent resume.
    """
    recovered: list[dict[str, str]] = []
    for ctrl in _collect_controllers(requirements):
        try:
            runs = ctrl.store.list_runs()
        except Exception:
            continue
        for run in runs:
            if run.status not in ("RUNNING", "CANCELING"):
                continue
            try:
                engine = ctrl._engine_for_run(run)
                insp = inspect_run_lock(engine.run_lock_file(run.run_slug), ctrl.store, run.run_id)
            except Exception:
                continue
            if insp.locked:
                continue

            if run.status == "CANCELING":
                with suppress(Exception):
                    res = await ctrl.request_cancel(run.run_id)
                    recovered.append({"run_id": run.run_id, "action": f"cancel_finalized:{res.status}"})
                continue

            ctx = dict(run.pause_context or {})
            ctx["interrupted_by_restart"] = True
            ctx["message"] = (
                "服务重启导致运行中断（文件锁已释放）。"
                "请点击「继续运行」，系统将自动对账草稿与提交并断点恢复。"
            )
            ctrl.store.update_run(
                run.run_id,
                status="FAILED",
                pause_reason="SERVER_RESTARTED",
                pause_context=ctx,
            )
            with suppress(Exception):
                EventLog(engine.event_log_path(run.run_slug), run_id=run.run_id).append(
                    "run.interrupted_by_restart",
                    payload={"previous_status": run.status, "message": ctx["message"]},
                )
            if auto_resume:
                with suppress(Exception):
                    ctrl.launch_background(run.run_id)
                    recovered.append({"run_id": run.run_id, "action": "auto_resumed"})
                    continue
            recovered.append({"run_id": run.run_id, "action": "marked_recoverable"})
    return recovered


async def shutdown_background_work(
    requirements: Any,
    *,
    jobs: Any = None,
    review_tasks: set[asyncio.Task[Any]] | None = None,
    timeout_sec: float = 6.0,
) -> None:
    """Gracefully cancel in-process background tasks on FastAPI lifespan shutdown."""
    if jobs is not None:
        await jobs.shutdown(timeout_sec=min(timeout_sec, 4.0))

    # Cancel active E2E tasks cleanly via controller helper first
    e2e_tasks = getattr(requirements, "_e2e_tasks", None)
    if isinstance(e2e_tasks, dict):
        for req_id, run_id in list(e2e_tasks.keys()):
            with suppress(Exception):
                await asyncio.wait_for(
                    requirements.cancel_e2e_run(req_id, run_id),
                    timeout=timeout_sec,
                )

    pending: list[asyncio.Task[Any]] = []

    workers = getattr(requirements, "_workers", None)
    if isinstance(workers, dict):
        pending.extend(t for t in workers.values() if not t.done())

    for ctrl in _collect_controllers(requirements):
        bg = getattr(ctrl, "_bg_tasks", None)
        if isinstance(bg, dict):
            pending.extend(t for t in bg.values() if not t.done())

    # Also collect default workflow controller tasks even if db hasn't been created yet
    workflow = getattr(requirements, "workflow", None)
    wf_bg = getattr(workflow, "_bg_tasks", None)
    if isinstance(wf_bg, dict):
        pending.extend(t for t in wf_bg.values() if not t.done())

    if review_tasks:
        pending.extend(t for t in review_tasks if not t.done())

    unique_tasks = list(dict.fromkeys(pending))
    for task in unique_tasks:
        task.cancel()
    if unique_tasks:
        with suppress(Exception):
            await asyncio.wait_for(
                asyncio.gather(*unique_tasks, return_exceptions=True),
                timeout=timeout_sec,
            )
