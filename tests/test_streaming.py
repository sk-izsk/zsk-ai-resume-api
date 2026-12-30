import asyncio
import json
import os
import unittest
from contextlib import aclosing
from unittest.mock import AsyncMock, patch

os.environ.setdefault("GROQ_API_KEY", "test")
os.environ.setdefault("UPSTASH_REDIS_REST_URL", "https://example.com")
os.environ.setdefault("UPSTASH_REDIS_REST_TOKEN", "test")
os.environ.setdefault("PORTFOLIO_PROFILE_URL", "https://example.com/profile.json")

from app import main
from test_rate_limit import FakeRedis, make_settings
from fastapi.testclient import TestClient
from app.prompt import AiReply, REFUSAL_ANSWER
from app.schemas import ChatRequest, ChatResponse
from app.stream_llm import stream_answer
from app.llm import LLMUnavailableError


def parse_events(text):
    return [json.loads(part.removeprefix('data: ')) for part in text.strip().split('\n\n')]


class ProviderStreamTest(unittest.IsolatedAsyncioTestCase):
    async def collect(self, fragments):
        async def chunks(*args):
            for fragment in fragments:
                yield fragment
        with patch('app.stream_llm.provider_chunks', chunks):
            return [event async for event in stream_answer(make_settings(), {}, 'React?')]

    async def test_every_character_boundary_and_escaped_unicode(self):
        text = 'React "skills"\nCafé 😀 and a backslash \\.'
        raw = json.dumps({'answer': text, 'sources': ['skills'], 'blocked': False})
        for boundary in range(1, len(raw)):
            events = await self.collect([raw[:boundary], raw[boundary:]])
            self.assertEqual(''.join(e['text'] for e in events if e['type'] == 'delta'), text)
            self.assertEqual(events[-1]['reply'].answer, text)
        events = await self.collect(list(raw))
        self.assertEqual(''.join(e['text'] for e in events if e['type'] == 'delta'), text)

    async def test_fallback_before_text(self):
        calls = []
        async def chunks(provider, *args):
            calls.append(provider)
            if len(calls) == 1:
                raise RuntimeError('provider down')
            yield '{"answer":"React","sources":[],"blocked":false}'
        with patch('app.stream_llm.provider_chunks', chunks):
            events = [e async for e in stream_answer(make_settings(), {}, 'React?')]
        self.assertEqual(len(calls), 2)
        self.assertEqual(events[-1]['provider'], calls[-1])

    async def test_failure_after_visible_text_does_not_fallback(self):
        calls = []
        async def chunks(provider, *args):
            calls.append(provider)
            yield '{"answer":"partial'
            raise RuntimeError('lost connection')
        with patch('app.stream_llm.provider_chunks', chunks):
            with self.assertRaises(LLMUnavailableError):
                _ = [e async for e in stream_answer(make_settings(), {}, 'React?')]
        self.assertEqual(len(calls), 1)

    async def test_invalid_final_metadata_and_missing_json_are_rejected(self):
        for raw in ['{"answer":"React","sources":42,"blocked":false}', '{"answer":"React', '{}']:
            with self.assertRaises(LLMUnavailableError):
                await self.collect([raw])

    async def test_cancelling_closes_provider(self):
        closed = []
        async def chunks(*args):
            try:
                yield '{"answer":"partial'
                await asyncio.sleep(60)
            finally:
                closed.append(True)
        with patch('app.stream_llm.provider_chunks', chunks):
            async with aclosing(stream_answer(make_settings(), {}, 'React?')) as stream:
                self.assertEqual((await anext(stream))['type'], 'delta')
        self.assertEqual(closed, [True])


