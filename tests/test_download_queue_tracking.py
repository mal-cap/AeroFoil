import threading
import unittest
from unittest.mock import patch

import app.downloads.manager as manager
try:  # keeps tests out of app/data; resolves under `discover -s tests` and dotted names
    import download_state_isolation  # noqa: F401
except ImportError:
    from tests import download_state_isolation  # noqa: F401


def empty_state(pending=None):
    return {
        "running": False,
        "last_run": 0.0,
        "checking": False,
        "last_check": 0.0,
        "pending": dict(pending or {}),
        "completed": set(),
        "completed_identities": set(),
        "duplicates": [],
    }


class StateTestCase(unittest.TestCase):
    def use_state(self, pending=None):
        state = empty_state(pending)
        for target, value in (
            ("app.downloads.manager._state", state),
            ("app.downloads.manager._state_loaded", True),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        persist = patch("app.downloads.manager._persist_downloads_state_locked")
        persist.start()
        self.addCleanup(persist.stop)
        return state


class MatchingTests(unittest.TestCase):
    def test_known_id_never_falls_back_to_name(self):
        info = {"protocol": "torrent", "hash": "aaa", "id": "aaa", "expected_name": "Example Title"}
        other = {"hash": "bbb", "name": "Example Title DLC Pack"}
        self.assertIsNone(manager._match_completed_item(info, [other]))

    def test_entry_without_id_still_matches_by_name(self):
        info = {"protocol": "torrent", "expected_name": "Example Release NSW-GRP"}
        item = {"hash": "bbb", "name": "Example Release NSW-GRP"}
        self.assertIs(manager._match_completed_item(info, [item]), item)


@patch("app.downloads.manager._is_protocol_client_configured", return_value=True)
@patch("app.downloads.manager.load_settings", return_value={"downloads": {"torrent_client": {"type": "qbittorrent"}}})
class QueueTrackingTests(StateTestCase):
    def test_entry_exists_while_client_call_is_in_flight_and_gets_the_id(self, *_mocks):
        state = self.use_state()
        seen_during_call = []

        def queue_download(*_args, **_kwargs):
            seen_during_call.append(list(state["pending"]))
            return True, "accepted", "ABCDEF"

        with patch("app.downloads.manager.queue_download", side_effect=queue_download):
            ok, _message = manager.queue_download_url("magnet:?xt=urn:btih:abcdef", expected_name="Example Release NSW-GRP")

        self.assertTrue(ok)
        self.assertEqual(len(seen_during_call[0]), 1)
        (info,) = state["pending"].values()
        self.assertEqual(info["hash"], "abcdef")
        self.assertEqual(info["expected_name"], "Example Release NSW-GRP")

    def test_failed_queue_removes_the_entry(self, *_mocks):
        state = self.use_state()
        with patch("app.downloads.manager.queue_download", return_value=(False, "rejected", None)):
            ok, message = manager.queue_download_url("magnet:?xt=urn:btih:abcdef", expected_name="Example")
        self.assertFalse(ok)
        self.assertEqual(message, "rejected")
        self.assertEqual(state["pending"], {})

    def test_queues_in_the_same_second_get_separate_entries(self, *_mocks):
        state = self.use_state()
        with patch("app.downloads.manager.queue_download", side_effect=[(True, "", "aaa"), (True, "", "bbb")]), \
                patch("app.downloads.manager.time.time", return_value=1000.0):
            manager.queue_download_url("magnet:?xt=urn:btih:aaa", expected_name="Example One")
            manager.queue_download_url("magnet:?xt=urn:btih:bbb", expected_name="Example Two")
        self.assertEqual(sorted(info["hash"] for info in state["pending"].values()), ["aaa", "bbb"])


class RestoreAdoptionTests(StateTestCase):
    def test_restore_adopts_client_item_into_entry_missing_its_id(self):
        state = self.use_state({
            "manual:1:abc": {
                "title_id": "0100000000001000",
                "version": 65536,
                "protocol": "torrent",
                "client_type": "qbittorrent",
                "expected_name": "Example Title Update v1.1.0 NSW-GRP",
                "id": None,
                "hash": None,
            },
        })
        item = {
            "hash": "B2DB",
            "name": "Example Title Update v1.1.0 NSW-GRP",
            "protocol": "torrent",
            "client_type": "qbittorrent",
        }
        snapshot = {"active_by_protocol": {"torrent": {"items": [item]}}, "completed_by_protocol": {}}

        with patch("app.downloads.manager._get_completed_poll_targets", return_value=[("torrent", {})]):
            manager._restore_pending_from_active({}, snapshot=snapshot)

        self.assertEqual(list(state["pending"]), ["manual:1:abc"])
        info = state["pending"]["manual:1:abc"]
        self.assertEqual(info["hash"], "b2db")
        self.assertEqual(info["title_id"], "0100000000001000")


class CompletionCheckStatusTests(StateTestCase):
    def test_check_records_time_and_clears_flag(self):
        state = self.use_state()
        observed = []
        with patch("app.downloads.manager._check_completed_pass", side_effect=lambda *a, **k: observed.append(state["checking"])), \
                patch("app.downloads.manager.time.time", return_value=1234.0):
            self.assertTrue(manager._check_completed({}))
        self.assertEqual(observed, [True])
        self.assertFalse(state["checking"])
        self.assertEqual(state["last_check"], 1234.0)

    def test_overlapping_check_is_refused(self):
        self.use_state()
        entered = threading.Event()
        release = threading.Event()

        def slow_pass(*_args, **_kwargs):
            entered.set()
            release.wait(5)

        with patch("app.downloads.manager._check_completed_pass", side_effect=slow_pass):
            worker = threading.Thread(target=manager._check_completed, args=({},))
            worker.start()
            entered.wait(5)
            self.assertFalse(manager._check_completed({}))
            release.set()
            worker.join(5)

    def test_last_check_survives_restart(self):
        state = self.use_state()
        state["last_check"] = 99.0
        self.assertEqual(manager._serialize_downloads_state_locked()["last_check"], 99.0)


if __name__ == "__main__":
    unittest.main()
