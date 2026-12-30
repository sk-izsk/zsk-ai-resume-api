import asyncio
import json
import logging
from contextlib import aclosing, asynccontextmanager

import anyio
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse

from app.cache import get_cached_answer, set_cached_answer
from app.client_ip import client_ip
from app.config import get_settings
from app.contact import send_contact_email
from app.email_check import find_email_problem
from app.llm import LLMUnavailableError, ask_llm, provider_order
from app.profile import get_profile
from app.prompt import PROMPT_FINGERPRINT, REFUSAL_ANSWER, SUGGESTED_QUESTIONS
from app.rate_limit import (Outcome, peek_usage, reserve_request, settle_request, take_contact_slot,
                            take_daily_chat_slot, take_daily_contact_slot)
from app.redis_client import RedisClient
from app.schemas import ChatRequest, ChatResponse, ContactRequest, RateLimitState
from app.stream_llm import stream_answer

logger = logging.getLogger(__name__)
settings = get_settings()
redis = RedisClient(settings)


# Spaces the warm-up out so it doesn't spend Groq's per-minute token budget in one burst.
WARM_PAUSE_SECONDS = 5


class DailyChatLimitReached(Exception):
    pass


def safe_reply(reply: ChatResponse) -> ChatResponse:
    """Never expose text from a model reply that it marked as blocked."""
    if reply.is_refusal:
        return reply.model_copy(update={"answer": REFUSAL_ANSWER, "sources": [], "blocked": True})
    return reply


async def warm_cache() -> None:
    """Answers the site's suggested questions once, so most visitors get an instant, free reply.

    Already-cached questions cost nothing, so this only calls the AI after the profile or prompt changes.
    It stops at the first failure: if the providers are out of quota, more attempts only waste requests.
    """
    for question in SUGGESTED_QUESTIONS:
        try:
            reply = await answer_question(question)
        except Exception as error:
            logger.warning("Stopped pre-answering at %r: %s", question, error)
            return
        if not reply.cached:
            await asyncio.sleep(WARM_PAUSE_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    warming = asyncio.create_task(warm_cache())
    yield
    warming.cancel()
    await redis.aclose()


# The longest question allowed is about 120 KB as JSON. Without a limit, a few huge requests could use up the memory.
app = FastAPI(title="ZSK AI Resume API", lifespan=lifespan, max_body_size=128 * 1024)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["X-LLM-Provider"],
)


@app.get("/health")
async def health(deep: bool = False) -> dict[str, str]:
    """Cheap by default, since the site and Render poll it; ?deep=true also checks Redis."""
    primary, fallback = provider_order(settings)
    status = {"status": "ok", "primary_provider": primary, "fallback_provider": fallback}
    if deep:
        try:
            await redis.command("PING")
            status["cache"] = "connected"
        except Exception:
            status["cache"] = "error"
    return status


@app.get("/usage", response_model=RateLimitState)
async def usage(request: Request) -> RateLimitState:
    """The visitor's remaining requests, read without using one, so the site remembers across reloads."""
    return await peek_usage(redis, settings, client_ip(request, settings.netlify_proxy_secret))


@app.post("/contact", status_code=204)
async def contact(payload: ContactRequest, request: Request) -> None:
    if payload.website:
        # A bot. It gets the normal answer, so it doesn't learn to leave the hidden field empty.
        return
    if not await take_contact_slot(redis, settings, client_ip(request, settings.netlify_proxy_secret)):
        raise HTTPException(status_code=429, detail="Too many messages, please try again later.")
    if problem := await find_email_problem(payload.email):
        raise HTTPException(status_code=422, detail={"code": problem})
    # Counted last, so messages that are never sent can't use up the day.
    if not await take_daily_contact_slot(redis, settings):
        raise HTTPException(status_code=429, detail="Too many messages, please try again later.")
    try:
        await send_contact_email(settings, payload)
    except Exception as error:
        logger.exception("Contact email failed")
        raise HTTPException(status_code=502, detail="The message could not be sent.") from error


