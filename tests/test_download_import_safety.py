import os
import shutil
import unittest
import uuid
from unittest.mock import patch

import app.downloads.manager as manager
try:  # keeps tests out of app/data; resolves under `discover -s tests` and dotted names
    import download_state_isolation  # noqa: F401
except ImportError:
    from tests import download_state_isolation  # noqa: F401


REPO_TMP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".tmp")
SAVE_PATH = os.path.join("X:\\fixture-root", "downloads")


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
        for patcher in (
            patch("app.downloads.manager._state", state),
            patch("app.downloads.manager._state_loaded", True),
            patch("app.downloads.manager._persist_downloads_state_locked"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        return state


class SharedFolderTests(StateTestCase):
    def test_detects_save_path_and_configured_download_path(self):
        self.assertTrue(manager._is_shared_download_folder(SAVE_PATH, {"save_path": SAVE_PATH}))
        self.assertTrue(manager._is_shared_download_folder(SAVE_PATH + os.sep, client_cfg={"download_path": SAVE_PATH}))
        self.assertFalse(manager._is_shared_download_folder(os.path.join(SAVE_PATH, "Example Release"), {"save_path": SAVE_PATH}))
        self.assertFalse(manager._is_shared_download_folder("", {"save_path": ""}))

    def test_tracked_download_in_shared_folder_is_never_imported(self):
        info = {"protocol": "torrent", "hash": "abc", "id": "abc", "last_seen_path": SAVE_PATH}
        state = self.use_state({"key": dict(info)})
        bucket = {
            "items": [{"hash": "abc", "name": "Example Release", "path": SAVE_PATH, "save_path": SAVE_PATH}],
            "client_cfg": {},
            "matched_ids": set(),
        }

        with patch("app.downloads.manager._move_completed_with_reason") as move_mock:
            moved = manager._process_tracked_completed_item("key", dict(info), bucket)

        self.assertEqual(moved, [])
        move_mock.assert_not_called()
        live = state["pending"]["key"]
        self.assertEqual(live["state"], "stuck")
        self.assertIn("shared save folder", live["state_reason"])
        self.assertIsNone(live["last_seen_path"])

    def test_queue_delete_never_targets_the_shared_folder(self):
        info = {"protocol": "torrent", "hash": "abc", "id": "abc", "last_seen_path": SAVE_PATH}
        live = {"hash": "abc", "name": "Example Release", "path": SAVE_PATH, "save_path": SAVE_PATH}
        snapshot = {
            "active_by_protocol": {"torrent": {"items": [], "client_cfg": {}}},
            "completed_by_protocol": {"torrent": {"items": [live], "client_cfg": {}}},
            "errors_by_protocol": {},
        }
        with patch("app.downloads.manager._is_protocol_client_configured", return_value=True):
            context = manager._build_pending_delete_context(info, {}, snapshot)
        self.assertEqual(context["candidate_paths"], [])


class StateLockTests(StateTestCase):
    def test_imports_run_without_holding_the_state_lock(self):
        info = {"protocol": "torrent", "hash": "abc", "id": "abc", "expected_name": "Example Release"}
        state = self.use_state({"key": dict(info)})
        bucket = {
            "items": [{"hash": "abc", "name": "Example Release", "path": "X:\\fixture-root\\downloads\\Example Release"}],
            "client_cfg": {"remove_completed_torrents_on_finish": False},
            "matched_ids": set(),
        }
        lock_held = []

        def move(*_args, **_kwargs):
            lock_held.append(manager._state_lock.locked())
            return "X:\\fixture-root\\library\\example.nsp", None

        with patch("app.downloads.manager._move_completed_with_reason", side_effect=move), \
                patch("app.downloads.manager._resolve_completed_update_info", side_effect=lambda info, _item: info):
            moved = manager._process_tracked_completed_item("key", dict(info), bucket)

        self.assertEqual(lock_held, [False])
        self.assertEqual(moved, ["X:\\fixture-root\\library\\example.nsp"])
        self.assertNotIn("key", state["pending"])
        self.assertIn("key", state["completed"])

    def test_failure_is_written_back_to_the_live_entry(self):
        info = {"protocol": "torrent", "hash": "abc", "id": "abc"}
        state = self.use_state({"key": dict(info)})
        bucket = {"items": [{"hash": "abc", "name": "Example Release", "path": "p"}], "client_cfg": {}, "matched_ids": set()}

        with patch("app.downloads.manager._move_completed_with_reason", return_value=(None, "no importable files found")), \
                patch("app.downloads.manager._resolve_completed_update_info", side_effect=lambda info, _item: info):
            manager._process_tracked_completed_item("key", dict(info), bucket)

        self.assertEqual(state["pending"]["key"]["state"], "stuck")
        self.assertEqual(state["pending"]["key"]["import_attempts"], 1)


class UpdateCandidateTests(unittest.TestCase):
    def test_app_id_decides_eligibility(self):
        self.assertTrue(manager._may_be_update_file("Example Title [0100000000001800][v65536].nsp"))
        self.assertTrue(manager._may_be_update_file("grp-example_v65536.nsp"))
        self.assertFalse(manager._may_be_update_file("Example Title DLC [0100000000002001][v131072].nsp"))
        self.assertFalse(manager._may_be_update_file("Example Title [0100000000001000][v196608].nsp"))


@patch("app.downloads.manager._record_imported_file_content")
@patch("app.downloads.manager._record_local_content_index")
@patch("app.downloads.manager._detect_duplicate_reason_for_path", return_value=None)
@patch("app.downloads.manager._get_local_known_update_version", return_value=0)
@patch("app.downloads.manager._get_highest_owned_update_version", return_value=0)
class BundleImportTests(unittest.TestCase):
    FILES = {
        "Example Title [0100000000001000][v0].nsp": b"base",
        "Example Title [0100000000001800][v65536].nsp": b"update",
        "Example Title DLC [0100000000002001][v131072].nsp": b"dlc",
    }

    def setUp(self):
        self.root = os.path.join(REPO_TMP, f"import-safety-{uuid.uuid4().hex}")
        self.release = os.path.join(self.root, "downloads", "Example Bundle NSW-GRP")
        self.library = os.path.join(self.root, "library")
        os.makedirs(self.release)
        os.makedirs(self.library)
        self.addCleanup(shutil.rmtree, self.root, True)
        for name, data in self.FILES.items():
            with open(os.path.join(self.release, name), "wb") as handle:
                handle.write(data)

    def import_bundle(self, copy_files=False):
        update_info = {"title_id": "0100000000001000", "title_name": "Example Title", "version": 65536, "app_type": "UPDATE"}
        with patch("app.downloads.manager.get_libraries_path", return_value=[self.library]):
            return manager._move_completed_in_titledb_session(
                {"path": self.release, "name": "Example Bundle NSW-GRP"},
                update_info,
                copy_files=copy_files,
            )

    def library_files(self):
        found = []
        for root, _, files in os.walk(self.library):
            for name in files:
                with open(os.path.join(root, name), "rb") as handle:
                    found.append(handle.read())
        return sorted(found)

    def test_update_import_keeps_base_and_dlc(self, *_mocks):
        moved, reason = self.import_bundle()

        self.assertIsNone(reason)
        self.assertEqual(len(moved), 3)
        self.assertEqual(self.library_files(), [b"base", b"dlc", b"update"])
        self.assertFalse(os.path.exists(self.release))

    def test_dlc_with_higher_version_is_not_filed_as_the_update(self, *_mocks):
        moved, _reason = self.import_bundle()
        update_dir = os.path.join(self.library, "Example Title [0100000000001000]", "Updates")
        self.assertEqual(os.listdir(update_dir), ["v65536"])
        self.assertIn(os.path.join(update_dir, "v65536", "Example Title [0100000000001000] [UPDATE][v65536].nsp"), moved)

    def test_seeding_bundle_copies_everything_and_keeps_the_release(self, *_mocks):
        moved, reason = self.import_bundle(copy_files=True)

        self.assertIsNone(reason)
        self.assertEqual(len(moved), 3)
        self.assertEqual(sorted(os.listdir(self.release)), sorted(self.FILES))


if __name__ == "__main__":
    unittest.main()
