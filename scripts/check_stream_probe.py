"""Compare real SSE arrival times. Exit nonzero if streaming is not demonstrated."""

import json
import sys
import time
from urllib.request import Request, urlopen
from uuid import uuid4

DEFAULT_URLS = [
    "https://zsk-ai-resume-api.onrender.com/health/stream",
    "https://izsk.netlify.app/api/ask-ai/health/stream",
]


def check(url):
    started = time.monotonic()
    arrivals = []
    emitted = []
    sequences = []
    print(f"\n{url}", flush=True)
    separator = "&" if "?" in url else "?"
    request = Request(
        f"{url}{separator}probe={uuid4().hex}",
        headers={"Accept": "text/event-stream", "Cache-Control": "no-cache"},
    )
    with urlopen(request, timeout=45) as response:
        if not response.headers.get("Content-Type", "").startswith("text/event-stream"):
            raise ValueError("Expected text/event-stream")
        for raw in response:
            if not raw.startswith(b"data: "):
                continue
            event = json.loads(raw[6:])
            arrival = time.monotonic() - started
            arrivals.append(arrival)
            emitted.append(event["emitted_at"])
            sequences.append(event["sequence"])
            print(f"  event {event['sequence']}: received at +{arrival:.3f}s", flush=True)
    if sequences != [1, 2, 3, 4, 5]:
        raise ValueError(f"Incomplete or unexpected events: {sequences}")
    gaps = [b - a for a, b in zip(arrivals, arrivals[1:])]
    span = arrivals[-1] - arrivals[0]
    server_span = emitted[-1] - emitted[0]
    print(f"  server span: {server_span:.3f}s; arrival span: {span:.3f}s", flush=True)
    # Require separated arrivals, not just a slow first byte or one delayed final chunk.
    passed = server_span >= 3.5 and all(0.4 <= gap <= 2.5 for gap in gaps)
    print("  PASS: events arrived incrementally" if passed else
          "  INCONCLUSIVE/BUFFERED: repeat and inspect timing", flush=True)
    return passed


if __name__ == "__main__":
    success = True
    for url in sys.argv[1:] or DEFAULT_URLS:
        try:
            success = check(url) and success
        except Exception as error:
            print(f"  FAIL: {error}", flush=True)
            success = False
    sys.exit(0 if success else 1)
