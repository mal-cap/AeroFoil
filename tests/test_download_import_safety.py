import os
import shutil
import unittest
import uuid
from contextlib import nullcontext
from unittest.mock import Mock, patch

import app.downloads.manager as manager
from app.downloads import torrent_client
try:  # keeps tests out of app/data; resolves under `discover -s tests` and dotted names
    import download_state_isolation  # noqa: F401
except ImportError:
    from tests import download_state_isolation  # noqa: F401


REPO_TMP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".tmp")
BASE_ID = "0100000000001000"
UPDATE_ID = "0100000000001800"
DLC_ID = "0100000000002001"
BASE = f"Example Title [{BASE_ID}][v0].nsp"
UPDATE = f"Example Title [{UPDATE_ID}][v65536].nsp"
DLC = f"Example Title DLC [{DLC_ID}][v131072].nsp"
CONTENTS = {
    BASE: {"title_id": BASE_ID, "app_id": BASE_ID, "type": "BASE", "version": 0},
    UPDATE: {"title_id": BASE_ID, "app_id": UPDATE_ID, "type": "UPDATE", "version": 65536},
    DLC: {"title_id": BASE_ID, "app_id": DLC_ID, "type": "DLC", "version": 131072},
}


def identify(path):
    content = CONTENTS.get(os.path.basename(path))
    return None, bool(content), [content] if content else [], ""


