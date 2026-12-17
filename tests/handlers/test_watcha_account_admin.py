from unittest.mock import AsyncMock

from synapse.api.errors import HttpResponseException, NextcloudError
from synapse.http.watcha_keycloak_client import KeycloakClient
from synapse.rest import admin
from synapse.rest.client import login

from tests.unittest import HomeserverTestCase


class AccountAdminStatusTestCase(HomeserverTestCase):
    """Promoting or demoting an administrator in the console carries the status
    to the `/admin` group of Keycloak and the `admin` group of Nextcloud. It was
    only carried at creation before."""

    servlets = [admin.register_servlets, login.register_servlets]

    def prepare(self, reactor, clock, hs):
        self.store = hs.get_datastores().main
        self.handler = hs.get_account_lifecycle_handler()

        # `default_config()` declares none of the Watcha flags.
        self.handler.config.watcha.managed_idp = True
        self.handler.config.watcha.nextcloud_integration = True

        self.keycloak_client = self.handler.keycloak_client
        self.nextcloud_client = self.handler.nextcloud_client
        self.keycloak_client.set_user_in_group = AsyncMock(return_value=True)
        self.nextcloud_client.add_user_to_group = AsyncMock()
        self.nextcloud_client.remove_user_from_group = AsyncMock()

        self.admin_id = self.register_user("admin", "pass", admin=True)
        self.admin_tok = self.login("admin", "pass")

        self.user_id = self.register_user("8b1f3c", "pass")
        self.get_success(
            self.store.record_user_external_id(
                "oidc", "8b1f3c", self.user_id, "jdupont"
            )
        )

    def _is_admin(self):
        return self.get_success(self.store.is_server_admin(self.user_id))

    def _put_v2(self, admin_status):
        return self.make_request(
            "PUT",
            f"/_synapse/admin/v2/users/{self.user_id}",
            {"admin": admin_status},
            access_token=self.admin_tok,
        )

    def test_promotion_from_the_console_reaches_both_systems(self):
        channel = self._put_v2(True)

        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertTrue(self._is_admin())
        self.keycloak_client.set_user_in_group.assert_called_once_with(
            "8b1f3c", "/admin", True
        )
        self.nextcloud_client.add_user_to_group.assert_called_once_with(
            "jdupont", "admin"
        )

    def test_demotion_from_the_console_reaches_both_systems(self):
        self._put_v2(True)
        self.keycloak_client.set_user_in_group.reset_mock()

        channel = self._put_v2(False)

        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertFalse(self._is_admin())
        self.keycloak_client.set_user_in_group.assert_called_once_with(
            "8b1f3c", "/admin", False
        )
        self.nextcloud_client.remove_user_from_group.assert_called_once_with(
            "jdupont", "admin"
        )

    def test_unchanged_status_touches_nothing(self):
        """The console sends the whole record back on every edit: a status that
        did not change must not call Keycloak nor Nextcloud."""
        channel = self._put_v2(False)

        self.assertEqual(channel.code, 200, channel.json_body)
        self.keycloak_client.set_user_in_group.assert_not_called()
        self.nextcloud_client.remove_user_from_group.assert_not_called()

    def test_the_v1_endpoint_goes_the_same_way(self):
        channel = self.make_request(
            "PUT",
            f"/_synapse/admin/v1/users/{self.user_id}/admin",
            {"admin": True},
            access_token=self.admin_tok,
        )

        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertTrue(self._is_admin())
        self.keycloak_client.set_user_in_group.assert_called_once_with(
            "8b1f3c", "/admin", True
        )
        self.nextcloud_client.add_user_to_group.assert_called_once_with(
            "jdupont", "admin"
        )

    def test_demoting_oneself_is_still_refused(self):
        channel = self.make_request(
            "PUT",
            f"/_synapse/admin/v2/users/{self.admin_id}",
            {"admin": False},
            access_token=self.admin_tok,
        )

        self.assertEqual(channel.code, 400, channel.json_body)
        self.keycloak_client.set_user_in_group.assert_not_called()

    def test_synapse_keeps_the_status_when_keycloak_refuses(self):
        """External systems first: a refusal leaves the role unchanged
        everywhere, and the administrator can retry."""
        self.keycloak_client.set_user_in_group = AsyncMock(
            side_effect=HttpResponseException(503, "Service Unavailable", b"")
        )

        self.get_failure(
            self.handler.set_account_admin(self.user_id, True),
            HttpResponseException,
        )

        self.assertFalse(self._is_admin())
        self.nextcloud_client.add_user_to_group.assert_not_called()

    def test_synapse_keeps_the_status_when_nextcloud_refuses(self):
        self.nextcloud_client.add_user_to_group = AsyncMock(
            side_effect=NextcloudError(104, "insufficient privileges")
        )

        self.get_failure(
            self.handler.set_account_admin(self.user_id, True),
            NextcloudError,
        )

        self.assertFalse(self._is_admin())

    def test_missing_nextcloud_account_does_not_block_the_promotion(self):
        """The Nextcloud account is born at the first login, and the connector's
        declaration then grants the group to an administrator."""
        self.nextcloud_client.add_user_to_group = AsyncMock(
            side_effect=NextcloudError(103, "user does not exist")
        )

        self.get_success(self.handler.set_account_admin(self.user_id, True))

        self.assertTrue(self._is_admin())

    def test_local_account_only_changes_synapse(self):
        local_user = self.register_user("local", "pass")

        self.get_success(self.handler.set_account_admin(local_user, True))

        self.assertTrue(self.get_success(self.store.is_server_admin(local_user)))
        self.keycloak_client.set_user_in_group.assert_not_called()
        self.nextcloud_client.add_user_to_group.assert_not_called()

    def test_nextcloud_is_left_alone_when_integration_is_off(self):
        self.handler.config.watcha.nextcloud_integration = False

        self.get_success(self.handler.set_account_admin(self.user_id, True))

        self.keycloak_client.set_user_in_group.assert_called_once()
        self.nextcloud_client.add_user_to_group.assert_not_called()

    def test_nothing_external_without_a_managed_idp(self):
        self.handler.config.watcha.managed_idp = False

        self.get_success(self.handler.set_account_admin(self.user_id, True))

        self.assertTrue(self._is_admin())
        self.keycloak_client.set_user_in_group.assert_not_called()
        self.nextcloud_client.add_user_to_group.assert_not_called()


