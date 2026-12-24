import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.main import app


class HealthTest(unittest.TestCase):
    """An uptime service polls /health to keep the API awake, so its path and reply must not change."""

    def test_health_answers_without_touching_redis_or_a_model(self):
        with patch("app.main.redis.command", AsyncMock()) as command, patch("app.main.ask_llm", AsyncMock()) as ask:
            # No "with TestClient", so the startup warm-up doesn't run.
            response = TestClient(app).get("/health")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")
        command.assert_not_awaited()
        ask.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
