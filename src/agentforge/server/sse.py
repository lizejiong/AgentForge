"""Cross-process SSE streamer tailing redacted events.jsonl(seq) with Last-Event-ID replay (TD §6.2 & §8.2)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import AsyncIterator

from agentforge.kernel.store import EventLog


async def stream_run_events(
    events_path: Path,
    run_id: str,
    last_event_id: int = 0,
    poll_interval_sec: float = 0.25,
    max_idle_heartbeats: int | None = None,
    event_name: str | None = None,
) -> AsyncIterator[str]:
    """Yield SSE-formatted messages from events.jsonl starting strictly after last_event_id."""
    event_log = EventLog(events_path, run_id=run_id)
    cursor = max(0, last_event_id)
    idle_ticks = 0
    previous_signature: tuple[int, int, int] | None = None

    while True:
        try:
            stat = events_path.stat()
            signature = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        except FileNotFoundError:
            signature = None
        new_entries = event_log.read_since(after_seq=cursor) if signature != previous_signature else []
        previous_signature = signature
        if new_entries:
            idle_ticks = 0
            for entry in new_entries:
                cursor = entry.seq
                data_json = json.dumps(entry.model_dump(mode="json"), ensure_ascii=False)
                yield f"id: {entry.seq}\nevent: {event_name or entry.event_type}\ndata: {data_json}\n\n"
        else:
            idle_ticks += 1
            if idle_ticks % 20 == 0:
                yield ": keepalive\n\n"
                if max_idle_heartbeats is not None and (idle_ticks // 20) >= max_idle_heartbeats:
                    break
        await asyncio.sleep(poll_interval_sec)
