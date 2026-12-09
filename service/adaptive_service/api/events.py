from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Request
from sse_starlette.event import ServerSentEvent
from sse_starlette.sse import AppStatus, EventSourceResponse

router = APIRouter(tags=["events"])


@router.get("/events")
async def events(request: Request) -> EventSourceResponse:
    async def stream():
        last = object()
        # 各个请求在现有检查周期内响应全局停机通知。
        while not AppStatus.should_exit:
            body = request.app.state.db.latest_snapshot_revision()
            if body != last:
                last = body
                snapshot_id = body["snapshot_id"] if body else None
                yield ServerSentEvent(
                    event="snapshot",
                    data=json.dumps(body or {"snapshot_id": None, "generated_at": None}, ensure_ascii=False),
                    id=str(snapshot_id) if snapshot_id is not None else None,
                )
            await asyncio.sleep(2)

    return EventSourceResponse(
        stream(),
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
