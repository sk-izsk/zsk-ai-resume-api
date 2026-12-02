"""Temporary, bounded transport probe: no LLM, Redis or visitor quota."""

import asyncio
import json
import time

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

router = APIRouter()


@router.get("/health/stream", include_in_schema=False)
async def stream_probe(request: Request) -> StreamingResponse:
    async def events():
        for sequence in range(1, 6):
            if await request.is_disconnected():
                return
            payload = json.dumps({"sequence": sequence, "emitted_at": time.time()})
            yield f"data: {payload}\n\n"
            if sequence < 5:
                await asyncio.sleep(1)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store, no-transform",
            "X-Accel-Buffering": "no",
        },
    )
