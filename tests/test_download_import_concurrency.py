import threading
import unittest
from unittest.mock import patch

import app.downloads.manager as manager
try:  # keeps tests out of app/data; resolves under `discover -s tests` and dotted names
    import download_state_isolation  # noqa: F401
except ImportError:
    from tests import download_state_isolation  # noqa: F401


WAIT = 10
IMPORTED = "X:\\fixture-root\\library\\example.nsp"


def usenet_item(item_id):
    return {
        "id": item_id, "name": f"Example Release {item_id}", "protocol": "usenet", "client_type": "sabnzbd",
        "path": f"X:\\fixture-root\\downloads\\Example Release {item_id}", "status": "completed",
    }


def entry(item_id):
    item = usenet_item(item_id)
    return {"title_id": None, "version": None, "id": item_id, "hash": item_id, "expected_name": item["name"],
            "protocol": "usenet", "client_type": "sabnzbd", "state": "queued", "release_id": f"guid-{item_id}"}


class ConcurrentImportTests(unittest.TestCase):
    """Changes the queue while an import is paused halfway through its file transfer."""

    def setUp(self):
        self.pending = {}
        self.state = {"running": False, "last_run": 0.0, "pending": self.pending, "completed": set(),
                      "completed_identities": set(), "duplicates": [], "importing": None}
        self.items = []
        self.result = (IMPORTED, None)
        self.moves = []
        self.transferring = threading.Event()
        self.finish = threading.Event()
        self.addCleanup(self.finish.set)
        snapshot = {"active_by_protocol": {}, "completed_by_protocol": {}, "errors_by_protocol": {}}
        for target, options in (
            ("_state", {"new": self.state}),
            ("_state_loaded", {"new": True}),
            ("_persist_downloads_state_locked", {}),
            ("load_settings", {"return_value": {"downloads": {}}}),
            ("_get_completed_poll_targets", {"return_value": [("usenet", {"type": "sabnzbd"})]}),
            ("_get_download_activity_snapshot", {"return_value": snapshot}),
            ("list_active_downloads", {"return_value": []}),
            ("list_history_downloads", {"return_value": []}),
            ("list_completed_downloads", {"side_effect": lambda *_args: list(self.items)}),
            ("remove_completed_download", {"return_value": (True, "")}),
            ("enqueue_organize_paths", {}),
            ("_infer_update_info_from_completed_item", {"return_value": None}),
            ("_looks_like_update_download", {"return_value": False}),
            ("_move_completed_with_reason", {"side_effect": self.transfer}),
        ):
            patcher = patch.object(manager, target, **options)
            patcher.start()
            self.addCleanup(patcher.stop)

    def transfer(self, item, *_args, **_kwargs):
        self.moves.append(item["id"])
        self.transferring.set()
        self.assertTrue(self.finish.wait(WAIT))
        return self.result

    def start_check(self):
        worker = threading.Thread(target=manager._check_completed, args=({},), daemon=True)
        worker.start()
        self.assertTrue(self.transferring.wait(WAIT))
        # Every test below changes the queue here, so the import must not hold the lock.
        self.assertTrue(manager._state_lock.acquire(timeout=1), "the import holds the state lock")
        manager._state_lock.release()
        return worker

    def finish_check(self, worker):
        self.finish.set()
        worker.join(WAIT)
        self.assertFalse(worker.is_alive())

    def test_queue_page_and_new_requests_work_during_an_import(self):
        self.items = [usenet_item("a")]
        self.pending["a"] = entry("a")
        worker = self.start_check()

        self.assertEqual(len(manager.get_downloads_state()["pending"]), 1)
        manager._track_pending("b", {"title_id": None, "version": None}, "b", protocol="usenet")
        self.finish_check(worker)

        self.assertEqual(list(self.pending), ["b"])
        self.assertEqual(self.state["completed"], {"a"})

    def test_second_check_is_refused_and_does_not_import_twice(self):
        self.items = [usenet_item("a")]
        self.pending["a"] = entry("a")
        worker = self.start_check()

        ok, message = manager.check_completed_downloads(force=True)
        self.assertFalse(ok)
        self.assertIn("already being checked", message)
        self.finish_check(worker)

        self.assertEqual(self.moves, ["a"])
        self.assertTrue(manager._check_completed({}))

    def test_entry_cannot_be_deleted_while_it_is_imported(self):
        self.items = [usenet_item("a")]
        self.pending["a"] = entry("a")
        self.result = (None, "disk full")
        worker = self.start_check()

        with patch.object(manager, "_delete_download_payload", return_value=(True, None)) as delete_mock:
            ok, message = manager.remove_pending_download("a")
            self.assertFalse(ok)
            self.assertIn("being imported", message)
            delete_mock.assert_not_called()

            self.finish_check(worker)
            self.assertEqual(self.pending["a"]["state"], "stuck")
            self.assertTrue(manager.remove_pending_download("a")[0])
        self.assertEqual(self.pending, {})

    def test_entry_deleted_before_its_turn_is_not_imported(self):
        self.items = [usenet_item("a"), usenet_item("b")]
        self.pending.update(a=entry("a"), b=entry("b"))
        worker = self.start_check()

        with patch.object(manager, "_delete_download_payload", return_value=(True, None)):
            self.assertTrue(manager.remove_pending_download("b")[0])
        self.finish_check(worker)

        # Neither as the tracked entry it was, nor as an untracked download.
        self.assertEqual(self.moves, ["a"])
        self.assertEqual(self.pending, {})

    def test_failed_import_does_not_restore_an_entry_that_was_dropped(self):
        self.items = [usenet_item("a")]
        self.pending["a"] = entry("a")
        self.result = (None, "disk full")
        worker = self.start_check()

        with manager._state_lock:
            del self.pending["a"]  # as reconciliation does when the client loses the job
        self.finish_check(worker)
        self.assertEqual(self.pending, {})

    def test_import_result_does_not_touch_an_entry_queued_again_under_the_same_key(self):
        for result in ((None, "disk full"), (IMPORTED, None), (None, "duplicate update: known")):
            with self.subTest(result=result):
                self.items = [usenet_item("a")]
                self.pending["key"] = entry("a")
                self.state["completed_identities"].clear()
                self.result = result
                self.transferring.clear()
                self.finish.clear()
                worker = self.start_check()

                manager._track_pending("key", {"title_id": None, "version": None}, "b", protocol="usenet",
                                       release_id="guid-b")
                self.finish_check(worker)
                self.assertEqual(self.pending["key"]["id"], "b")
                self.assertEqual(self.pending["key"]["state"], "queued")

    def test_item_that_a_poll_starts_tracking_is_left_for_the_next_check(self):
        self.items = [usenet_item("a"), usenet_item("late")]
        self.pending["a"] = entry("a")
        worker = self.start_check()

        with manager._state_lock:
            self.pending["restored:usenet:sabnzbd:late"] = entry("late")
        self.finish_check(worker)
        self.assertEqual(self.moves, ["a"])

        self.assertTrue(manager._check_completed({}))
        self.assertEqual(self.moves, ["a", "late"])
        self.assertEqual(self.pending, {})


if __name__ == "__main__":
    unittest.main()
