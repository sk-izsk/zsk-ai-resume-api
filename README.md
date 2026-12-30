# ZSK AI Resume API

FastAPI backend for the portfolio Ask AI feature.

## Local setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Fill `.env`. For local development, use the Vite portfolio URL:

```env
PORTFOLIO_PROFILE_URL=http://127.0.0.1:2222/resume-ai-profile.json
PORTFOLIO_PROFILE_PATH=/Volumes/Mac Mini 1tb Ext/Projects/React/zsk-portfolio/public/resume-ai-profile.json
RATE_LIMIT_ENABLED=false
```

For Render production, use the Netlify URL:

```env
PORTFOLIO_PROFILE_URL=https://izsk.netlify.app/resume-ai-profile.json
PORTFOLIO_PROFILE_PATH=
```

Then run:

```bash
uvicorn app.main:app --reload --port 8000
```

Health check:

```bash
curl http://localhost:8000/health
```

Self-check:

```bash
python -m unittest discover -s tests
```

Chat:

```bash
curl -N -X POST http://localhost:8000/chat/stream \
  -H "Content-Type: application/json" \
  -d '{"message":"What are Zeeshan strongest React projects?"}'
```

## Render

Build command:

```bash
pip install -r requirements.txt
```

Start command:

```bash
uvicorn app.main:app --host 0.0.0.0 --port $PORT
```

Set these environment variables in Render:

```env
GROQ_API_KEY=
GROQ_MODEL=openai/gpt-oss-120b
PRIMARY_LLM_PROVIDER=google
GOOGLE_API_KEY=
GOOGLE_MODEL=gemini-3.5-flash-lite
UPSTASH_REDIS_REST_URL=
UPSTASH_REDIS_REST_TOKEN=
PORTFOLIO_PROFILE_URL=https://izsk.netlify.app/resume-ai-profile.json
PORTFOLIO_PROFILE_PATH=
ALLOWED_ORIGINS=https://izsk.netlify.app
RATE_LIMIT_MAX_REQUESTS=3
RATE_LIMIT_WINDOW_SECONDS=3600
RATE_LIMIT_MAX_REFUSALS=10
MAX_DAILY_UNCACHED_CHATS=100
CACHE_TTL_SECONDS=604800
PROFILE_TTL_SECONDS=900
NETLIFY_PROXY_SECRET=
RESEND_API_KEY=
CONTACT_EMAIL=
RATE_LIMIT_ENABLED=true
CACHE_VERSION=professional-first-v2
```

## Rate limiting and the visitor's IP

Each IP gets `RATE_LIMIT_MAX_REQUESTS` replies per `RATE_LIMIT_WINDOW_SECONDS`. Off-topic refusals count as
replies. Requests that failed or were stopped before any text don't, but `RATE_LIMIT_MAX_REFUSALS` caps those,
so nobody can use up tokens for free. All IPv6 addresses of one home network (a /64) count as one visitor.

Across all visitors, at most `MAX_DAILY_UNCACHED_CHATS` uncached chat requests can reach an LLM in a rolling
24-hour window. Cached replies do not use this budget. If Redis is unavailable, uncached chat and contact
messages stop before calling paid providers; the API does not fall back to a per-process daily budget.

A request can be 128 KB at most. Larger ones get a 413 before anything else runs.

The API never trusts `X-Forwarded-For`, which any client can set. It uses Cloudflare's `CF-Connecting-IP`
(Render sits behind Cloudflare), or, for requests through the site's Netlify proxy, Netlify's
`X-Nf-Client-Connection-Ip`. That header is only trusted when Netlify signed the request:

1. Pick a long random secret.
2. In Netlify, add it as the environment variable `ASK_AI_PROXY_SIGNATURE` (the proxy rule in the site's
   `netlify.toml` signs with it).
3. In Render, set `NETLIFY_PROXY_SECRET` to the same value.

Unsigned Netlify IP headers are ignored, including when `NETLIFY_PROXY_SECRET` is unset.
Direct Render traffic uses `CF-Connecting-IP`; configure the signing secret if you still use the proxy.

`GET /health` is cheap and doesn't touch Redis; `GET /health?deep=true` also checks Redis.

`GET /usage` returns the visitor's `remaining`, `reset_in_seconds` and `allowed` without using a request, so
the site can show the right count when the chat opens.

## Contact form

`POST /contact` takes `name`, `email` and `message`, and emails them to `CONTACT_EMAIL` with the visitor as the
reply address. It answers 204 when the email was accepted, 429 after five messages from one visitor in an hour,
and 502 when sending failed. Messages are not stored or logged.

Empty fields, temporary addresses (the `disposable-email-domains` list; update that package now and then) and
domains that don't receive email get a 422. The domain is looked up at Cloudflare. When that fails, the message
is sent anyway. All visitors together can send 40 messages a day.

It uses [Resend](https://resend.com), whose free plan sends 100 emails a day:

1. Create a free account **with the address that should receive the messages**. Without a domain of your own,
   Resend only sends to that address.
2. Create an API key that can only send emails.
3. In Render, set `RESEND_API_KEY` to that key and `CONTACT_EMAIL` to the same address.

## Streaming chat

`POST /chat/stream` accepts a JSON body such as `{"message":"React experience?"}` and returns SSE data
events with a `type` discriminator: `start`, `delta` (`text`), `complete` (the
ChatResponse fields), or `error` (`code`, `remaining`, `reset_in_seconds`). An EOF
without `complete` is incomplete output. Usage and final stream events include
`rate_limit_enabled`; clients display Unlimited when it is false. Rate limiting before the stream starts
returns HTTP 429 using the existing error shape.
When the shared daily chat budget is exhausted or unavailable, the stream ends with an `error` event whose
code is `daily_limit_reached`.

The frontend must call Render directly: deployed tests confirmed the Netlify proxy
buffers SSE. Configure `ALLOWED_ORIGINS` for the frontend origin. Both streaming
and usage requests should use the direct URL to share visitor identity.

Google streams schema-constrained JSON; Groq streams JSON mode because its strict
structured-output mode does not support streaming. The API buffers provider text until
Pydantic validates the complete reply, then sends one `delta` followed by `complete`.
Blocked replies use the fixed refusal text and no sources. Provider fallback is allowed
only before the provider has generated answer text. Only complete, validated replies enter
the cache. Cached replies complete immediately. The frontend animates the validated answer.

Completed answers/refusals and user cancellation after text consume an attempt.
Failures and cancellation before text refund it, but count towards `RATE_LIMIT_MAX_REFUSALS`. Disconnect cleanup closes the
provider stream and shields quota settlement from response cancellation.

Requirements are pinned to the latest stable direct releases checked on December 30,
2026. Install with `pip install --upgrade --upgrade-strategy eager -r requirements.txt`
to update transitive dependencies to the latest compatible versions too.
