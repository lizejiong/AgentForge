"""Process-wide single-machine concurrency guardrails (resource profiles & queue telemetry)."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal

ResourceProfileName = Literal["light", "medium", "high"]

_PROFILE_DEFAULTS: dict[ResourceProfileName, tuple[int, int, int]] = {
    # (max_concurrent_runs, max_concurrent_worktrees, max_concurrent_e2e)
    "light": (1, 2, 1),
    "medium": (3, 4, 2),
    "high": (6, 8, 3),
}


@dataclass(frozen=True)
class ConcurrencyLimits:
    profile: ResourceProfileName
    max_concurrent_runs: int
    max_concurrent_worktrees: int
    max_concurrent_e2e: int


def _positive_int_env(name: str, fallback: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return fallback
    try:
        parsed = int(raw)
        return max(1, parsed)
    except ValueError:
        return fallback


def load_concurrency_limits() -> ConcurrencyLimits:
    raw_profile = os.environ.get("AGENTFORGE_RESOURCE_PROFILE", "light").strip().lower()
    profile: ResourceProfileName = (
        raw_profile if raw_profile in _PROFILE_DEFAULTS else "light"  # type: ignore[assignment]
    )
    default_runs, default_wt, default_e2e = _PROFILE_DEFAULTS[profile]
    return ConcurrencyLimits(
        profile=profile,
        max_concurrent_runs=_positive_int_env("AGENTFORGE_MAX_CONCURRENT_RUNS", default_runs),
        max_concurrent_worktrees=_positive_int_env("AGENTFORGE_MAX_CONCURRENT_WORKTREES", default_wt),
        max_concurrent_e2e=_positive_int_env("AGENTFORGE_MAX_CONCURRENT_E2E", default_e2e),
    )


class _LoopBoundSlot:
    """Async semaphore that stays safe across multiple event loops (e.g. CLI / pytest)."""

    def __init__(self, limit: int) -> None:
        self.limit = max(1, limit)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._sem: asyncio.Semaphore | None = None
        self.active = 0
        self.waiting = 0

    def _semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._sem is None or self._loop is not loop:
            self._loop = loop
            self._sem = asyncio.Semaphore(self.limit)
            self.active = 0
            self.waiting = 0
        return self._sem

    @asynccontextmanager
    async def acquire(
        self,
        *,
        slot_name: str,
        event_log: Any = None,
        step_key: str | None = None,
    ) -> AsyncIterator[None]:
        sem = self._semaphore()
        queued = sem.locked()
        if queued:
            self.waiting += 1
            if event_log is not None:
                event_log.append(
                    "queue.waiting",
                    step_key=step_key,
                    payload={
                        "slot": slot_name,
                        "limit": self.limit,
                        "active": self.active,
                        "waiting": self.waiting,
                        "message": f"单机并发已达上限（{self.active}/{self.limit}），排队等待 {slot_name} 槽位…",
                    },
                )
        try:
            await sem.acquire()
        finally:
            if queued:
                self.waiting = max(0, self.waiting - 1)
        self.active += 1
        try:
            yield
        finally:
            self.active = max(0, self.active - 1)
            sem.release()

    def snapshot(self) -> dict[str, int]:
        return {"limit": self.limit, "active": self.active, "waiting": self.waiting}


class ResourceLimiter:
    """Global single-machine concurrency guardrails across Runs, Worktrees, and E2E."""

    def __init__(self, limits: ConcurrencyLimits | None = None) -> None:
        self.limits = limits or load_concurrency_limits()
        self._runs = _LoopBoundSlot(self.limits.max_concurrent_runs)
        self._worktrees = _LoopBoundSlot(self.limits.max_concurrent_worktrees)
        self._e2e = _LoopBoundSlot(self.limits.max_concurrent_e2e)

    def run_slot(self, *, event_log: Any = None, step_key: str | None = None):
        return self._runs.acquire(slot_name="run", event_log=event_log, step_key=step_key)

    def worktree_slot(self, *, event_log: Any = None, step_key: str | None = None):
        return self._worktrees.acquire(slot_name="worktree", event_log=event_log, step_key=step_key)

    def e2e_slot(self, *, event_log: Any = None, step_key: str | None = None):
        return self._e2e.acquire(slot_name="e2e", event_log=event_log, step_key=step_key)

    def snapshot(self) -> dict[str, Any]:
        return {
            "profile": self.limits.profile,
            "runs": self._runs.snapshot(),
            "worktrees": self._worktrees.snapshot(),
            "e2e": self._e2e.snapshot(),
        }


_GLOBAL_LIMITER: ResourceLimiter | None = None


def get_resource_limiter() -> ResourceLimiter:
    """Return the process-wide ResourceLimiter (auto-reloaded if env limits change)."""
    global _GLOBAL_LIMITER
    desired = load_concurrency_limits()
    if _GLOBAL_LIMITER is None or _GLOBAL_LIMITER.limits != desired:
        _GLOBAL_LIMITER = ResourceLimiter(desired)
    return _GLOBAL_LIMITER


def reset_resource_limiter(limits: ConcurrencyLimits | None = None) -> ResourceLimiter:
    """Explicitly configure or reset the global limiter (used at server startup & tests)."""
    global _GLOBAL_LIMITER
    _GLOBAL_LIMITER = ResourceLimiter(limits or load_concurrency_limits())
    return _GLOBAL_LIMITER
