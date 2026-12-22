import urllib.parse

import synapse.rest.admin
from synapse.rest.client import login

from tests import unittest


class AdminIsPartnerTestCase(unittest.HomeserverTestCase):
    """The admin console tells partners apart: is_partner in the user list and the user details."""

    servlets = [
        synapse.rest.admin.register_servlets,
        login.register_servlets,
    ]

    def prepare(self, reactor, clock, hs):
        self.admin = self.register_user("admin", "pass", admin=True)
        self.admin_tok = self.login("admin", "pass")
        self.collaborator = self.register_user("collaborator", "pass")
        self.partner = self.register_user("partner", "pass", is_partner=True)

    def test_user_list_flags_partners(self):
        channel = self.make_request(
            "GET", "/_synapse/admin/v2/users", access_token=self.admin_tok
        )
        self.assertEqual(200, channel.code, msg=channel.json_body)
        flags = {u["name"]: u["is_partner"] for u in channel.json_body["users"]}
        self.assertEqual(
            flags,
            {self.admin: False, self.collaborator: False, self.partner: True},
        )

    def test_user_details_flag_partners(self):
        for user_id, expected in ((self.partner, True), (self.collaborator, False)):
            channel = self.make_request(
                "GET",
                "/_synapse/admin/v2/users/" + urllib.parse.quote(user_id),
                access_token=self.admin_tok,
            )
            self.assertEqual(200, channel.code, msg=channel.json_body)
            self.assertEqual(expected, channel.json_body["is_partner"])

    def test_user_list_hides_partners(self):
        channel = self.make_request(
            "GET",
            "/_synapse/admin/v2/users?partners=false",
            access_token=self.admin_tok,
        )
        self.assertEqual(200, channel.code, msg=channel.json_body)
        self.assertEqual(
            {u["name"] for u in channel.json_body["users"]},
            {self.admin, self.collaborator},
        )
        self.assertEqual(2, channel.json_body["total"])