async def answer_question(message: str) -> ChatResponse:
    profile, fingerprint = await get_profile(settings)
    # Keyed to the profile and the prompt, so editing either refreshes answers without a manual version bump.
    cache_version = f"{settings.cache_version}:{fingerprint}:{PROMPT_FINGERPRINT}"

    cached = await get_cached_answer(redis, message, cache_version)
    if cached:
        return safe_reply(cached.model_copy(update={"cached": True}))
    if not await take_daily_chat_slot(redis, settings):
        raise LLMUnavailableError("Shared daily chat limit reached or unavailable")

    try:
        ai_result, provider = await ask_llm(settings, profile, message)
    except LLMUnavailableError as error:
        raise HTTPException(
            status_code=503,
            detail={
                "message": "AI service temporarily unavailable. Please try again shortly.",
            },
        ) from error

    chat_response = ChatResponse(
        answer=str(ai_result.get("answer", "")).strip(),
        sources=list(ai_result.get("sources", [])),
        blocked=bool(ai_result.get("blocked", False)),
        provider=provider,
        remaining=0,
        reset_in_seconds=0,
    )
    chat_response = safe_reply(chat_response)
    await set_cached_answer(redis, message, chat_response, settings.cache_ttl_seconds, cache_version)
    return chat_response


@app.post("/chat/stream")
async def chat_stream(payload: ChatRequest, request: Request) -> StreamingResponse:
    ip = client_ip(request, settings.netlify_proxy_secret)
    limit = await reserve_request(redis, settings, ip)
    if not limit.allowed:
        raise HTTPException(status_code=429, detail={
            "message": "Rate limit exceeded",
            "remaining": limit.remaining,
            "reset_in_seconds": limit.reset_in_seconds,
        })

    def event(kind, **data):
        return f"data: {json.dumps({'type': kind, **data}, ensure_ascii=True)}\n\n"

    async def events():
        outcome: Outcome = "failed"
        sent_text = False
        draft = ""
        reply = None
        failed = False
        failure_code = "stream_interrupted"
        settled = limit
        try:
            yield event("start")
            profile, fingerprint = await get_profile(settings)
            version = f"{settings.cache_version}:{fingerprint}:{PROMPT_FINGERPRINT}"
            cached = await get_cached_answer(redis, payload.message, version)
            if cached:
                reply = safe_reply(cached.model_copy(update={"cached": True}))
            else:
                if not await take_daily_chat_slot(redis, settings):
                    raise DailyChatLimitReached()
                async with aclosing(stream_answer(settings, profile, payload.message)) as chunks:
                    async for chunk in chunks:
                        if await request.is_disconnected():
                            raise asyncio.CancelledError()
                        if chunk["type"] == "delta":
                            draft += chunk["text"]
                            if len(draft) > 65536:
                                raise ValueError("Provider answer exceeded size limit")
                        else:
                            result = chunk["reply"]
                            reply = ChatResponse(
                                **result.model_dump(), provider=chunk["provider"],
                                remaining=0, reset_in_seconds=0,
                            )
                if reply is None:
                    raise ValueError("Missing final reply")
                if draft != reply.answer:
                    raise ValueError("Provider answer did not match validated reply")
                reply = safe_reply(reply)
                await set_cached_answer(redis, payload.message, reply, settings.cache_ttl_seconds, version)
                sent_text = True
                yield event("delta", text=reply.answer)
            outcome = "refusal" if reply.is_refusal else "answer"
        except (asyncio.CancelledError, GeneratorExit):
            # Stopping after receiving text consumes an attempt; upstream errors still refund it.
            outcome = "answer" if sent_text else "failed"
            raise
        except DailyChatLimitReached:
            failed = True
            failure_code = "daily_limit_reached"
        except Exception:
            logger.exception("Chat stream failed")
            failed = True
        finally:
            # Starlette cancels the response task on disconnect. Settlement must survive that scope.
            with anyio.move_on_after(5, shield=True):
                settled = await settle_request(redis, settings, ip, outcome)
        usage = {"remaining": settled.remaining, "reset_in_seconds": settled.reset_in_seconds,
                 "rate_limit_enabled": settings.rate_limit_enabled}
        if failed:
            yield event("error", code=failure_code, **usage)
        else:
            yield event("complete", **reply.model_copy(update=usage).model_dump())

    return StreamingResponse(events(), media_type="text/event-stream", headers={
        "Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no",
    })
