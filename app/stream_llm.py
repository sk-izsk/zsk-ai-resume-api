"""Provider streams share a decoded answer-delta contract, validated before completion."""

import logging
from contextlib import aclosing

from pydantic_core import from_json

from app.groq_client import MAX_OUTPUT_TOKENS, _client
from app.llm import LLMUnavailableError, _google_client, google_reply_config, provider_order
from app.prompt import AiReply, SYSTEM_PROMPT, build_user_prompt

logger = logging.getLogger(__name__)


async def provider_chunks(provider, settings, profile, message):
    if provider == "google":
        if not settings.google_api_key:
            raise RuntimeError("GOOGLE_API_KEY is not configured")
        stream = await _google_client(settings.google_api_key).aio.models.generate_content_stream(
            model=settings.google_model,
            contents=build_user_prompt(profile, message),
            config=google_reply_config(),
        )
        async with aclosing(stream):
            async for chunk in stream:
                if chunk.text:
                    yield chunk.text
    else:
        # Groq strict json_schema does not support streaming; validate JSON mode's final reply locally.
        stream = await _client(settings.groq_api_key).chat.completions.create(
            model=settings.groq_model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": build_user_prompt(profile, message)},
            ],
            response_format={"type": "json_object"},
            stream=True,
            reasoning_effort="low",
            max_completion_tokens=MAX_OUTPUT_TOKENS,
            temperature=0.2,
        )
        async with stream:
            async for chunk in stream:
                if chunk.choices and chunk.choices[0].delta.content:
                    yield chunk.choices[0].delta.content


async def stream_answer(settings, profile, message):
    for provider in provider_order(settings):
        raw = ""
        visible = ""
        try:
            async with aclosing(provider_chunks(provider, settings, profile, message)) as chunks:
                async for chunk in chunks:
                    raw += chunk
                    if len(raw) > 65536:
                        raise ValueError("Provider reply exceeded size limit")
                    try:
                        partial = from_json(raw, allow_partial="trailing-strings")
                    except ValueError:
                        continue
                    answer = partial.get("answer", "") if isinstance(partial, dict) else ""
                    if not isinstance(answer, str) or not answer.startswith(visible):
                        raise ValueError("Provider changed the streamed answer")
                    delta = answer[len(visible):]
                    if delta:
                        visible = answer
                        yield {"type": "delta", "text": delta}
            reply = AiReply.model_validate_json(raw, strict=True)
            if not reply.answer.strip() or reply.answer != visible:
                raise ValueError("Empty or inconsistent provider reply")
            yield {"type": "result", "reply": reply, "provider": provider}
            return
        except Exception as error:
            logger.warning("Streaming provider %s failed: %s", provider, error)
            if visible:
                raise LLMUnavailableError("stream interrupted") from error
    raise LLMUnavailableError("all LLM providers failed")
