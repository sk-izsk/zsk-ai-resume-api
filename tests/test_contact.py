import json
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from app import contact, main
from test_rate_limit import DownRedis, FakeRedis, make_settings

MESSAGE = {"name": "Ada", "email": "ada@example.com", "message": "Hello <b>you</b>\nBye", "website": ""}


class ContactTest(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.status = 200
        self.dns = {"Status": 0, "Answer": [{"type": 15, "data": "10 mail.example.com."}]}
        transport = httpx.MockTransport(self.resend)
        real_client = httpx.AsyncClient
        settings = make_settings(RESEND_API_KEY="key", CONTACT_EMAIL="owner@example.com")
        for item in [
            patch.object(main, "redis", FakeRedis()),
            patch.object(main, "settings", settings),
            patch.object(contact.httpx, "AsyncClient", lambda **options: real_client(transport=transport, **options)),
        ]:
            item.start()
            self.addCleanup(item.stop)
        self.client = TestClient(main.app)

    def resend(self, request):
        if request.url.host == "cloudflare-dns.com":
            if self.dns is None:
                raise httpx.ConnectError("down")
            return httpx.Response(200, json=self.dns)
        self.sent.append(request)
        return httpx.Response(self.status, json={"id": "1"})

    def send(self, **changes):
        return self.client.post("/contact", json={**MESSAGE, **changes})

    def test_emails_the_owner_and_replies_go_to_the_visitor(self):
        self.assertEqual(self.send().status_code, 204)

        email = json.loads(self.sent[0].content)
        self.assertEqual(self.sent[0].headers["authorization"], "Bearer key")
        self.assertEqual(email["to"], ["owner@example.com"])
        self.assertEqual(email["reply_to"], "ada@example.com")
        self.assertIn(MESSAGE["message"], email["text"])
        self.assertNotIn("html", email)

    def test_bots_get_a_normal_answer_but_nothing_is_sent(self):
        self.assertEqual(self.send(website="https://spam.example").status_code, 204)
        self.assertEqual(self.sent, [])

    def test_rejects_bad_input(self):
        for changes in [
            {"name": ""},
            {"name": " "},
            {"name": "\u200b"},
            {"email": ""},
            {"message": " \n "},
            {"message": "..."},
            {"name": "Ada\nBcc: all@example.com"},
            {"email": "ada"},
            {"email": "a@b.co, c@d.co"},
            {"message": ""},
            {"message": "a" * 5_001},
        ]:
            self.assertEqual(self.send(**changes).status_code, 422, changes)
        self.assertEqual(self.sent, [])

    def test_rejects_temporary_addresses(self):
        for email in ["a@mailinator.com", "a@Mailinator.com", "a@inbox.mailinator.com"]:
            reply = self.send(email=email)
            self.assertEqual((reply.status_code, reply.json()["detail"]), (422, {"code": "email_temporary"}))
        self.assertEqual(self.sent, [])

    def test_rejects_domains_that_do_not_receive_email(self):
        for self.dns in [{"Status": 3}, {"Status": 0, "Answer": [{"type": 15, "data": "0 ."}]}]:
            reply = self.send()
            self.assertEqual((reply.status_code, reply.json()["detail"]), (422, {"code": "email_unknown"}))
        self.assertEqual(self.sent, [])

    def test_an_unclear_lookup_does_not_turn_a_visitor_away(self):
        for self.dns in [None, {"Status": 2}, {"Status": 0}]:
            self.assertEqual(self.send().status_code, 204)

    def test_all_visitors_together_have_a_daily_limit(self):
        codes = [
            self.client.post("/contact", json=MESSAGE, headers={"cf-connecting-ip": f"203.0.113.{n}"}).status_code
            for n in range(41)
        ]
        self.assertEqual(codes, [204] * 40 + [429])

    def test_stops_after_five_messages(self):
        self.assertEqual([self.send().status_code for _ in range(6)], [204] * 5 + [429])
        self.assertEqual(len(self.sent), 5)

    def test_redis_outage_does_not_send_contact_email(self):
        with patch.object(main, "redis", DownRedis()):
            self.assertEqual(self.send().status_code, 429)
        self.assertEqual(self.sent, [])

    def test_says_so_when_the_email_was_not_accepted(self):
        self.status = 403
        self.assertEqual(self.send().status_code, 502)

    def test_says_so_when_it_is_not_set_up(self):
        with patch.object(main, "settings", make_settings(RESEND_API_KEY=None, CONTACT_EMAIL=None)):
            self.assertEqual(self.send().status_code, 502)


if __name__ == "__main__":
    unittest.main()
