"""Safety checks for library organize/cleanup, startup, path matching, and save folders."""
import contextlib
import logging
import os
import shutil
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from flask import Flask

from app import library
from app.db import Apps, Files, Libraries, Titles, db
from app.file_watcher import Handler
from app.utils import is_path_within

from test_save_sync_types import load_save_routes


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
TITLE_ID = "0100000000001000"
UPDATE_ID = "0100000000001800"

BASE_SIG = (TITLE_ID, TITLE_ID, "BASE", 0)
UPDATE_SIG = (TITLE_ID, UPDATE_ID, "UPDATE", 65536)


def make_scratch(test, prefix):
    root = os.path.join(ROOT, ".tmp", f"{prefix}-{uuid.uuid4().hex[:8]}")
    os.makedirs(root)
    test.addCleanup(shutil.rmtree, root, True)
    return root


def touch(path, data=b"x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data)
    return path


class LibraryDbTestCase(unittest.TestCase):
    def setUp(self):
        self.root = make_scratch(self, "library-safety")
        self.library_root = os.path.join(self.root, "games")
        os.makedirs(self.library_root)
        self.app = Flask(__name__)
        self.app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///" + os.path.join(self.root, "test.db")
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()

        def cleanup():
            db.session.remove()
            db.engine.dispose()
            self.ctx.pop()

        self.addCleanup(cleanup)
        self.library = Libraries(path=self.library_root)
        self.title = Titles(title_id=TITLE_ID)
        db.session.add_all([self.library, self.title])
        db.session.commit()

    def add_file(self, path, apps, extension="nsp", create=True):
        if create:
            touch(path)
        entry = Files(
            library_id=self.library.id,
            filepath=path,
            filename=os.path.basename(path),
            extension=extension,
            size=1,
            identified=True,
        )
        db.session.add(entry)
        for app in apps:
            app.files.append(entry)
        db.session.commit()
        return entry

    def add_app(self, app_id, app_type, version):
        app = Apps(title_id=self.title.id, app_id=app_id, app_type=app_type,
                   app_version=str(version), owned=True)
        db.session.add(app)
        db.session.commit()
        return app


class OrganizeDuplicateTests(LibraryDbTestCase):
    # organize_* expunges the session, so tests hold plain ids, not ORM objects.
    def setUp(self):
        super().setUp()
        self.base_app_id = self.add_app(TITLE_ID, library.APP_TYPE_BASE, 0).id
        self.update_app_id = self.add_app(UPDATE_ID, library.APP_TYPE_UPD, 65536).id
        self.dest_dir = os.path.join(self.library_root, "Example Title")
        self.dest_path = os.path.join(self.dest_dir, "Example Title.nsp")
        self.source_path = os.path.join(self.library_root, "incoming", "Example Release NSW-GRP.nsp")
        self.dest_entry_id = self.add_file(self.dest_path, [db.session.get(Apps, self.base_app_id)]).id

    def add_source(self, app_ids):
        apps = [db.session.get(Apps, app_id) for app_id in app_ids]
        return self.add_file(self.source_path, apps).id

    def app_file_ids(self, app_id):
        db.session.expire_all()
        return [f.id for f in db.session.get(Apps, app_id).files]

    def run_organize(self, func, signatures, **kwargs):
        def signature(path):
            return signatures.get(os.path.normpath(path))

        with patch.object(library.titles_lib, "titledb_session", contextlib.nullcontext), \
                patch.object(library.titles_lib, "get_game_info", return_value={"name": "Example Title"}), \
                patch.object(library, "_get_active_template", return_value=None), \
                patch.object(library, "_build_destination", return_value=(self.dest_dir, "Example Title.nsp")), \
                patch.object(library, "_get_file_signature", side_effect=signature):
            if func is library.organize_files:
                return func([self.source_path], **kwargs)
            return func(**kwargs)

    def check_dry_run_changes_nothing(self, func):
        source_id = self.add_source([self.base_app_id])
        signatures = {self.source_path: {BASE_SIG}, self.dest_path: {BASE_SIG}}
        results = self.run_organize(func, signatures, dry_run=True)
        self.assertTrue(os.path.exists(self.source_path))
        self.assertIn(source_id, self.app_file_ids(self.base_app_id))
        self.assertIsNotNone(db.session.get(Files, source_id))
        self.assertTrue(any("Plan delete duplicate" in d for d in results["details"]))
        self.assertFalse(results.get("mutated", False))

    def test_dry_run_duplicate_changes_nothing_organize_library(self):
        self.check_dry_run_changes_nothing(library.organize_library)

    def test_dry_run_duplicate_changes_nothing_organize_files(self):
        self.check_dry_run_changes_nothing(library.organize_files)

    def test_real_run_full_duplicate_still_removed(self):
        source_id = self.add_source([self.base_app_id])
        signatures = {self.source_path: {BASE_SIG}, self.dest_path: {BASE_SIG}}
        self.run_organize(library.organize_library, signatures)
        self.assertFalse(os.path.exists(self.source_path))
        self.assertEqual(self.app_file_ids(self.base_app_id), [self.dest_entry_id])
        self.assertIsNone(db.session.get(Files, source_id))
        self.assertTrue(os.path.exists(self.dest_path))

    def check_bundle_kept(self, func):
        source_id = self.add_source([self.base_app_id, self.update_app_id])
        signatures = {self.source_path: {BASE_SIG, UPDATE_SIG}, self.dest_path: {BASE_SIG}}
        self.run_organize(func, signatures)

        self.assertEqual(self.app_file_ids(self.update_app_id), [source_id])
        moved = db.session.get(Files, source_id)
        self.assertIsNotNone(moved)
        self.assertTrue(os.path.exists(moved.filepath))
        self.assertNotEqual(os.path.normpath(moved.filepath), os.path.normpath(self.dest_path))
        self.assertTrue(os.path.exists(self.dest_path))

    def test_bundle_kept_when_destination_has_only_base_organize_library(self):
        self.check_bundle_kept(library.organize_library)

    def test_bundle_kept_when_destination_has_only_base_organize_files(self):
        self.check_bundle_kept(library.organize_files)

    def test_signature_subset_rule(self):
        self.assertTrue(library._is_signature_duplicate({BASE_SIG}, {BASE_SIG, UPDATE_SIG}))
        self.assertFalse(library._is_signature_duplicate({BASE_SIG, UPDATE_SIG}, {BASE_SIG}))
        self.assertFalse(library._is_signature_duplicate(None, {BASE_SIG}))


class InitLibrariesTests(LibraryDbTestCase):
    def test_missing_library_path_is_skipped_not_removed(self):
        missing = os.path.join(self.root, "not-mounted")
        missing_lib = Libraries(path=missing)
        db.session.add(missing_lib)
        db.session.commit()
        base_app = self.add_app(TITLE_ID, library.APP_TYPE_BASE, 0)
        entry = Files(library_id=missing_lib.id, filepath=os.path.join(missing, "Example Title.nsp"),
                      filename="Example Title.nsp", identified=True)
        db.session.add(entry)
        base_app.files.append(entry)
        db.session.commit()

        watcher = MagicMock()
        with patch.object(library, "remove_library_complete") as remove_mock, \
                patch("app.settings.delete_library_path_from_settings") as settings_mock, \
                self.assertLogs("main", level=logging.WARNING):
            library.init_libraries(self.app, watcher, [self.library_root, missing])

        remove_mock.assert_not_called()
        settings_mock.assert_not_called()
        watcher.add_directory.assert_called_once_with(self.library_root)
        db.session.expire_all()
        self.assertIsNotNone(Libraries.query.filter_by(path=missing).first())
        self.assertIsNotNone(db.session.get(Files, entry.id))


class DeleteKeeperOnDiskTests(LibraryDbTestCase):
    def test_duplicates_keep_the_copy_that_exists(self):
        app = self.add_app(TITLE_ID, library.APP_TYPE_BASE, 0)
        stale_id = self.add_file(os.path.join(self.library_root, "Example Title.nsz"), [app],
                                 extension="nsz", create=False).id
        real_path = os.path.join(self.library_root, "Example Title.nsp")
        self.add_file(real_path, [app])

        results = library.delete_duplicates()

        self.assertTrue(os.path.exists(real_path))
        db.session.expire_all()
        self.assertIsNotNone(Files.query.filter_by(filepath=real_path).first())
        # The stale row is the one cleaned up.
        self.assertIsNone(db.session.get(Files, stale_id))
        self.assertEqual(results["deleted"], 1)

    def test_duplicates_skip_group_when_nothing_on_disk(self):
        app = self.add_app(TITLE_ID, library.APP_TYPE_BASE, 0)
        self.add_file(os.path.join(self.library_root, "Example Title.nsz"), [app], extension="nsz", create=False)
        self.add_file(os.path.join(self.library_root, "Example Title.nsp"), [app], create=False)

        results = library.delete_duplicates()

        self.assertEqual(results["deleted"], 0)
        self.assertEqual(Files.query.count(), 2)

    def test_older_updates_keep_newest_on_disk(self):
        on_disk = self.add_app(UPDATE_ID, library.APP_TYPE_UPD, 65536)
        stale = self.add_app(UPDATE_ID, library.APP_TYPE_UPD, 131072)
        real_path = os.path.join(self.library_root, "Example Title [v65536].nsp")
        self.add_file(real_path, [on_disk])
        self.add_file(os.path.join(self.library_root, "Example Title [v131072].nsp"), [stale], create=False)

        with patch.object(library, "_delete_target_apps", wraps=library._delete_target_apps) as delete_mock:
            library.delete_older_updates()

        delete_mock.assert_not_called()
        self.assertTrue(os.path.exists(real_path))

    def test_older_updates_skip_title_when_nothing_on_disk(self):
        first = self.add_app(UPDATE_ID, library.APP_TYPE_UPD, 65536)
        second = self.add_app(UPDATE_ID, library.APP_TYPE_UPD, 131072)
        self.add_file(os.path.join(self.library_root, "Example Title [v65536].nsp"), [first], create=False)
        self.add_file(os.path.join(self.library_root, "Example Title [v131072].nsp"), [second], create=False)

        with patch.object(library, "_delete_target_apps") as delete_mock:
            library.delete_older_updates()

        delete_mock.assert_not_called()

    def test_older_updates_still_delete_real_older_copy(self):
        older = self.add_app(UPDATE_ID, library.APP_TYPE_UPD, 65536)
        newer = self.add_app(UPDATE_ID, library.APP_TYPE_UPD, 131072)
        older_path = os.path.join(self.library_root, "Example Title [v65536].nsp")
        newer_path = os.path.join(self.library_root, "Example Title [v131072].nsp")
        self.add_file(older_path, [older])
        self.add_file(newer_path, [newer])

        results = library.delete_older_updates()

        self.assertEqual(results["deleted"], 1)
        self.assertFalse(os.path.exists(older_path))
        self.assertTrue(os.path.exists(newer_path))


class PathBoundaryTests(unittest.TestCase):
    def test_is_path_within_respects_boundaries(self):
        root = os.path.join(ROOT, ".tmp", "fixture-root", "games")
        self.assertTrue(is_path_within(root, root))
        self.assertTrue(is_path_within(os.path.join(root, "Example Title.nsp"), root))
        self.assertTrue(is_path_within(os.path.join(root, "sub", "a.nsp"), root + os.sep))
        self.assertFalse(is_path_within(root + "2", root))
        self.assertFalse(is_path_within(os.path.join(root + "2", "Example Title.nsp"), root))
        self.assertFalse(is_path_within("", root))

    def test_watcher_attributes_event_to_correct_library(self):
        base = os.path.join(ROOT, ".tmp", "fixture-root")
        games = os.path.join(base, "games")
        games2 = os.path.join(base, "games2")
        handler = Handler(lambda events: None)
        handler.add_directory(games)
        handler.add_directory(games2)
        event = SimpleNamespace(src_path=os.path.join(games2, "Example Title.nsp"))
        with patch.object(handler, "collect_event") as collect_mock:
            handler.on_any_event(event)
        collect_mock.assert_called_once_with(event, games2)


class SaveSyncFolderTests(unittest.TestCase):
    def setUp(self):
        self.root = make_scratch(self, "save-folders")
        self.ns = load_save_routes()
        self.ns["SAVE_SYNC_DIR"] = self.root
        self.users = []
        self.ns["User"] = SimpleNamespace(query=SimpleNamespace(all=lambda: list(self.users)))

    def add_user(self, name, user_id):
        user = SimpleNamespace(user=name, id=user_id)
        self.users.append(user)
        return user

    def test_similar_usernames_get_separate_folders(self):
        first = self.add_user("Bob Smith", 1)
        second = self.add_user("Bob_Smith", 2)
        self.assertNotEqual(self.ns["_save_sync_user_dir"](first), self.ns["_save_sync_user_dir"](second))

    def test_empty_name_does_not_collide_with_numeric_name(self):
        unnamed = self.add_user("", 5)
        numeric = self.add_user("5", 6)
        self.assertNotEqual(self.ns["_save_sync_user_dir"](unnamed), self.ns["_save_sync_user_dir"](numeric))

    def test_unique_legacy_folder_is_migrated(self):
        user = self.add_user("Example User", 3)
        touch(os.path.join(self.root, "Example_User", TITLE_ID, "save.zip"))
        user_dir = self.ns["_save_sync_user_dir"](user)
        self.assertTrue(os.path.exists(os.path.join(user_dir, TITLE_ID, "save.zip")))
        self.assertFalse(os.path.exists(os.path.join(self.root, "Example_User")))

    def test_ambiguous_legacy_folder_is_left_untouched(self):
        first = self.add_user("Bob Smith", 1)
        self.add_user("Bob_Smith", 2)
        legacy_file = touch(os.path.join(self.root, "Bob_Smith", TITLE_ID, "save.zip"))
        with self.assertLogs(level=logging.WARNING):
            user_dir = self.ns["_save_sync_user_dir"](first)
        self.assertTrue(os.path.exists(legacy_file))
        self.assertFalse(os.path.exists(user_dir))

    def test_ambiguous_id_fallback_legacy_folder_is_left_untouched(self):
        unnamed = self.add_user("", 5)
        self.add_user("5", 6)
        legacy_file = touch(os.path.join(self.root, "5", TITLE_ID, "save.zip"))
        with self.assertLogs(level=logging.WARNING):
            self.ns["_save_sync_user_dir"](unnamed)
        self.assertTrue(os.path.exists(legacy_file))


if __name__ == "__main__":
    unittest.main()
