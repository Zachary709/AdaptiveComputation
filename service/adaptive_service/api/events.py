from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

router = APIRouter(tags=["events"])


@router.get("/events")
async def events(request: Request) -> StreamingResponse:
    async def stream():
        last = object()
        while True:
            if await request.is_disconnected():
                return
            revision = request.app.state.db.latest_snapshot_revision()
            if revision != last:
                last = revision
                body = revision or {"snapshot_id": None, "generated_at": None}
                yield f"event: snapshot\ndata: {json.dumps(body, ensure_ascii=False)}\n\n"
            await asyncio.sleep(2)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
