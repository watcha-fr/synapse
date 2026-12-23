import urllib.parse

import synapse.rest.admin
from synapse.rest.client import login, room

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


class AdminLastSeenKeptTestCase(unittest.HomeserverTestCase):
    """The last sign-in outlives the 28-day user_ips purge and the logout."""

    servlets = [
        synapse.rest.admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    def prepare(self, reactor, clock, hs):
        self.store = hs.get_datastores().main
        self.admin = self.register_user("admin", "pass", admin=True)
        self.admin_tok = self.login("admin", "pass")
        self.user = self.register_user("user", "pass")
        self.user_tok = self.login("user", "pass")
        self.wait_for_background_updates()

    def _last_seen(self, user_id: str):
        channel = self.make_request(
            "GET", "/_synapse/admin/v2/users", access_token=self.admin_tok
        )
        self.assertEqual(200, channel.code, msg=channel.json_body)
        return {u["name"]: u["last_seen_ts"] for u in channel.json_body["users"]}[
            user_id
        ]

    def _forget_connections(self, user_id: str):
        for table in ("user_ips", "devices"):
            self.get_success(
                self.store.db_pool.simple_delete(
                    table, {"user_id": user_id}, desc="forget"
                )
            )

    def test_activity_survives_logout_and_purge(self):
        self.get_success(
            self.store.insert_client_ip(
                self.user, self.user_tok, "127.0.0.1", "test", "DEVICE"
            )
        )
        self.reactor.advance(10)
        seen = self._last_seen(self.user)
        self.assertIsNotNone(seen)

        self._forget_connections(self.user)
        self.assertEqual(seen, self._last_seen(self.user))

    def test_initial_fill_reads_memberships_and_visits(self):
        before = self.clock.time_msec()
        self.helper.create_room_as(self.user, tok=self.user_tok)
        joined = self.clock.time_msec()
        self.reactor.advance(10)
        self._forget_connections(self.user)
        self.get_success(
            self.store.db_pool.runInteraction(
                "reset",
                lambda txn: txn.execute("DELETE FROM watcha_user_last_seen"),
            )
        )
        self.get_success(
            self.store.db_pool.simple_insert(
                "user_daily_visits",
                {"user_id": self.admin, "device_id": "D", "timestamp": 42},
            )
        )
        self._forget_connections(self.admin)
        gone = self.register_user("gone", "pass")
        self.get_success(
            self.store.db_pool.simple_insert(
                "user_daily_visits",
                {"user_id": gone, "device_id": "D", "timestamp": 43},
            )
        )
        self.get_success(
            self.store.db_pool.simple_insert("erased_users", {"user_id": gone})
        )
        self.get_success(
            self.store.db_pool.simple_insert(
                "background_updates",
                {
                    "update_name": "watcha_user_last_seen_fill",
                    "progress_json": "{}",
                },
            )
        )
        self.store.db_pool.updates._all_done = False
        self.wait_for_background_updates()

        self.assertTrue(before <= self._last_seen(self.user) <= joined)
        self.assertEqual(42, self._last_seen(self.admin))
        self.assertIsNone(self._last_seen(gone))

    def test_erased_account_keeps_no_last_seen(self):
        self.get_success(
            self.store.insert_client_ip(
                self.user, self.user_tok, "127.0.0.1", "test", "DEVICE"
            )
        )
        self.reactor.advance(10)
        self.get_success(self.store.mark_user_erased(self.user))

        rows = self.get_success(
            self.store.db_pool.simple_select_list(
                "watcha_user_last_seen", {"user_id": self.user}, ("last_seen_ts",)
            )
        )
        self.assertEqual([], rows)