class ChatStreamTest(unittest.TestCase):
    def setUp(self):
        for item in [patch.object(main, 'redis', FakeRedis()),
                     patch.object(main, 'settings', make_settings(CACHE_VERSION='stream-tests')),
                     patch.object(main, 'get_profile', AsyncMock(return_value=({}, 'profile'))),
                     patch.object(main, 'get_cached_answer', AsyncMock(return_value=None)),
                     patch.object(main, 'set_cached_answer', AsyncMock())]:
            item.start()
            self.addCleanup(item.stop)
        self.client = TestClient(main.app)

    def ask(self, fail=False, before_text=False, reply=None):
        reply = reply or AiReply(answer="React", sources=["skills"], blocked=False)
        async def stream(*args):
            if before_text:
                raise LLMUnavailableError('down')
            yield {'type': 'delta', 'text': reply.answer}
            if fail:
                raise LLMUnavailableError('interrupted')
            yield {'type': 'result', 'reply': reply, 'provider': 'google'}
        with patch.object(main, 'stream_answer', stream):
            return self.client.post('/chat/stream', json={'message': 'React?'})

    def test_completion_metadata_cache_and_usage(self):
        response = self.ask()
        events = parse_events(response.text)
        self.assertEqual([e['type'] for e in events], ['start', 'delta', 'complete'])
        self.assertEqual(events[-1]['sources'], ['skills'])
        self.assertEqual(events[-1]['remaining'], 2)
        self.assertEqual(events[-1]['provider'], 'google')
        main.set_cached_answer.assert_awaited_once()
        self.assertIn('no-transform', response.headers['cache-control'])

    def test_interruption_does_not_expose_unvalidated_text_and_refunds(self):
        response = self.ask(fail=True)
        events = parse_events(response.text)
        self.assertEqual([e['type'] for e in events], ['start', 'error'])
        self.assertEqual(events[-1]['remaining'], 3)
        main.set_cached_answer.assert_not_awaited()

    def test_failure_before_text_refunds(self):
        events = parse_events(self.ask(before_text=True).text)
        self.assertEqual(events[-1]['type'], 'error')
        self.assertEqual(events[-1]['remaining'], 3)

    def test_cached_reply_skips_provider(self):
        cached = ChatResponse(answer='Cached React', sources=[], remaining=0, reset_in_seconds=0)
        main.get_cached_answer.return_value = cached
        with patch.object(main, 'stream_answer') as provider, patch.object(main, 'take_daily_chat_slot', new_callable=AsyncMock) as daily:
            events = parse_events(self.ask().text)
        provider.assert_not_called()
        daily.assert_not_awaited()
        self.assertEqual([e['type'] for e in events], ['start', 'complete'])
        self.assertTrue(events[-1]['cached'])
        self.assertEqual(events[-1]['remaining'], 2)

    def test_shared_daily_limit_stops_uncached_provider_call_and_refunds_answer_slot(self):
        with patch.object(main, 'take_daily_chat_slot', AsyncMock(return_value=False)) as daily:
            with patch.object(main, 'stream_answer') as provider:
                events = parse_events(self.client.post('/chat/stream', json={'message': 'React?'}).text)

        daily.assert_awaited_once()
        provider.assert_not_called()
        self.assertEqual([event['type'] for event in events], ['start', 'error'])
        self.assertEqual(events[-1]['code'], 'daily_limit_reached')
        self.assertEqual(events[-1]['remaining'], 3)

    def test_unlimited_mode_is_reported_in_usage_and_completion(self):
        main.settings.rate_limit_enabled = False
        usage = self.client.get('/usage').json()
        self.assertFalse(usage['rate_limit_enabled'])
        self.assertTrue(usage['allowed'])
        events = parse_events(self.ask().text)
        self.assertFalse(events[-1]['rate_limit_enabled'])

    def test_huge_request_is_rejected_but_a_long_question_is_not(self):
        with patch.object(main, 'reserve_request', AsyncMock(side_effect=main.reserve_request)) as reserve:
            huge = self.client.post('/chat/stream', json={'message': 'a' * 1_000_000})
            reserve.assert_not_awaited()
        self.assertEqual(huge.status_code, 413)
        with patch.object(main, 'stream_answer') as provider:
            provider.side_effect = LLMUnavailableError('down')
            # Every emoji is 12 bytes in JSON, the most a character can take.
            self.assertEqual(self.client.post('/chat/stream', json={'message': '😀' * 10_000}).status_code, 200)

    def test_fourth_request_is_http_429(self):
        for _ in range(3):
            self.assertEqual(self.ask().status_code, 200)
        self.assertEqual(self.ask().status_code, 429)

    def test_legacy_json_endpoint_is_removed(self):
        response = self.client.post('/chat', json={'message': 'React?'})
        self.assertEqual(response.status_code, 404)
        self.assertNotIn('/chat', self.client.get('/openapi.json').json()['paths'])

    def test_refusals_consume_attempts_but_provider_failures_refund(self):
        reply = AiReply(answer='This is outside my expertise.', sources=[], blocked=True)
        refused = parse_events(self.ask(reply=reply).text)[-1]
        failed = parse_events(self.ask(before_text=True).text)[-1]
        answered = parse_events(self.ask().text)[-1]
        self.assertTrue(refused['blocked'])
        self.assertEqual(refused['remaining'], 2)
        self.assertEqual(failed['remaining'], 2)
        self.assertEqual(answered['remaining'], 1)

    def test_refusal_prefix_is_detected_even_if_model_forgot_flag(self):
        reply = AiReply(answer='This is outside my expertise. I can only answer...', sources=[], blocked=False)
        refused = parse_events(self.ask(reply=reply).text)[-1]
        self.assertTrue(refused['blocked'])
        self.assertEqual(refused['remaining'], 2)

    def test_blocked_model_text_is_replaced_before_any_delta(self):
        reply = AiReply(answer='Do something unrelated', sources=['untrusted'], blocked=True)
        events = parse_events(self.ask(reply=reply).text)

        self.assertEqual(events[1]['text'], REFUSAL_ANSWER)
        self.assertEqual(events[-1]['answer'], REFUSAL_ANSWER)
        self.assertEqual(events[-1]['sources'], [])

    def test_fourth_refusal_is_rate_limited(self):
        reply = AiReply(answer='Outside my expertise.', sources=[], blocked=True)
        for _ in range(3):
            self.assertEqual(self.ask(reply=reply).status_code, 200)
        self.assertEqual(self.ask(reply=reply).status_code, 429)

    def test_usage_reads_do_not_consume_attempts(self):
        self.ask()
        first = self.client.get('/usage').json()
        second = self.client.get('/usage').json()
        self.assertEqual(first, second)
        self.assertEqual(first['remaining'], 2)
        self.assertTrue(first['allowed'])
        self.assertEqual(first['reset_in_seconds'], 3600)

    def test_usage_reports_zero_after_limit(self):
        for _ in range(3):
            self.ask()
        usage = self.client.get('/usage').json()
        self.assertEqual(usage['remaining'], 0)
        self.assertFalse(usage['allowed'])

    def test_profile_failure_refunds_reservation(self):
        with patch.object(main, 'get_profile', AsyncMock(side_effect=RuntimeError('profile down'))):
            failed = parse_events(self.ask().text)[-1]
        self.assertEqual(failed['type'], 'error')
        self.assertEqual(failed['remaining'], 3)
        self.assertEqual(parse_events(self.ask().text)[-1]['remaining'], 2)

    def test_stream_preflight_allows_production_origin(self):
        response = self.client.options('/chat/stream', headers={
            'Origin': main.settings.cors_origins[0],
            'Access-Control-Request-Method': 'POST',
            'Access-Control-Request-Headers': 'content-type',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn('access-control-allow-origin', response.headers)

    def test_stop_before_validated_text_refunds_but_stop_after_text_consumes_attempt(self):
        async def check(after_text):
            request = AsyncMock()
            request.headers = {}
            request.client = None
            request.is_disconnected.return_value = False
            closed = []
            async def stream(*args):
                try:
                    yield {'type': 'delta', 'text': 'partial'}
                    if after_text:
                        yield {'type': 'result', 'reply': AiReply(answer='partial', sources=[], blocked=False),
                               'provider': 'google'}
                    else:
                        await asyncio.sleep(60)
                finally:
                    closed.append(True)
            with patch.object(main, 'stream_answer', stream):
                response = await main.chat_stream(ChatRequest(message='React?'), request)
                await anext(response.body_iterator)
                if after_text:
                    await anext(response.body_iterator)
                await response.body_iterator.aclose()
            usage = await main.peek_usage(main.redis, main.settings, 'unknown')
            self.assertEqual(usage.remaining, 2 if after_text else 3)
            if after_text:
                self.assertEqual(closed, [True])
        asyncio.run(check(False))
        asyncio.run(check(True))
