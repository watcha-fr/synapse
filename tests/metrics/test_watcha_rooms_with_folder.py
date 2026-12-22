# watcha+
from twisted.internet.testing import MemoryReactor

from synapse.server import HomeServer
from synapse.util.clock import Clock

from tests import unittest


class RoomsWithFolderMetricTestCase(unittest.HomeserverTestCase):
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


# +watcha
