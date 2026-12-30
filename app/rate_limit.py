"""Per-IP limits: a few replies per window, and a higher cap on requests that ended without one.

Every request reserves one slot in both counters before the AI is called, using atomic INCR, so a
burst of parallel requests can never get past a limit. Once the reply is known, the slot it didn't
use is handed back with DECR: an answer or a refusal keeps its answer slot. A stopped or failed request
keeps the other one, because it may have cost tokens and someone could stop every request on purpose.
"""

import logging
import time
from typing import Literal

from app.config import Settings
from app.redis_client import RedisClient
from app.schemas import RateLimitState

logger = logging.getLogger(__name__)

Outcome = Literal["answer", "refusal", "failed"]

# Enough to correct a mistake, too few to flood the inbox.
MAX_CONTACT_MESSAGES = 5
# For all visitors together, so an attack from many addresses can't bury the inbox either.
MAX_DAILY_CONTACT_MESSAGES = 40
DAILY_WINDOW_SECONDS = 86_400

# ponytail: per-process fallback used only while Redis is unreachable; it resets on restart
# and isn't shared between instances, which is fine for one Render instance.
_local: dict[str, tuple[int, float]] = {}


def _answer_key(ip: str) -> str:
    return f"rate:{ip}"


def _refusal_key(ip: str) -> str:
    return f"rate-refusal:{ip}"


def _local_read(key: str) -> tuple[int, int]:
    count, expires_at = _local.get(key, (0, 0.0))
    left = expires_at - time.monotonic()
    return (count, int(left)) if left > 0 and count > 0 else (0, 0)


def _local_add(key: str, change: int, window: int) -> int:
    count, ttl = _local_read(key)
    count = max(count + change, 0)
    _local[key] = (count, time.monotonic() + (ttl or window))
    return count


async def _incr(redis: RedisClient, key: str, window: int) -> tuple[int, int]:
    try:
        count, ttl = await redis.pipeline(["INCR", key], ["TTL", key])
        if int(ttl) < 0:
            await redis.command("EXPIRE", key, window)
            ttl = window
        return int(count), int(ttl)
    except Exception as error:
        logger.warning("Redis rate limit failed, using in-memory limit: %s", error)
        return _local_add(key, 1, window), _local_read(key)[1]


async def _release(redis: RedisClient, keys: list[str], read_key: str) -> tuple[int, int]:
    """DECR each key and read read_key's count and TTL, all in one round trip."""
    try:
        *counts, value, ttl = await redis.pipeline(
            *[["DECR", key] for key in keys], ["GET", read_key], ["TTL", read_key]
        )
        # A key that expired mid-request would go negative and lose its TTL, so drop it instead.
        emptied = [key for key, count in zip(keys, counts) if int(count) <= 0]
        if emptied:
            await redis.command("DEL", *emptied)
        count = max(int(value or 0), 0)
        return count, int(ttl) if count else 0
    except Exception as error:
        logger.warning("Redis rate limit failed, using in-memory limit: %s", error)
        for key in keys:
            _local_add(key, -1, 0)
        return _local_read(read_key)


def _state(settings: Settings, answers: int, ttl: int, allowed: bool = True) -> RateLimitState:
    return RateLimitState(
        allowed=allowed,
        rate_limit_enabled=settings.rate_limit_enabled,
        remaining=max(settings.rate_limit_max_requests - answers, 0) if allowed else 0,
        reset_in_seconds=max(ttl, 0),
    )


