# watcha+
import base64
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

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
                    "attachments": [
                        {
                            "filename": "a.png",
                            "size": "12",
                            "id": 5,
                            "preferences": {"Content-Type": "image/png"},
                        },
                        {
                            "filename": "page.html",
                            "size": "3",
                            "id": 6,
                            "preferences": {"Content-Type": "text/html"},
                        },
                    ],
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

    def test_flags_the_tickets_awaiting_a_reply(self) -> None:
        channel = self.make_request("GET", URL, access_token=self.admin_tok)
        self.assertTrue(channel.json_body["tickets"][0]["awaiting_reply"])

        original = self._zammad_get

        async def customer_last(uri: str, args: dict, headers: dict) -> Any:
            result = await original(uri, args, headers)
            if uri.endswith("/by_ticket/7"):
                result = result + [{"id": 9, "sender": "Customer", "body": "Merci"}]
            return result

        self.http.get_json.side_effect = customer_last
        channel = self.make_request("GET", URL, access_token=self.admin_tok)
        self.assertFalse(channel.json_body["tickets"][0]["awaiting_reply"])

        async def closed(uri: str, args: dict, headers: dict) -> Any:
            if uri == f"{ZAMMAD}/api/v1/tickets":
                return [{"id": 7, "number": "13007", "state": "closed"}]
            raise AssertionError(uri)

        self.http.get_json.side_effect = closed
        channel = self.make_request("GET", URL, access_token=self.admin_tok)
        self.assertFalse(channel.json_body["tickets"][0]["awaiting_reply"])

    def test_opening_a_ticket_clears_it_for_every_admin(self) -> None:
        channel = self.make_request("GET", URL, access_token=self.admin_tok)
        self.assertTrue(channel.json_body["tickets"][0]["awaiting_reply"])
        channel = self.make_request("GET", URL + "/7", access_token=self.admin_tok)
        self.assertEqual(channel.code, 200, channel.json_body)
        other = self.register_user("other", "pass", admin=True)
        other_tok = self.login("other", "pass")
        self.assertTrue(other)
        channel = self.make_request("GET", URL, access_token=other_tok)
        self.assertFalse(channel.json_body["tickets"][0]["awaiting_reply"])

        original = self._zammad_get

        async def new_answer(uri: str, args: dict, headers: dict) -> Any:
            result = await original(uri, args, headers)
            if uri.endswith("/by_ticket/7"):
                result = result + [{"id": 99, "sender": "Agent", "body": "Et ?"}]
            return result

        self.http.get_json.side_effect = new_answer
        channel = self.make_request("GET", URL, access_token=other_tok)
        self.assertTrue(channel.json_body["tickets"][0]["awaiting_reply"])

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
            articles[1]["attachments"],
            [
                {"id": 5, "filename": "a.png", "size": "12", "mime_type": "image/png"},
                {
                    "id": 6,
                    "filename": "page.html",
                    "size": "3",
                    "mime_type": "application/octet-stream",
                },
            ],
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

    def test_sends_attachments(self) -> None:
        png = base64.b64encode(b"\x89PNG fake").decode()
        attachment = {
            "filename": " capture.png ",
            "mime_type": "image/png",
            "data": png,
        }
        channel = self.make_request(
            "POST",
            URL,
            {"title": "t", "body": "b", "attachments": [attachment]},
            access_token=self.admin_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        sent = self.http.post_json_get_json.call_args.kwargs["post_json"]
        self.assertEqual(
            sent["article"]["attachments"],
            [{"filename": "capture.png", "data": png, "mime-type": "image/png"}],
        )
        channel = self.make_request(
            "POST",
            URL + "/7/articles",
            {"body": "b", "attachments": [attachment]},
            access_token=self.admin_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        sent = self.http.post_json_get_json.call_args.kwargs["post_json"]
        self.assertEqual(sent["attachments"][0]["mime-type"], "image/png")

    def test_places_images_in_the_text(self) -> None:
        png = base64.b64encode(b"\x89PNG fake").decode()
        image = {
            "filename": "c.png",
            "mime_type": "image/png",
            "data": png,
            "inline": True,
        }
        pdf = {"filename": "d.pdf", "mime_type": "application/pdf", "data": png}
        channel = self.make_request(
            "POST",
            URL + "/7/articles",
            {"body": "Voici <b>\ufffc\nfin", "attachments": [image, pdf]},
            access_token=self.admin_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        sent = self.http.post_json_get_json.call_args.kwargs["post_json"]
        self.assertEqual(sent["content_type"], "text/html")
        self.assertEqual(
            sent["body"],
            f'<div>Voici &lt;b&gt;<img src="data:image/png;base64,{png}" '
            'style="max-width: 100%;"><br>fin</div>',
        )
        self.assertEqual(
            sent["attachments"],
            [{"filename": "d.pdf", "data": png, "mime-type": "application/pdf"}],
        )
        for body, attachments in (
            ("sans marque", [image]),
            ("\ufffc\ufffc", [image]),
            ("\ufffc", [{**pdf, "inline": True}]),
        ):
            channel = self.make_request(
                "POST",
                URL,
                {"title": "t", "body": body, "attachments": attachments},
                access_token=self.admin_tok,
            )
            self.assertEqual(channel.code, 400, body)

    @patch("synapse.rest.admin.watcha_support.MAX_ATTACHMENT_SIZE", 10)
    def test_refuses_bad_attachments(self) -> None:
        png = base64.b64encode(b"x").decode()
        big = base64.b64encode(b"x" * 11).decode()
        for attachments in (
            [{"filename": "a.html", "mime_type": "text/html", "data": png}],
            [{"filename": "a.png", "mime_type": "image/png", "data": "not base64!"}],
            [{"filename": "", "mime_type": "image/png", "data": png}],
            [{"filename": "a.png", "mime_type": "image/png", "data": png}] * 6,
            [{"filename": "a.png", "mime_type": "image/png", "data": big}],
            "a.png",
        ):
            channel = self.make_request(
                "POST",
                URL,
                {"title": "t", "body": "b", "attachments": attachments},
                access_token=self.admin_tok,
            )
            self.assertEqual(channel.code, 400)
        self.http.post_json_get_json.assert_not_called()

    def test_shows_and_reads_inline_images(self) -> None:
        inline = {
            "id": 4,
            "sender": "Agent",
            "from": "Jeanne",
            "content_type": "text/html",
            "body": '<img src="/api/v1/ticket_attachment/7/4/8?view=inline">'
            '<img src="/api/v1/ticket_attachment/7/3/5?view=inline">',
        }
        original = self._zammad_get

        async def with_inline(uri: str, args: dict, headers: dict) -> Any:
            result = await original(uri, args, headers)
            if uri.endswith("/by_ticket/7"):
                result = result + [inline]
            return result

        self.http.get_json.side_effect = with_inline
        channel = self.make_request("GET", URL + "/7", access_token=self.admin_tok)
        self.assertEqual(
            channel.json_body["articles"][-1]["attachments"],
            [
                {
                    "id": 8,
                    "filename": "image-8",
                    "size": None,
                    "mime_type": "image/*",
                    "inline": True,
                }
            ],
        )

        async def get_file(uri: str, output: Any, max_size: int, headers: dict) -> Any:
            assert uri == f"{ZAMMAD}/api/v1/ticket_attachment/7/4/8", uri
            output.write(b"\x89PNG")
            return 4, {b"Content-Type": [b"image/png"]}, uri, 200

        self.http.get_file = AsyncMock(side_effect=get_file)
        channel = self.make_request(
            "GET", URL + "/7/attachments/4/8", access_token=self.admin_tok
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(channel.json_body["mime_type"], "image/png")
        channel = self.make_request(
            "GET", URL + "/7/attachments/4/9", access_token=self.admin_tok
        )
        self.assertEqual(channel.code, 404)

    def test_reads_a_public_attachment_only(self) -> None:
        async def get_file(uri: str, output: Any, max_size: int, headers: dict) -> Any:
            assert uri == f"{ZAMMAD}/api/v1/ticket_attachment/7/3/5", uri
            output.write(b"\x89PNG")
            return 4, {b"Content-Type": [b"image/png"]}, uri, 200

        self.http.get_file = AsyncMock(side_effect=get_file)
        channel = self.make_request(
            "GET", URL + "/7/attachments/3/5", access_token=self.admin_tok
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(channel.json_body["mime_type"], "image/png")
        self.assertEqual(base64.b64decode(channel.json_body["data"]), b"\x89PNG")
        for path in ("/7/attachments/2/5", "/7/attachments/3/9", "/8/attachments/3/5"):
            channel = self.make_request("GET", URL + path, access_token=self.admin_tok)
            self.assertEqual(channel.code, 404, path)
        channel = self.make_request(
            "GET", URL + "/7/attachments/3/5", access_token=self.user_tok
        )
        self.assertEqual(channel.code, 403)
        self.assertEqual(self.http.get_file.call_count, 1)


class SupportNotConfiguredTestCase(unittest.HomeserverTestCase):
    servlets = [admin.register_servlets, login.register_servlets]

    def test_is_not_found(self) -> None:
        self.register_user("admin", "pass", admin=True)
        tok = self.login("admin", "pass")
        channel = self.make_request("GET", URL, access_token=tok)
        self.assertEqual(channel.code, 404)


# +watcha
