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
        config["watcha"] = {
            "zammad_url": ZAMMAD + "/",
            "zammad_api_token": "secret",
            "zammad_organization": "Instance",
        }
        return config

    def make_homeserver(self, reactor: MemoryReactor, clock: Clock) -> HomeServer:
        self.http = Mock()
        self.http.get_json = AsyncMock(side_effect=self._zammad_get)
        self.http.post_json_get_json = AsyncMock(
            return_value={"id": 7, "number": "13010"}
        )
        self.tickets = [
            {
                "id": 1,
                "number": "13001",
                "title": "A",
                "state": "open",
                "organization_id": 3,
            },
            {
                "id": 2,
                "number": "13002",
                "title": "B",
                "state": "new",
                "organization_id": 4,
            },
        ]
        self.zammad_users = [{"id": 42, "email": "Admin@Example.com"}]
        return self.setup_test_homeserver(proxied_http_client=self.http)

    async def _zammad_get(self, uri: str, args: dict, headers: dict) -> Any:
        assert headers[b"Authorization"] == [b"Token token=secret"]
        if uri.endswith("/organizations/search"):
            return [
                {"id": 9, "name": "Instance du voisin"},
                {"id": 3, "name": "Instance"},
            ]
        if uri.endswith("/tickets/search"):
            return self.tickets
        if uri.endswith("/users/search"):
            return self.zammad_users
        raise AssertionError(uri)

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.admin = self.register_user("admin", "pass", admin=True)
        self.admin_tok = self.login("admin", "pass")
        self.user = self.register_user("user", "pass")
        self.user_tok = self.login("user", "pass")
        self.get_success(
            hs.get_datastores().main.user_add_threepid(
                self.admin, "email", "admin@example.com", 0, 0
            )
        )

    def test_lists_the_instance_tickets_only(self) -> None:
        channel = self.make_request("GET", URL, access_token=self.admin_tok)
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(channel.json_body["url"], ZAMMAD)
        self.assertEqual([t["number"] for t in channel.json_body["tickets"]], ["13001"])
        args = self.http.get_json.call_args_list[-1].kwargs["args"]
        self.assertEqual(args["condition[ticket.organization_id][value]"], "3")
        self.assertNotIn("organization_id", channel.json_body["tickets"][0])

    def test_refuses_non_admins(self) -> None:
        channel = self.make_request("GET", URL, access_token=self.user_tok)
        self.assertEqual(channel.code, 403)
        channel = self.make_request(
            "POST", URL, {"title": "t", "description": "d"}, access_token=self.user_tok
        )
        self.assertEqual(channel.code, 403)
        self.http.get_json.assert_not_called()
        self.http.post_json_get_json.assert_not_called()

    def test_creates_the_ticket_for_the_signed_in_admin(self) -> None:
        channel = self.make_request(
            "POST",
            URL,
            {"title": " Panne ", "description": "Rien ne marche", "customer_id": 1},
            access_token=self.admin_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(channel.json_body["number"], "13010")
        sent = self.http.post_json_get_json.call_args.kwargs["post_json"]
        self.assertEqual(sent["title"], "Panne")
        self.assertEqual(sent["customer_id"], 42)
        self.assertEqual(sent["organization_id"], 3)
        self.assertEqual(sent["group"], "Support Watcha")
        self.assertIn("Rien ne marche", sent["article"]["body"])
        self.assertIn(self.admin, sent["article"]["body"])

    def test_asks_to_sign_in_to_support_first(self) -> None:
        self.zammad_users = []
        channel = self.make_request(
            "POST", URL, {"title": "t", "description": "d"}, access_token=self.admin_tok
        )
        self.assertEqual(channel.code, 409)
        self.assertEqual(channel.json_body["errcode"], "WATCHA_NOT_IN_SUPPORT")
        self.http.post_json_get_json.assert_not_called()

    def test_requires_a_title_and_a_description(self) -> None:
        channel = self.make_request(
            "POST", URL, {"title": "t", "description": " "}, access_token=self.admin_tok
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
