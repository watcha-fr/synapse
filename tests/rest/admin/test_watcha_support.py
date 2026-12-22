# watcha+
from typing import Any
from unittest.mock import AsyncMock, Mock

from twisted.internet.testing import MemoryReactor

from synapse.api.errors import HttpResponseException
from synapse.rest import admin
from synapse.rest.client import login
from synapse.server import HomeServer
from synapse.util.clock import Clock

from tests import unittest

URL = "/_synapse/admin/v1/watcha_support_tickets"
ZAMMAD = "https://support.test"


class SupportTicketsTestCase(unittest.HomeserverTestCase):
    servlets = [admin.register_servlets, login.register_servlets]

    def default_config(self) -> dict[str, Any]:
        config = super().default_config()
        config["watcha"] = {"zammad_url": ZAMMAD + "/", "zammad_api_token": "secret"}
        return config

    def make_homeserver(self, reactor: MemoryReactor, clock: Clock) -> HomeServer:
        self.http = Mock()
        self.http.get_json = AsyncMock(side_effect=self._zammad_get)
        self.http.post_json_get_json = AsyncMock(
            return_value={"id": 7, "number": "13010"}
        )
        self.http.put_json = AsyncMock(
            side_effect=lambda uri, json_body, headers: {"id": 7, **json_body}
        )
        self.state = "open"
        return self.setup_test_homeserver(proxied_http_client=self.http)

    async def _zammad_get(self, uri: str, args: dict, headers: dict) -> Any:
        assert headers[b"Authorization"] == [b"Token token=secret"]
        if uri == f"{ZAMMAD}/api/v1/tickets":
            return [{"id": 7, "number": "13007", "title": "A", "owner": "agent"}]
        if uri == f"{ZAMMAD}/api/v1/tickets/7":
            return {"id": 7, "number": "13007", "state": self.state}
        if uri == f"{ZAMMAD}/api/v1/ticket_articles/by_ticket/7":
            return [
                {"id": 1, "sender": "Customer", "from": "Watchatest", "body": "Q"},
                {"id": 2, "sender": "Agent", "from": "Jeanne", "internal": True},
                {
                    "id": 3,
                    "sender": "Agent",
                    "from": "Jeanne",
                    "body": "<p>R</p>",
                    "content_type": "text/html",
                    "attachments": [{"filename": "a.png", "size": "12", "id": 5}],
                },
            ]
        raise HttpResponseException(403, "Forbidden", b"")

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.register_user("admin", "pass", admin=True)
        self.admin_tok = self.login("admin", "pass")
        self.register_user("user", "pass")
        self.user_tok = self.login("user", "pass")

    def test_lists_the_tickets(self) -> None:
        channel = self.make_request("GET", URL, access_token=self.admin_tok)
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(channel.json_body["url"], ZAMMAD)
        self.assertEqual(channel.json_body["tickets"][0]["number"], "13007")
        self.assertNotIn("owner", channel.json_body["tickets"][0])

    def test_refuses_non_admins(self) -> None:
        for method, path, body in (
            ("GET", URL, None),
            ("POST", URL, {"title": "t", "body": "b"}),
            ("GET", URL + "/7", None),
            ("PUT", URL + "/7", {"state": "closed"}),
            ("POST", URL + "/7/articles", {"body": "b"}),
        ):
            channel = self.make_request(
                method, path, body or b"", access_token=self.user_tok
            )
            self.assertEqual(channel.code, 403, path)
        self.http.get_json.assert_not_called()
        self.http.post_json_get_json.assert_not_called()
        self.http.put_json.assert_not_called()

    def test_creates_a_ticket(self) -> None:
        channel = self.make_request(
            "POST",
            URL,
            {"title": " Panne ", "body": "Rien ne marche", "customer_id": 1},
            access_token=self.admin_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(channel.json_body["number"], "13010")
        sent = self.http.post_json_get_json.call_args.kwargs["post_json"]
        self.assertEqual(sent["title"], "Panne")
        self.assertEqual(sent["group"], "Support Watcha")
        self.assertNotIn("customer_id", sent)
        self.assertEqual(sent["article"]["body"], "Rien ne marche")
        self.assertFalse(sent["article"]["internal"])

    def test_requires_a_title_and_a_body(self) -> None:
        for body in ({"title": "t", "body": " "}, {"title": 3, "body": "b"}):
            channel = self.make_request("POST", URL, body, access_token=self.admin_tok)
            self.assertEqual(channel.code, 400)
        self.http.post_json_get_json.assert_not_called()

    def test_shows_a_ticket_without_internal_notes(self) -> None:
        channel = self.make_request("GET", URL + "/7", access_token=self.admin_tok)
        self.assertEqual(channel.code, 200, channel.json_body)
        articles = channel.json_body["articles"]
        self.assertEqual([a["id"] for a in articles], [1, 3])
        self.assertIsNone(articles[0]["from"])
        self.assertEqual(articles[1]["from"], "Jeanne")
        self.assertEqual(
            articles[1]["attachments"], [{"filename": "a.png", "size": "12"}]
        )

    def test_unknown_ticket_is_not_found(self) -> None:
        channel = self.make_request("GET", URL + "/8", access_token=self.admin_tok)
        self.assertEqual(channel.code, 404)
        channel = self.make_request(
            "POST", URL + "/8/articles", {"body": "b"}, access_token=self.admin_tok
        )
        self.assertEqual(channel.code, 404)
        self.http.post_json_get_json.assert_not_called()

    def test_replies_and_reopens_a_closed_ticket(self) -> None:
        channel = self.make_request(
            "POST", URL + "/7/articles", {"body": "Merci"}, access_token=self.admin_tok
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        sent = self.http.post_json_get_json.call_args.kwargs["post_json"]
        self.assertEqual(sent["ticket_id"], 7)
        self.assertEqual(sent["body"], "Merci")
        self.http.put_json.assert_not_called()

        self.state = "closed"
        self.make_request(
            "POST", URL + "/7/articles", {"body": "Encore"}, access_token=self.admin_tok
        )
        self.assertEqual(
            self.http.put_json.call_args.kwargs["json_body"], {"state": "open"}
        )

    def test_closes_a_ticket(self) -> None:
        channel = self.make_request(
            "PUT", URL + "/7", {"state": "closed"}, access_token=self.admin_tok
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(
            self.http.put_json.call_args.kwargs["json_body"], {"state": "closed"}
        )
        channel = self.make_request(
            "PUT", URL + "/7", {"state": "merged"}, access_token=self.admin_tok
        )
        self.assertEqual(channel.code, 400)

    def test_reports_zammad_failures_as_bad_gateway(self) -> None:
        self.http.get_json.side_effect = HttpResponseException(401, "Unauthorized", b"")
        channel = self.make_request("GET", URL, access_token=self.admin_tok)
        self.assertEqual(channel.code, 502)


class SupportNotConfiguredTestCase(unittest.HomeserverTestCase):
    servlets = [admin.register_servlets, login.register_servlets]

    def test_is_not_found(self) -> None:
        self.register_user("admin", "pass", admin=True)
        tok = self.login("admin", "pass")
        channel = self.make_request("GET", URL, access_token=tok)
        self.assertEqual(channel.code, 404)


# +watcha
