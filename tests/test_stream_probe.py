import json
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.stream_probe import router


class StreamProbeTest(unittest.TestCase):
    def test_five_events_have_one_second_delays_and_no_cache(self):
        app = FastAPI()
        app.include_router(router)
        sleep = AsyncMock()
        with patch("app.stream_probe.asyncio", SimpleNamespace(sleep=sleep)):
            response = TestClient(app).get("/health/stream")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
        self.assertEqual(response.headers["cache-control"], "no-store, no-transform")
        events = [json.loads(part.removeprefix("data: ")) for part in response.text.strip().split("\n\n")]
        self.assertEqual([event["sequence"] for event in events], [1, 2, 3, 4, 5])
        self.assertTrue(all(isinstance(event["emitted_at"], float) for event in events))
        self.assertEqual(sleep.await_count, 4)
        self.assertTrue(all(call.args == (1,) for call in sleep.await_args_list))

    def test_disconnect_stops_generation(self):
        from app.stream_probe import stream_probe
        import asyncio

        async def check():
            request = AsyncMock()
            request.is_disconnected.return_value = True
            response = await stream_probe(request)
            self.assertEqual([chunk async for chunk in response.body_iterator], [])

        asyncio.run(check())
