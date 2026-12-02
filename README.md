# ZSK AI Resume API

FastAPI backend for the portfolio Ask AI feature.

## Local setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Fill `.env`, then run:

For local development, use the Vite portfolio URL:

```env
PORTFOLIO_PROFILE_URL=http://127.0.0.1:4890/resume-ai-profile.json
PORTFOLIO_PROFILE_PATH=/Volumes/Mac Mini 1tb Ext/Projects/React/zsk-portfolio/public/resume-ai-profile.json
RATE_LIMIT_ENABLED=false
```

For Render production, use the Netlify URL:

```env
PORTFOLIO_PROFILE_URL=https://izsk.netlify.app/resume-ai-profile.json
PORTFOLIO_PROFILE_PATH=
```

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

or 

```bash
python -m uvicorn app.main:app --reload --port 8000 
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
CACHE_TTL_SECONDS=604800
PROFILE_TTL_SECONDS=900
NETLIFY_PROXY_SECRET=
RATE_LIMIT_ENABLED=true
CACHE_VERSION=professional-first-v2
```

## Rate limiting and the visitor's IP

Each IP gets `RATE_LIMIT_MAX_REQUESTS` replies per `RATE_LIMIT_WINDOW_SECONDS`. Off-topic refusals count as
replies; only failed requests (503 and other errors) don't.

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

## Temporary streaming proxy probe

`GET /health/stream` emits five timestamped SSE events one second apart. It does not
call a model, access Redis, or consume chat quota. Remove the route and its module
after verifying the production transport.

After deploying the backend, compare Render directly with the existing Netlify proxy:

```bash
python3 scripts/check_stream_probe.py
```

A pass requires all five events to arrive separately at roughly one-second intervals.
Events arriving together suggest buffering; irregular timing needs a repeat. A 404
means this probe is not deployed. This checks transport, not provider streaming or
browser rendering. Pass custom endpoint URLs to check a local server or another host.

## Streaming chat

`POST /chat/stream` accepts a JSON body such as `{"message":"React experience?"}` and returns SSE data
events with a `type` discriminator: `start`, `delta` (`text`), `complete` (the
ChatResponse fields), or `error` (`code`, `remaining`, `reset_in_seconds`). An EOF
without `complete` is incomplete output. Usage and final stream events include
`rate_limit_enabled`; clients display Unlimited when it is false. Rate limiting before the stream starts
returns HTTP 429 using the existing error shape.

The frontend must call Render directly: deployed tests confirmed the Netlify proxy
buffers SSE. Configure `ALLOWED_ORIGINS` for the frontend origin. Both streaming
and usage requests should use the direct URL to share visitor identity.

Google streams schema-constrained JSON; Groq streams JSON mode because its strict
structured-output mode does not support streaming. Pydantic decodes partial answer
strings and validates the complete reply. Sources and refusal flags are final only
at completion. Provider fallback is allowed only before visible text starts. Only
complete, validated replies enter the existing cache. Cached replies complete
immediately.

Completed answers/refusals and user cancellation after text consume an attempt.
Failures and cancellation before text refund it. Disconnect cleanup closes the
provider stream and shields quota settlement from response cancellation.

Requirements are pinned to the latest stable direct releases checked on December 2,
2026. Install with `pip install --upgrade --upgrade-strategy eager -r requirements.txt`
to update transitive dependencies to the latest compatible versions too.