async def peek_usage(redis: RedisClient, settings: Settings, ip: str) -> RateLimitState:
    """What this IP has left, without using anything. Lets the site show the right count on open."""
    if not settings.rate_limit_enabled:
        return _state(settings, 0, 0)

    try:
        answers, answer_ttl, refusals, refusal_ttl = await redis.pipeline(
            ["GET", _answer_key(ip)], ["TTL", _answer_key(ip)], ["GET", _refusal_key(ip)], ["TTL", _refusal_key(ip)]
        )
        answers, refusals = int(answers or 0), int(refusals or 0)
        answer_ttl = int(answer_ttl) if answers else 0
    except Exception as error:
        logger.warning("Redis rate limit failed, using in-memory limit: %s", error)
        answers, answer_ttl = _local_read(_answer_key(ip))
        refusals, refusal_ttl = _local_read(_refusal_key(ip))

    if refusals >= settings.rate_limit_max_refusals:
        return _state(settings, answers, int(refusal_ttl), allowed=False)
    return _state(settings, answers, answer_ttl, allowed=answers < settings.rate_limit_max_requests)


async def reserve_request(redis: RedisClient, settings: Settings, ip: str) -> RateLimitState:
    """Holds one answer slot and one refusal slot for this request, or refuses it if either is full."""
    if not settings.rate_limit_enabled:
        return _state(settings, 0, 0)

    window = settings.rate_limit_window_seconds
    answers, answer_ttl = await _incr(redis, _answer_key(ip), window)
    if answers > settings.rate_limit_max_requests:
        await _release(redis, [_answer_key(ip)], _answer_key(ip))
        return _state(settings, answers - 1, answer_ttl, allowed=False)

    # Taken only after the answer slot, so requests over the answer limit never crowd out refusal slots.
    refusals, refusal_ttl = await _incr(redis, _refusal_key(ip), window)
    if refusals > settings.rate_limit_max_refusals:
        await _release(redis, [_refusal_key(ip), _answer_key(ip)], _answer_key(ip))
        return _state(settings, answers - 1, refusal_ttl, allowed=False)

    return _state(settings, answers, answer_ttl)


async def take_contact_slot(redis: RedisClient, settings: Settings, ip: str) -> bool:
    """Counts one contact message for this IP, or says no when it has sent too many."""
    if not settings.rate_limit_enabled:
        return True
    count, _ = await _incr(redis, f"rate-contact:{ip}", settings.rate_limit_window_seconds)
    return count <= MAX_CONTACT_MESSAGES


async def take_daily_contact_slot(redis: RedisClient, settings: Settings) -> bool:
    if not settings.rate_limit_enabled:
        return True
    return await _take_shared_daily_slot(redis, "rate-contact-day", MAX_DAILY_CONTACT_MESSAGES)


async def take_daily_chat_slot(redis: RedisClient, settings: Settings) -> bool:
    """Reserve one shared slot only when an uncached request is about to call an LLM."""
    if not settings.rate_limit_enabled:
        return True
    return await _take_shared_daily_slot(redis, "rate-chat-day", settings.max_daily_uncached_chats)


async def _take_shared_daily_slot(redis: RedisClient, key: str, maximum: int) -> bool:
    # An in-memory fallback cannot enforce a shared budget across instances or restarts.
    # Fail closed so a Redis outage cannot turn into uncapped provider costs or email.
    try:
        count, ttl = await redis.pipeline(["INCR", key], ["TTL", key])
        if int(ttl) < 0:
            await redis.command("EXPIRE", key, DAILY_WINDOW_SECONDS)
        return int(count) <= maximum
    except Exception as error:
        logger.warning("Shared daily limit unavailable for %s: %s", key, error)
        return False


async def settle_request(redis: RedisClient, settings: Settings, ip: str, outcome: Outcome) -> RateLimitState:
    """Hands back the slots this request didn't use, and returns what the visitor has left."""
    if not settings.rate_limit_enabled:
        return _state(settings, 0, 0)

    unused = {
        "answer": [_refusal_key(ip)],
        # A refusal is a real LLM reply, so it uses an attempt like an answer.
        "refusal": [_refusal_key(ip)],
        "failed": [_answer_key(ip)],
    }[outcome]
    answers, ttl = await _release(redis, unused, _answer_key(ip))
    return _state(settings, answers, ttl)
