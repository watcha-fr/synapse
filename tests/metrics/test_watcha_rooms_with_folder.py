# watcha+
from unittest.mock import AsyncMock, patch

from twisted.internet.testing import MemoryReactor

from synapse.metrics.common_usage_metrics import nextcloud_group_shares_gauge
from synapse.rest import admin
from synapse.rest.client import login, room
from synapse.server import HomeServer
from synapse.util.clock import Clock

from tests import unittest


class RoomsWithFolderMetricTestCase(unittest.HomeserverTestCase):
    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.store = hs.get_datastores().main
        self.manager = hs.get_common_usage_metrics_manager()

    def test_counts_rooms_bound_to_a_folder(self) -> None:
        metrics = self.get_success(self.manager.get_metrics())
        self.assertEqual(metrics.rooms_with_folder, 0)

        self.get_success(self.store.register_share("!a:test", "11"))
        self.get_success(self.store.register_share("!b:test", "12"))
        # re-binding a room replaces its share, it does not add one
        self.get_success(self.store.register_share("!a:test", "13"))
        metrics = self.get_success(self.manager.get_metrics())
        self.assertEqual(metrics.rooms_with_folder, 2)

        self.get_success(self.store.delete_share("!b:test"))
        metrics = self.get_success(self.manager.get_metrics())
        self.assertEqual(metrics.rooms_with_folder, 1)

    def test_purging_a_room_forgets_its_folder(self) -> None:
        user = self.register_user("owner", "pass")
        tok = self.login("owner", "pass")
        room_id = self.helper.create_room_as(user, tok=tok)
        self.get_success(self.store.register_share(room_id, "21"))

        self.get_success(
            self.hs.get_storage_controllers().purge_events.purge_room(room_id)
        )

        self.assertIsNone(self.get_success(self.store.get_share_id(room_id)))


class NextcloudGroupSharesMetricTestCase(unittest.HomeserverTestCase):
    def default_config(self) -> dict:
        config = super().default_config()
        config["watcha"] = {
            "nextcloud_integration": True,
            "nextcloud_service_account_password": "secret",
            "nextcloud_url": "https://nextcloud.test",
        }
        return config

    def _value(self, kind: str) -> float | None:
        labels = {"server_name": self.hs.hostname, "kind": kind}
        for metric in nextcloud_group_shares_gauge.collect():
            for sample in metric.samples:
                if sample.labels == labels:
                    return sample.value
        return None

    def test_publishes_room_and_other_group_shares(self) -> None:
        manager = self.hs.get_common_usage_metrics_manager()
        counts = {"roomShares": 33, "roomGroups": 30, "otherShares": 1}
        with patch(
            "synapse.http.watcha_nextcloud_client.NextcloudClient.count_group_shares",
            new=AsyncMock(return_value=counts),
        ):
            self.get_success(manager._update_nextcloud_share_gauges())
        self.assertEqual(self._value("room"), 33)
        self.assertEqual(self._value("other"), 1)

    def test_keeps_quiet_when_the_connector_fails(self) -> None:
        nextcloud_group_shares_gauge.clear()
        manager = self.hs.get_common_usage_metrics_manager()
        with patch(
            "synapse.http.watcha_nextcloud_client.NextcloudClient.count_group_shares",
            new=AsyncMock(side_effect=Exception("404")),
        ):
            self.get_success(manager._update_nextcloud_share_gauges())
        self.assertIsNone(self._value("room"))


# +watcha
