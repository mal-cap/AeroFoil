import unittest
from unittest.mock import patch

import app.downloads.manager as manager
from app.downloads import torrent_client, usenet_client
try:  # keeps tests out of app/data; resolves under `discover -s tests` and dotted names
    import download_state_isolation  # noqa: F401
except ImportError:
    from tests import download_state_isolation  # noqa: F401


DOWNLOADS = {"torrent_client": {"type": "qbittorrent", "url": "http://client.invalid"}}


class MatchingTests(unittest.TestCase):
    INFO = {"protocol": "torrent", "hash": "aaa", "id": "aaa", "expected_name": "Example Title"}

    def test_known_id_does_not_match_a_different_release_by_partial_name(self):
        other = {"hash": "bbb", "name": "Example Title DLC Pack"}
        self.assertIsNone(manager._match_completed_item(self.INFO, [other]))

    def test_known_id_still_matches_the_same_release_under_a_new_id(self):
        renumbered = {"hash": "bbb", "name": "Example.Title"}
        self.assertIs(manager._match_completed_item(self.INFO, [renumbered]), renumbered)

    def test_entry_without_id_matches_by_partial_name(self):
        info = {"protocol": "torrent", "expected_name": "Example Release NSW-GRP"}
        item = {"hash": "bbb", "name": "Example Release NSW-GRP.nsp"}
        self.assertIs(manager._match_completed_item(info, [item]), item)


class QueueTrackingTests(unittest.TestCase):
    def setUp(self):
        self.state = {"running": False, "last_run": 0.0, "pending": {}, "completed": set(),
                      "completed_identities": set(), "duplicates": []}
        for patcher in (
            patch.object(manager, "_state", self.state),
            patch.object(manager, "_state_loaded", True),
            patch.object(manager, "_persist_downloads_state_locked"),
            patch.object(manager, "load_settings", return_value={"downloads": DOWNLOADS}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def poll(self, item):
        item = {"protocol": "torrent", "client_type": "qbittorrent", **item}
        snapshot = {"active_by_protocol": {"torrent": {"items": [item]}}, "completed_by_protocol": {}}
        manager._restore_pending_from_active(DOWNLOADS, snapshot=snapshot)

    def test_poll_during_the_client_call_does_not_leave_a_second_entry(self):
        def queue_download(*_args, **_kwargs):
            # The indexer title and the torrent name often differ, so only the ID links them.
            self.poll({"hash": "ABCDEF", "name": "example-title.nsw"})
            self.assertEqual(list(self.state["pending"]), ["restored:torrent:qbittorrent:abcdef"])
            return True, "accepted", "ABCDEF"

        with patch.object(manager, "queue_download", side_effect=queue_download):
            ok, _message = manager.queue_download_url("magnet:?xt=urn:btih:abcdef", expected_name="Example Title")

        self.assertTrue(ok)
        (key, info), = self.state["pending"].items()
        self.assertTrue(key.startswith("manual:"))
        self.assertEqual((info["hash"], info["expected_name"]), ("abcdef", "Example Title"))

    def test_poll_gives_the_client_id_to_an_entry_queued_without_one(self):
        update = {"title_id": "0100000000001000", "version": 65536}
        manager._track_pending("key", update, None, expected_name="Example Title", protocol="torrent",
                               client_type="qbittorrent")
        self.poll({"hash": "B2DB", "name": "Example Title Update NSW-GRP"})

        self.assertEqual(list(self.state["pending"]), ["key"])
        info = self.state["pending"]["key"]
        self.assertEqual((info["hash"], info["title_id"]), ("b2db", "0100000000001000"))

    def test_poll_does_not_reassign_an_entry_that_has_an_id(self):
        manager._track_pending("key", {"title_id": None, "version": None}, "aaa", expected_name="Example Title",
                               protocol="torrent", client_type="qbittorrent")
        self.poll({"hash": "bbb", "name": "Example Title DLC Pack"})
        self.assertEqual(self.state["pending"]["key"]["hash"], "aaa")
        self.assertIn("restored:torrent:qbittorrent:bbb", self.state["pending"])


class DownloadStationIdTests(unittest.TestCase):
    def test_created_task_does_not_report_an_invented_id(self):
        with patch.object(usenet_client, "_downloadstation_auth", return_value=(True, None, "sid")), \
                patch.object(usenet_client, "_downloadstation_task", return_value=(True, None, {})):
            torrent = torrent_client._add_downloadstation_torrent("http://nas.invalid", "u", "p", "magnet:?x", 1)
            nzb = usenet_client.add_downloadstation_nzb("http://nas.invalid", "u", "p", "http://indexer.invalid/1")
        self.assertEqual((torrent[0], torrent[2]), (True, None))
        self.assertEqual((nzb[0], nzb[2]), (True, None))


if __name__ == "__main__":
    unittest.main()
