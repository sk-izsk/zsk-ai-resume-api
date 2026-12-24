"""Catches addresses that can't be answered: temporary ones and domains that don't receive email.

It can't tell whether a mailbox exists or belongs to the visitor. Only a confirmation email could.
"""

import logging
from typing import Literal

import httpx
from disposable_email_domains import blocklist

logger = logging.getLogger(__name__)

EmailProblem = Literal["email_temporary", "email_unknown"]

# DNS over the web, so it works on every host. Only the domain is sent, never the address.
DNS_URL = "https://cloudflare-dns.com/dns-query"
NO_SUCH_DOMAIN = 3


def _is_temporary(domain: str) -> bool:
    parts = domain.split(".")
    return any(".".join(parts[start:]) in blocklist for start in range(len(parts) - 1))


async def _receives_email(domain: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=4, headers={"Accept": "application/dns-json"}) as client:
            response = await client.get(DNS_URL, params={"name": domain, "type": "MX"})
            response.raise_for_status()
            reply = response.json()
            records = [record["data"] for record in reply.get("Answer", []) if record["type"] == 15]
            # A single record "0 ." is how a domain says that it takes no email.
            return reply["Status"] != NO_SUCH_DOMAIN and records != ["0 ."]
    except Exception as error:
        # A lookup that fails must not turn a real visitor away.
        logger.warning("Email domain lookup failed: %s", error)
        return True


async def find_email_problem(email: str) -> EmailProblem | None:
    domain = email.rpartition("@")[2].lower()
    if _is_temporary(domain):
        return "email_temporary"
    return None if await _receives_email(domain) else "email_unknown"