class ImportSafetyTestCase(unittest.TestCase):
    def setUp(self):
        self.root = os.path.join(REPO_TMP, f"import-safety-{uuid.uuid4().hex}")
        self.downloads = os.path.join(self.root, "downloads")
        self.library = os.path.join(self.root, "library")
        os.makedirs(self.downloads)
        os.makedirs(self.library)
        self.addCleanup(shutil.rmtree, self.root, True)
        self.owned = []
        for target, options in (
            ("get_libraries_path", {"return_value": [self.library]}),
            ("get_all_title_apps", {"side_effect": lambda _title_id: self.owned}),
            ("_get_local_known_update_version", {"return_value": 0}),
            ("_record_local_content_index", {}),
        ):
            self.enterContext(patch.object(manager, target, **options))
        self.enterContext(patch.object(manager.titles_lib, "titledb_session", return_value=nullcontext()))
        self.enterContext(patch.object(manager.titles_lib, "identify_file", side_effect=identify))

    def write(self, *parts):
        path = os.path.join(self.downloads, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(parts[-1].encode())
        return path

    def imported(self):
        """The original names of the files that reached the library."""
        found = []
        for root, _, names in os.walk(self.library):
            for name in names:
                with open(os.path.join(root, name), "rb") as handle:
                    found.append(handle.read().decode())
        return sorted(found)


class SharedSaveFolderTests(ImportSafetyTestCase):
    def completed_item(self, content_path):
        session = Mock()
        session.get.return_value = Mock(status_code=200, json=lambda: [{
            "hash": "abc", "name": "Example Release", "progress": 1, "tags": "aerofoil",
            "content_path": content_path, "save_path": self.downloads,
        }])
        with patch.object(torrent_client, "_new_client_session", return_value=session), \
                patch.object(torrent_client, "_login_qbittorrent", return_value=True):
            item, = torrent_client._list_completed_qbittorrent("http://client.invalid", "u", "p", "", "", 1)
        return {**item, "protocol": "torrent", "client_type": "qbittorrent"}

    def test_torrent_without_its_own_folder_is_not_imported(self):
        other = self.write("Other Download", BASE)
        moved, reason = manager._move_completed_with_reason(self.completed_item(self.downloads + os.sep))

        self.assertIsNone(moved)
        self.assertIn("shared save folder", reason)
        self.assertTrue(os.path.exists(other))
        self.assertEqual(self.imported(), [])

    def test_torrent_with_its_own_folder_is_imported(self):
        path = self.write("Example Release", BASE)
        _moved, reason = manager._move_completed_with_reason(self.completed_item(os.path.dirname(path)))
        self.assertIsNone(reason)
        self.assertEqual(self.imported(), [BASE])

    def test_deleting_the_entry_does_not_delete_the_shared_folder(self):
        item = self.completed_item(self.downloads)
        # An earlier version may have remembered the shared folder as the entry's path.
        info = {"protocol": "torrent", "id": "abc", "last_seen_path": self.downloads}
        snapshot = {"completed_by_protocol": {"torrent": {"items": [item], "client_cfg": {}}}}

        context = manager._build_pending_delete_context(info, {}, snapshot)
        self.assertEqual(context["candidate_paths"], [])
        manager._update_pending_live_metadata(info, item=item)
        self.assertIsNone(info["last_seen_path"])


class DuplicateDeletionTests(ImportSafetyTestCase):
    def delete(self, path, completed_item):
        state = {"duplicates": [{"id": "dup", "path": path}]}
        snapshot = {
            "active_by_protocol": {"torrent": {"items": []}},
            "completed_by_protocol": {"torrent": {"items": [completed_item]}},
        }
        with patch.object(manager, "_state", state), \
                patch.object(manager, "_state_loaded", True), \
                patch.object(manager, "_persist_downloads_state_locked"), \
                patch.object(manager, "load_settings", return_value={}), \
                patch.object(manager, "_get_download_activity_snapshot", return_value=snapshot):
            return manager.remove_duplicate_download("dup")

    def test_seeding_duplicate_is_kept(self):
        path = self.write("Example Release", BASE)
        ok, message = self.delete(os.path.dirname(path), {"name": "Example Release"})
        self.assertFalse(ok)
        self.assertIn("seeding", message)
        self.assertTrue(os.path.exists(path))

    def test_folder_holding_another_download_is_kept(self):
        path = self.write("Other Download", BASE)
        ok, _message = self.delete(self.downloads, {"name": "Other Name", "path": os.path.dirname(path)})
        self.assertFalse(ok)
        self.assertTrue(os.path.exists(path))

    def test_duplicate_the_client_no_longer_has_is_deleted(self):
        path = self.write("Example Release", BASE)
        ok, _message = self.delete(os.path.dirname(path), {"name": "Other", "path": self.library})
        self.assertTrue(ok)
        self.assertFalse(os.path.exists(path))


class BundleImportTests(ImportSafetyTestCase):
    def import_bundle(self, *names, version=65536, **options):
        for name in names:
            self.write("Example Bundle", name)
        update_info = {"title_id": BASE_ID, "title_name": "Example Title", "version": version}
        item = {"path": os.path.join(self.downloads, "Example Bundle"), "name": "Example Bundle"}
        return manager._move_completed_with_reason(item, update_info, **options)

    def test_files_beside_the_update_are_imported_with_it(self):
        moved, reason = self.import_bundle(BASE, UPDATE, DLC)

        self.assertIsNone(reason)
        self.assertEqual(self.imported(), sorted([BASE, UPDATE, DLC]))
        # The DLC has the higher version, but it must not be filed as the update.
        with open(moved[0], "rb") as handle:
            self.assertEqual(handle.read().decode(), UPDATE)
        self.assertEqual(len(moved), 3)
        self.assertEqual(os.listdir(self.downloads), [])

    def test_seeding_bundle_is_copied_whole(self):
        _moved, reason = self.import_bundle(BASE, UPDATE, DLC, copy_files=True)
        self.assertIsNone(reason)
        self.assertEqual(self.imported(), sorted([BASE, UPDATE, DLC]))
        self.assertEqual(len(os.listdir(os.path.join(self.downloads, "Example Bundle"))), 3)

    def test_owned_content_and_superseded_updates_are_not_imported_again(self):
        newer = f"Example Title [{UPDATE_ID}][v196608].nsp"
        self.owned = [
            {"app_id": BASE_ID, "app_type": "BASE", "app_version": "0", "owned": True},
            {"app_id": DLC_ID, "app_type": "DLC", "app_version": "131072", "owned": False},
        ]
        _moved, reason = self.import_bundle(BASE, UPDATE, DLC, newer, version=196608)
        self.assertIsNone(reason)
        self.assertEqual(self.imported(), sorted([DLC, newer]))

    def test_failed_copy_leaves_nothing_in_the_library(self):
        copy = shutil.copy2

        def disk_full_at_update(source, destination):
            copy(source, destination)
            if os.path.basename(source) == UPDATE:
                raise OSError("disk full")

        with patch.object(manager.shutil, "copy2", side_effect=disk_full_at_update):
            moved, reason = self.import_bundle(BASE, UPDATE, DLC, copy_files=True)
        self.assertEqual((moved, reason), (None, "disk full"))
        self.assertEqual(self.imported(), [])
        self.assertEqual(len(os.listdir(os.path.join(self.downloads, "Example Bundle"))), 3)

    def test_failed_transfer_keeps_the_bundle_for_a_retry(self):
        with patch.object(manager, "_import_download_file", side_effect=OSError("disk full")):
            moved, reason = self.import_bundle(BASE, UPDATE, DLC)
        self.assertEqual((moved, reason), (None, "disk full"))
        self.assertEqual(len(os.listdir(os.path.join(self.downloads, "Example Bundle"))), 3)

    def test_update_named_without_an_app_id_is_still_the_update(self):
        candidate = self.write("scene", "grp-example_v65536.nsp")
        self.assertEqual(manager._select_completed_update_candidate(os.path.dirname(candidate)), (candidate, 65536))


if __name__ == "__main__":
    unittest.main()
