import os
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("GROQ_API_KEY", "test")
os.environ.setdefault("UPSTASH_REDIS_REST_URL", "https://example.com")
os.environ.setdefault("UPSTASH_REDIS_REST_TOKEN", "test")
os.environ.setdefault("PORTFOLIO_PROFILE_URL", "https://example.com/profile.json")

from app import main  # noqa: E402
from app.llm import LLMUnavailableError  # noqa: E402


class WarmCacheTest(unittest.IsolatedAsyncioTestCase):
    async def test_stops_at_the_first_failure_instead_of_spending_more_requests(self):
        cached = main.ChatResponse(answer="ok", remaining=0, reset_in_seconds=0, cached=True)
        answer = AsyncMock(side_effect=[cached, LLMUnavailableError("out of quota"), cached])

        with patch.object(main, "answer_question", answer):
            await main.warm_cache()

        self.assertEqual(answer.await_count, 2)


if __name__ == "__main__":
    unittest.main()
