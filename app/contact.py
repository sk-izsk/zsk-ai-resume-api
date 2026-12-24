"""Sends the site's contact form to CONTACT_EMAIL through Resend.

It uses Resend's web API, because Render's free plan blocks the ports that normal email needs.
"""

import httpx

from app.config import Settings
from app.schemas import ContactRequest

RESEND_URL = "https://api.resend.com/emails"
# shortcut: Resend's shared sender only reaches the owner of the Resend account, verify a domain to email anyone else.
SENDER = "Portfolio <onboarding@resend.dev>"


async def send_contact_email(settings: Settings, contact: ContactRequest) -> None:
    """Raises if the email wasn't accepted, so the form can say so."""
    if not settings.resend_api_key or not settings.contact_email:
        raise RuntimeError("RESEND_API_KEY or CONTACT_EMAIL is not configured")

    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.post(
            RESEND_URL,
            headers={"Authorization": f"Bearer {settings.resend_api_key}"},
            json={
                "from": SENDER,
                "to": [settings.contact_email],
                # "Reply" in the inbox answers the visitor.
                "reply_to": contact.email,
                "subject": f"Portfolio message from {contact.name}",
                "text": f"{contact.message}\n\n{contact.name}\n{contact.email}",
            },
        )
        response.raise_for_status()
