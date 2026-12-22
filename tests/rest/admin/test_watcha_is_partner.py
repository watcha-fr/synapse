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


class AdminLastSeenFilterTestCase(unittest.HomeserverTestCase):
    """The admin console lists accounts not seen since a date, never-seen ones included."""

    servlets = [
        synapse.rest.admin.register_servlets,
        login.register_servlets,
    ]

    def prepare(self, reactor, clock, hs):
        self.admin = self.register_user("admin", "pass", admin=True)
        self.admin_tok = self.login("admin", "pass")
        self.recent = self.register_user("recent", "pass")
        self.old = self.register_user("old", "pass")
        self.never = self.register_user("never", "pass")
        store = hs.get_datastores().main
        for user_id, last_seen in ((self.recent, 5_000_000), (self.old, 1_000)):
            self.get_success(
                store.db_pool.simple_insert(
                    "user_ips",
                    {
                        "user_id": user_id,
                        "access_token": "token-" + user_id,
                        "device_id": None,
                        "ip": "127.0.0.1",
                        "user_agent": "test",
                        "last_seen": last_seen,
                    },
                )
            )

    def _names(self, query: str) -> set[str]:
        channel = self.make_request(
            "GET", "/_synapse/admin/v2/users" + query, access_token=self.admin_tok
        )
        self.assertEqual(200, channel.code, msg=channel.json_body)
        return {u["name"] for u in channel.json_body["users"]}

    def test_last_seen_before_keeps_old_and_never_seen(self):
        names = self._names("?last_seen_before=2000000")
        self.assertIn(self.old, names)
        self.assertIn(self.never, names)
        self.assertNotIn(self.recent, names)

    def test_without_filter_lists_everyone(self):
        names = self._names("")
        self.assertTrue({self.recent, self.old, self.never} <= names)

    def test_sort_by_last_seen_puts_never_seen_last_when_descending(self):
        channel = self.make_request(
            "GET",
            "/_synapse/admin/v2/users?order_by=last_seen_ts&dir=b",
            access_token=self.admin_tok,
        )
        self.assertEqual(200, channel.code, msg=channel.json_body)
        names = [u["name"] for u in channel.json_body["users"]]
        self.assertEqual(names[:2], [self.recent, self.old])