class KeycloakGroupsTestCase(HomeserverTestCase):
    """The Keycloak client side: group membership and creation payload."""

    def prepare(self, reactor, clock, hs):
        self.client = KeycloakClient(hs)
        self.client._get_header = AsyncMock(return_value={})
        self.client.put_json_get_response = AsyncMock()
        self.client.delete_get_json = AsyncMock(return_value={})
        self.client.post_json_get_response = AsyncMock()

    def test_joining_resolves_the_group_by_its_path(self):
        self.client.get_json = AsyncMock(return_value={"id": "g-42"})

        found = self.get_success(self.client.set_user_in_group("u-1", "/admin", True))

        self.assertTrue(found)
        self.assertTrue(
            self.client.get_json.call_args.kwargs["uri"].endswith(
                "/group-by-path/admin"
            )
        )
        self.assertTrue(
            self.client.put_json_get_response.call_args.kwargs["uri"].endswith(
                "/users/u-1/groups/g-42"
            )
        )
        self.client.delete_get_json.assert_not_called()

    def test_leaving_deletes_the_membership(self):
        self.client.get_json = AsyncMock(return_value={"id": "g-42"})

        self.get_success(self.client.set_user_in_group("u-1", "/admin", False))

        self.assertTrue(
            self.client.delete_get_json.call_args.kwargs["uri"].endswith(
                "/users/u-1/groups/g-42"
            )
        )
        self.client.put_json_get_response.assert_not_called()

    def test_realm_without_the_group_is_skipped(self):
        self.client.get_json = AsyncMock(
            side_effect=HttpResponseException(404, "Not Found", b"")
        )

        found = self.get_success(self.client.set_user_in_group("u-1", "/admin", True))

        self.assertFalse(found)
        self.client.put_json_get_response.assert_not_called()

    def test_an_admin_partner_keeps_both_groups_at_creation(self):
        """The partner status used to overwrite the `/admin` group."""
        self.get_success(
            self.client.add_user(
                password_hash=None,
                email_address="a@example.com",
                is_partner=True,
                is_admin=True,
                keycloak_as_broker=True,
            )
        )

        user = self.client.post_json_get_response.call_args.kwargs["post_json"]
        self.assertEqual(user["groups"], ["/admin", "/partner"])
