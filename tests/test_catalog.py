"""Isolated metadata/index tests. Fixtures are text bytes, never real media."""
import json
import contextlib
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
import uuid

from app import archive, catalog


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mediasquirrel-catalog-test-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.root = self.base / "source"
        self.root.mkdir()
        self.database = self.base / "isolated.db"
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            connection.executescript(catalog.SCHEMA)
            connection.execute("ALTER TABLE media_entries ADD COLUMN superseded_by TEXT")
            connection.executescript(catalog.LIVE_COMPANION_SCHEMA)
            connection.commit()
        self.root_record = catalog.register_root(str(self.root), database=self.database)
        self.root_id = self.root_record["id"]

    def fixture(self, name="26-10-09", author="Example", item="Ab123", text="example text"):
        folder = self.root / author / name
        (folder / "photo").mkdir(parents=True)
        (folder / "photo" / "img01.jpg").write_bytes(b"intentionally-not-decodable-jpeg")
        (folder / "context.md").write_text(
            f"- **原文链接**: https://weibo.com/42/{item}\n- **发布时间**: 26-10-09 14:30\n"
            f"## 页面文本\n```\n{text}\n```\n", encoding="utf-8")
        return folder

    def scan(self, **kwargs):
        return catalog.scan_root(self.root_id, database=self.database, **kwargs)

    def entries(self, **kwargs):
        return catalog.list_entries(root_id=self.root_id, database=self.database, **kwargs)

    def test_no_writes_to_unchanged_entries_and_only_absent_are_marked_missing(self):
        first = self.fixture()
        self.fixture(name='26-10-10', item='Other')
        self.scan()
        with catalog.db.connect(self.database) as c:
            c.executescript("""CREATE TABLE edits(action TEXT);
                CREATE TRIGGER changes AFTER UPDATE ON media_entries
                BEGIN INSERT INTO edits VALUES(NEW.availability); END;""")
        self.assertEqual(self.scan()['changed'], 0)
        shutil.rmtree(first)
        self.scan()
        with catalog.db.connect(self.database) as c:
            self.assertEqual([row[0] for row in c.execute("SELECT * FROM edits")], ['missing'])

    def test_windows_junctions_are_skipped_before_descent_and_rejected_for_single_entry(self):
        import stat
        from types import SimpleNamespace
        self.fixture()
        author = self.root / 'Example'
        original = Path.lstat
        def lstat(path):
            if path == author:
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return original(path)
        with patch.object(Path, 'lstat', lstat):
            self.assertEqual(list(catalog._folders(self.root)), [])
            with self.assertRaises(ValueError):
                catalog.entry_folder(self.root, 'Example/26-10-09')

    def test_indexed_archive_skips_unchanged_authors_but_finds_renamed_partial(self):
        from app import config
        entry = archive.begin_entry(self.root, 'Example', '26-10-09', 'weibo', 'Ab123')
        (Path(entry.folder) / 'context.md').write_text('fixture')
        entry.complete(['context.md'])
        os.utime(Path(entry.folder).parent, (100, 100))
        self.scan()
        with patch.multiple(config, DB_PATH=str(self.database), LIBRARY_ROOT=str(self.root)):
            with patch.object(Path, 'iterdir', side_effect=AssertionError('unchanged author enumerated')):
                existing = archive.begin_entry(self.root, 'Changed', '26-10-11', 'weibo', 'Ab123')
                self.assertTrue(existing.existing_complete)
                partial = archive.begin_entry(self.root, 'Another', '26-10-11', 'weibo', 'Other')
            retried = archive.begin_entry(self.root, 'Renamed', '26-10-12', 'weibo', 'Other')
            self.assertEqual(retried.folder, partial.folder)

    def test_cursor_batches_keep_order_without_duplicates_when_new_content_arrives(self):
        for number in range(7):
            self.fixture(name=f'26-10-{number + 1:02d}', item=f'item{number}')
        self.scan()
        for direction in ('asc', 'desc'):
            expected = [item['id'] for item in self.entries(sort=direction)['items']]
            self.assertEqual(len(expected), 7)
            first = self.entries(cursor='', page_size=2, sort=direction)
            received = [item['id'] for item in first['items']]
            cursor = first['next_cursor']
            while cursor:
                result = self.entries(cursor=cursor, page_size=2, sort=direction)
                received.extend(item['id'] for item in result['items'])
                cursor = result['next_cursor']
            self.assertEqual(received, expected)
        first = self.entries(cursor='', page_size=2)
        original = [item['id'] for item in self.entries()['items']]
        newest = self.fixture(name='26-10-10', item='newest')
        (newest / 'context.md').write_text('- **发布时间**: 26-10-10 14:30\n', encoding='utf-8')
        self.scan()
        second = self.entries(cursor=first['next_cursor'], page_size=2)
        self.assertEqual([item['id'] for item in second['items']], original[2:4])

    def test_cursor_rejects_filter_changes_and_malformed_values(self):
        self.fixture(name='26-10-01', item='one'); self.fixture(name='26-10-02', item='two')
        self.scan()
        cursor = self.entries(cursor='', page_size=1)['next_cursor']
        self.assertIsNotNone(cursor)
        for options in ({'q': 'changed'}, {'author': 'Other'}, {'sort': 'asc'}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.entries(cursor=cursor, **options)
        for cursor in ('not-json', '[1]', 'x' * 1025):
            with self.subTest(cursor=cursor[:20]), self.assertRaises(ValueError):
                self.entries(cursor=cursor)

    def test_metadata_scan_legacy_gallery_and_lazy_summary(self):
        folder = self.fixture()
        (folder / "live").mkdir()
        (folder / "live" / "live01.mov").write_bytes(b"movie")
        (folder / "live" / "live01.jpg").write_bytes(b"poster")
        (folder / "123.mp4").write_bytes(b"video")
        (folder / "123_cover.jpg").write_bytes(b"cover")
        result = self.scan()
        self.assertEqual(result["status"], "success")
        item = self.entries()["items"][0]
        self.assertNotIn("gallery", item)
        self.assertNotIn("search_text", item)
        self.assertEqual(item["counts"], {"photos": 1, "lives": 1, "videos": 1})
        self.assertEqual(item["archive_status"], "legacy")
        detail = catalog.get_entry(item["id"], database=self.database)
        self.assertEqual([g["type"] for g in detail["gallery"]], ["image", "video", "video"])
        self.assertTrue(detail["gallery"][1]["live"])
        self.assertEqual(detail["live_map"], {"live/live01.jpg": "live/live01.mov"})
        self.assertEqual(detail["gallery"][2]["poster"], "123_cover.jpg")
        self.assertEqual(len(detail["cover_candidates"]), 3)

    def test_download_subdirectories_keep_unique_relative_paths_and_exact_location(self):
        first = self.fixture(author='collection/Example', item='PostA')
        second = self.fixture(author='other/Example', item='PostB')
        self.fixture(author='data/Private', item='Excluded')
        self.assertEqual(self.scan()['status'], 'success')
        items = self.entries()['items']
        self.assertEqual(len(items), 2)
        self.assertEqual({item['author'] for item in items}, {'Example'})
        self.assertEqual({item['rel_dir'] for item in items}, {'collection/Example/26-10-09', 'other/Example/26-10-09'})
        a = catalog.locate_entry(first / 'photo' / 'img01.jpg', database=self.database)
        b = catalog.locate_entry(second, database=self.database)
        self.assertNotEqual(a['id'], b['id'])
        self.assertEqual(a['item_id'], 'PostA')

    def test_cover_live_path_tracks_exact_poster_and_clears_for_regular_cover(self):
        folder = self.fixture()
        (folder / "live").mkdir()
        for name in ("live01", "live02"):
            (folder / "live" / (name + ".mov")).write_bytes(b"movie")
            (folder / "live" / (name + ".jpg")).write_bytes(b"poster")
        (folder / "video.mp4").write_bytes(b"video")
        (folder / "video_cover.jpg").write_bytes(b"video poster")
        self.scan()
        item = self.entries()["items"][0]
        for cover, kind, expected in (("live/live01.jpg", "live", "live/live01.mov"),
                                      ("live/live02.jpg", "live", "live/live02.mov"),
                                      ("photo/img01.jpg", "image", None),
                                      ("video_cover.jpg", "video", None), (None, None, None)):
            catalog.update_cover(item["id"], cover, kind, database=self.database)
            summary = self.entries()["items"][0]
            detail = catalog.get_entry(item["id"], database=self.database)
            self.assertEqual(summary["cover_live_rel"], expected)
            self.assertEqual(detail["cover_live_rel"], expected)
            self.assertNotIn("gallery", summary)
            self.assertNotIn("assets", summary)

    def test_live_cover_page_uses_one_bounded_batch_query_not_per_entry_details(self):
        for number in range(4):
            folder = self.fixture(f"26-10-0{number + 1}", item=f"Item{number}")
            (folder / "live").mkdir()
            (folder / "live" / "live01.mov").write_bytes(b"movie")
            (folder / "live" / "live01.jpg").write_bytes(b"poster")
        self.scan()
        for item in self.entries()["items"]:
            catalog.update_cover(item["id"], "live/live01.jpg", "live", database=self.database)
        queries = []
        connect = catalog.db.connect
        @contextlib.contextmanager
        def traced(database=None):
            with connect(database) as connection:
                connection.set_trace_callback(queries.append)
                yield connection
        read_counts = []
        with patch.object(catalog.db, "connect", traced), patch.object(catalog, "get_entry", side_effect=AssertionError("details are not list data")):
            for size in (1, 3):
                queries.clear()
                page = self.entries(page_size=size)
                reads = [query for query in queries if query.lstrip().upper().startswith(("SELECT", "WITH"))]
                # Count, page, Live pairing, optional collection schema/batch.
                # Increasing the page must never add per-entry detail reads.
                self.assertLessEqual(len(reads), 5)
                read_counts.append(len(reads))
                self.assertEqual(len(page["items"]), size)
                self.assertTrue(all(item["cover_live_rel"] == "live/live01.mov" for item in page["items"]))
                self.assertEqual(sum("WITH cover_page" in query for query in reads), 1)
        self.assertEqual(read_counts[0], read_counts[1])

    def test_cover_analysis_event_pairing_matches_persisted_cover_and_discards_stale_work(self):
        import numpy as np
        from app import config, library_service, media_library, thumbs
        folder = self.fixture()
        (folder / "live").mkdir()
        (folder / "live" / "live01.mov").write_bytes(b"movie")
        (folder / "live" / "live01.jpg").write_bytes(b"poster")
        self.scan()
        item = self.entries()["items"][0]
        detail = catalog.get_entry(item["id"], database=self.database)
        with patch.object(config, "DB_PATH", str(self.database)), patch.object(config, "MAINTENANCE_ACTIVE", False), \
                patch.object(library_service, "_stopping", False), patch.object(catalog, "get_entry", return_value=detail), \
                patch.object(thumbs, "get_thumb", return_value="fixture-thumb"), \
                patch.object(thumbs, "_imread_unicode", return_value=np.zeros((10, 10, 3), dtype=np.uint8)), \
                patch.object(media_library, "_get_face_detector", return_value=None):
            for cover, kind, expected in (("live/live01.jpg", "live", "live/live01.mov"), ("photo/img01.jpg", "image", None)):
                detail["cover_candidates"] = [{"rel": cover, "kind": kind}]
                event = library_service._analyze(item["id"], item["signature"])
                self.assertEqual(event["cover_live_rel"], expected)
                self.assertEqual(self.entries()["items"][0]["cover_live_rel"], expected)
            with patch.object(catalog, "update_cover", return_value=False):
                self.assertIsNone(library_service._analyze(item["id"], item["signature"]))

    def test_marked_partial_and_complete_text_only_preserve_identity(self):
        partial = archive.begin_entry(str(self.root), "Example", "26-10-09", "weibo", "Ab123")
        (Path(partial.folder) / "context.md").write_text("# text only", encoding="utf-8")
        self.scan()
        item = self.entries(status="partial")["items"][0]
        self.assertEqual(item["id"], partial.marker["entry_id"])
        self.assertEqual(self.entries(status="complete")["total"], 0)
        partial.complete(["context.md"])
        self.scan()
        completed = self.entries(status="complete")["items"][0]
        self.assertEqual(completed["id"], item["id"])
        self.assertEqual(completed["media_count"], 0)
        self.assertEqual(catalog.get_entry(item["id"], database=self.database)["gallery"], [])

    def test_unchanged_scan_skips_context_parsing_and_preserves_cover(self):
        self.fixture()
        self.scan()
        item = self.entries()["items"][0]
        catalog.update_cover(item["id"], "photo/img01.jpg", "image", {"x": .4, "y": .3},
                             signature=item["signature"], database=self.database)
        with patch.object(catalog, "_metadata", side_effect=AssertionError("unchanged metadata was reparsed")):
            result = self.scan()
        self.assertEqual(result["changed"], 0)
        self.assertEqual(self.entries()["items"][0]["cover_face"], {"x": .4, "y": .3})

    def test_changed_file_retains_entry_id_and_rejects_stale_cover_work(self):
        folder = self.fixture()
        self.scan()
        before = self.entries()["items"][0]
        image = folder / "photo" / "img01.jpg"
        image.write_bytes(b"new source media")
        stat = image.stat()
        os.utime(image, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1000000000))
        result = self.scan()
        after = self.entries()["items"][0]
        self.assertEqual(result["changed"], 1)
        self.assertEqual(before["id"], after["id"])
        self.assertNotEqual(before["signature"], after["signature"])
        self.assertFalse(catalog.update_cover(after["id"], "photo/img01.jpg", "image",
                                             signature=before["signature"], database=self.database))

    def test_cancelled_or_failed_scan_never_marks_unvisited_entries_missing(self):
        folder = self.fixture()
        self.scan()
        cancel = threading.Event()
        cancel.set()
        self.assertEqual(self.scan(cancel=cancel)["status"], "cancelled")
        with patch.object(catalog, "_inventory", side_effect=PermissionError("simulated unavailable file")):
            self.assertEqual(self.scan()["status"], "failed")
        self.assertEqual(self.entries()["total"], 1)
        (folder / "photo" / "img01.jpg").unlink()
        (folder / "photo").rmdir()
        (folder / "context.md").unlink()
        folder.rmdir()
        self.assertEqual(self.scan()["status"], "success")
        self.assertEqual(self.entries()["total"], 0)
        self.assertEqual(self.entries(status="missing")["total"], 1)

    def test_cancel_checkpoint_can_resume_without_rewriting_completed_batch(self):
        self.fixture("26-10-08", item="Ab1")
        self.fixture("26-10-09", item="Ab2")
        event = threading.Event()
        result = self.scan(batch_size=1, cancel=event, progress=lambda _state: event.set())
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["processed"], 1)
        resumed = self.scan(batch_size=1)
        self.assertEqual(resumed["status"], "success")
        self.assertEqual(resumed["processed"], 2)
        self.assertEqual(resumed["changed"], 1)

    def test_preflight_registration_and_exact_task_location_do_not_write_media(self):
        folder = self.fixture()
        before = {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        result = catalog.preflight_root(self.root)
        self.assertEqual((result["entries"], result["files"]), (1, 2))
        self.assertEqual(catalog.register_root(str(self.root), database=self.database)["id"], self.root_id)
        self.scan()
        expected = self.entries()["items"][0]["id"]
        self.assertEqual(catalog.locate_entry(folder / "photo" / "img01.jpg", database=self.database)["id"], expected)
        self.assertEqual(catalog.find_entry(self.root_id, "Example/26-10-09", database=self.database)["id"], expected)
        self.assertIsNone(catalog.locate_entry(self.base / "other", database=self.database))
        after = {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_search_date_and_platform_filters_use_full_context_and_local_day(self):
        self.fixture(text="a" * 150 + " unique needle")
        self.scan()
        self.assertEqual(self.entries(q="unique needle")["total"], 1)
        self.assertEqual(self.entries(date_from="2026-10-09", date_to="2026-10-09")["total"], 1)
        self.assertEqual(self.entries(date_to="2026-10-08")["total"], 0)
        self.assertEqual(self.entries(platform="weibo", media_type="image")["total"], 1)
        self.assertEqual(self.entries(platform="douyin")["total"], 0)
        groups = catalog.date_groups(root_id=self.root_id, database=self.database)
        self.assertEqual(groups, [{"date": "2026-10", "count": 1}])
        self.assertEqual(catalog.list_authors(root_id=self.root_id, database=self.database)["items"][0]["name"], "Example")

    def test_rebind_failure_and_cancel_leave_old_root_then_verified_copy_keeps_ids(self):
        self.fixture()
        self.scan()
        original_id = self.entries()["items"][0]["id"]
        copied = self.base / "copy"
        shutil.copytree(self.root, copied)
        image = copied / "Example" / "26-10-09" / "photo" / "img01.jpg"
        original_bytes = image.read_bytes()
        image.write_bytes(b"x" * len(original_bytes))
        with self.assertRaises(ValueError):
            catalog.rebind_root(self.root_id, copied, database=self.database)
        self.assertEqual(catalog.get_root(self.root_id, database=self.database)["path"], str(self.root.resolve()))
        image.write_bytes(original_bytes)
        with self.assertRaises(InterruptedError):
            catalog.rebind_root(self.root_id, copied, cancel=lambda: True, database=self.database)
        result = catalog.rebind_root(self.root_id, copied, database=self.database)
        self.assertEqual(result["id"], self.root_id)
        self.assertEqual(result["path"], str(copied.resolve()))
        self.assertEqual(self.scan()["status"], "success")
        self.assertEqual(self.entries()["items"][0]["id"], original_id)
        self.assertTrue(self.root.is_dir())

    def test_preserved_image_sources_count_for_storage_and_rebind_but_not_gallery(self):
        entry = archive.begin_entry(str(self.root), 'Example', '26-10-09', 'weibo', 'Ab123')
        folder = Path(entry.folder)
        for relative, content in (('context.md', b'# example'), ('photo/img01.webp', b'patched'),
                                  ('.originals/img01.jpg', b'original image bytes')):
            destination = folder/relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(content)
        entry.complete(['context.md','photo/img01.webp','.originals/img01.jpg'])
        self.scan()
        item = self.entries()['items'][0]
        self.assertEqual(item['counts'], {'photos':1,'videos':0,'lives':0})
        self.assertEqual(item['size'], len(b'patched')+len(b'original image bytes'))
        self.assertEqual(item['file_count'], 4)
        detail = catalog.get_entry(item['id'], database=self.database)
        self.assertEqual([g['rel'] for g in detail['gallery']], ['photo/img01.webp'])
        self.assertEqual(detail['cover_rel'], 'photo/img01.webp')
        self.assertEqual(catalog.preflight_root(self.root)['files'], 4)
        copied = self.base/'copy'
        shutil.copytree(self.root,copied)
        source_copy = copied/folder.relative_to(self.root)/'.originals/img01.jpg'
        source_copy.unlink()
        with self.assertRaises(ValueError):
            catalog.rebind_root(self.root_id,copied,database=self.database)
        self.assertEqual(catalog.get_root(self.root_id,database=self.database)['path'],str(self.root))

    def test_duplicate_platform_identity_has_one_card_and_keeps_both_archive_ids(self):
        first = archive.begin_entry(str(self.root), "Example", "26-10-09", "weibo", "Ab123")
        (Path(first.folder) / "context.md").write_text("# example", encoding="utf-8")
        first.complete(["context.md"])
        copied = self.root / "Example" / "26-10-10_weibo_Ab123"
        shutil.copytree(first.folder, copied)
        self.scan()
        items = self.entries()["items"]
        self.assertEqual(len(items), 1)
        original = catalog.locate_entry(first.folder, database=self.database)
        other = catalog.locate_entry(copied, database=self.database)
        self.assertNotEqual(original["id"], other["id"])
        self.assertTrue(all(item["conflict"] == "duplicate_platform_id" for item in (original, other)))
        with catalog.db.connect(self.database) as connection:
            self.assertEqual(catalog.other_archives(connection, original),
                             [{"id": other["id"], "rel_dir": other["rel_dir"]}])

    def test_album_card_filters_counts_paging_and_fallback_use_available_archives(self):
        album = self.fixture(name="26-10-01", item="Shared", text="original album")
        (album / "live").mkdir()
        (album / "live/live01.jpg").write_bytes(b"poster")
        (album / "live/live01.mov").write_bytes(b"motion")
        copy = self.fixture(name="26-10-02", item="Shared", text="alternate photo")
        self.fixture(name="26-10-03", item="Different", text="original album")
        self.fixture(name="26-10-04", author="Second", item="Shared")
        self.scan()

        first = self.entries(page_size=1)
        ids = [first["items"][0]["id"]]
        while first["next_cursor"]:
            first = self.entries(page_size=1, cursor=first["next_cursor"])
            ids.extend(row["id"] for row in first["items"])
        self.assertEqual(first["total"], 3)
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual(self.entries(author="Example")["total"], 2)
        primary = catalog.locate_entry(album, database=self.database)
        alternate = catalog.locate_entry(copy, database=self.database)
        self.assertIn(primary["id"], ids)
        self.assertNotIn(alternate["id"], ids)
        self.assertEqual(self.entries(q="alternate")["items"][0]["id"], alternate["id"])
        self.assertEqual(self.entries(author="Example", media_type="live")["total"], 1)
        self.assertEqual(catalog.date_groups(root_id=self.root_id, author="Example", database=self.database),
                         [{"date": "2026-10", "count": 2}])
        authors = catalog.list_authors(root_id=self.root_id, database=self.database)["items"]
        self.assertEqual([(a["name"], a["count"]) for a in authors], [("Example", 2), ("Second", 1)])
        self.assertEqual({row["id"] for row in catalog.recent_entries(database=self.database)}, set(ids))
        shutil.rmtree(album)
        self.scan()
        self.assertIn(alternate["id"], {row["id"] for row in self.entries()["items"]})
        self.assertEqual(self.entries(status="missing")["items"][0]["id"], primary["id"])

    def test_live_mp4_original_poster_and_companion_survive_rescan_and_missing_anchor(self):
        original = archive.begin_entry(str(self.root), "Example", "26-10-09", "weibo", "Post1")
        folder = Path(original.folder)
        live = folder / "live"
        live.mkdir()
        for name in ("take.mp4", "take.jpeg", "take.jpg", "still.png"):
            (live / name).write_bytes(name.encode())
        (folder / "context.md").write_text("album", encoding="utf-8")
        original.complete(["context.md", *("live/" + f.name for f in live.iterdir())])
        # The downloader reuses a proven platform ID, so create an independent
        # imported archive with its own UUID rather than invoking a second download.
        second = self.root / "Example" / "26-10-11_import"
        second.mkdir()
        for name in ("original.jpg", "context.md"):
            (second / name).write_bytes(name.encode())
        marker = dict(original.marker, entry_id=str(uuid.uuid4()), live_companion_of=original.marker["entry_id"],
                      files=[{"path": n, "size": len(n.encode())} for n in ("original.jpg", "context.md")])
        (second / "entry.json").write_text(json.dumps(marker), encoding="utf-8")
        self.scan()
        self.scan()
        main_id, other_id = original.marker["entry_id"], marker["entry_id"]
        self.assertEqual([x["id"] for x in self.entries()["items"]], [main_id])
        entry = catalog.viewer_entry(other_id, database=self.database)
        self.assertEqual(entry["id"], main_id)
        clips = [item for item in entry["gallery"] if item.get("live")]
        self.assertEqual([(item["rel"], item["poster"]) for item in clips], [("live/take.mp4", "live/take.jpeg")])
        self.assertEqual(entry["photos"], ["live/still.png"])
        self.assertEqual(catalog.get_entry(other_id, database=self.database)["photos"], ["original.jpg"])
        with catalog.db.connect(self.database) as c:
            self.assertEqual(catalog.other_archives(c, entry), [])
            c.execute("UPDATE media_entries SET availability='missing' WHERE id=?", (main_id,))
        self.assertEqual([x["id"] for x in self.entries()["items"]], [other_id])
        self.assertEqual(catalog.viewer_entry(other_id, database=self.database)["id"], other_id)
        self.scan()
        self.assertEqual(catalog.viewer_entry(other_id, database=self.database)["id"], main_id)
        with catalog.db.connect(self.database) as c:
            c.execute("UPDATE media_entries SET author='Unrelated' WHERE id=?", (main_id,))
        self.assertEqual(catalog.viewer_entry(other_id, database=self.database)["id"], other_id)

    def test_official_post_order_and_separately_imported_photo(self):
        album = archive.begin_entry(str(self.root), "Example", "26-10-09", "weibo", "Album1")
        folder = Path(album.folder)
        (folder / "photo").mkdir()
        (folder / "live").mkdir()
        expected = ["photo/img02.jpg", "live/live01.mov", "photo/img01.jpg"]
        paths = [*expected, "live/live01.jpg", "context.md"]
        for rel in paths:
            (folder / rel).write_bytes(rel.encode())
        album.marker["media_order"] = expected
        album.complete(paths)
        imported = self.fixture("26-10-10", item="Album1")
        original_id = str(uuid.uuid4())
        marker = {"entry_id": original_id, "schema_version": 1, "platform": "weibo", "item_id": "Album1",
                  "post_companion_of": album.marker["entry_id"], "status": "complete",
                  "files": [{"path": rel, "size": (imported / rel).stat().st_size} for rel in ("context.md", "photo/img01.jpg")]}
        (imported / "entry.json").write_text(json.dumps(marker), encoding="utf-8")
        self.scan()
        self.assertEqual(self.entries()["total"], 1)
        self.assertEqual([g["rel"] for g in catalog.viewer_entry(original_id, database=self.database)["gallery"]], expected)
        album.marker["media_order"] = ["../invalid", "photo/img01.jpg", "photo/img01.jpg"]
        album.complete(paths)
        fallback = catalog.get_entry(album.marker["entry_id"], database=self.database)["gallery"]
        self.assertEqual({g["rel"] for g in fallback}, set(expected))
        with catalog.db.connect(self.database) as c:
            c.execute("UPDATE media_entries SET live_count=0 WHERE id=?", (album.marker["entry_id"],))
        self.assertEqual(catalog.viewer_entry(original_id, database=self.database)["id"], album.marker["entry_id"])
        with catalog.db.connect(self.database) as c:
            c.execute("UPDATE media_entries SET item_id='OtherPost' WHERE id=?", (original_id,))
        self.assertEqual(catalog.viewer_entry(original_id, database=self.database)["id"], original_id)

    def test_moved_archive_reuses_stable_entry_and_asset_ids(self):
        original = archive.begin_entry(str(self.root), "Example", "26-10-09", "weibo", "Ab123")
        (Path(original.folder) / "context.md").write_text("# example", encoding="utf-8")
        (Path(original.folder) / "photo").mkdir()
        (Path(original.folder) / "photo" / "img01.jpg").write_bytes(b"test")
        original.complete(["context.md", "photo/img01.jpg"])
        self.scan()
        identity = self.entries()["items"][0]["id"]
        asset_id = catalog.get_entry(identity, database=self.database)["assets"][0]["id"]
        renamed_author = self.root / "Renamed"
        renamed_author.mkdir()
        Path(original.folder).rename(renamed_author / Path(original.folder).name)
        self.assertEqual(self.scan()["status"], "success")
        item = self.entries()["items"][0]
        self.assertEqual(item["id"], identity)
        self.assertEqual(item["author"], "Renamed")
        self.assertEqual(catalog.get_entry(identity, database=self.database)["assets"][0]["id"], asset_id)
        self.assertEqual(self.entries(status="missing")["total"], 0)

    def test_twenty_thousand_entries_return_only_a_bounded_page(self):
        self.fixture()
        self.scan()
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            connection.row_factory = sqlite3.Row
            template = dict(connection.execute("SELECT * FROM media_entries").fetchone())
            rows = []
            for number in range(19999):
                item = template | {"id": str(uuid.uuid4()), "rel_dir": f"Synthetic/{number}",
                                   "author": "Synthetic", "item_id": f"Synthetic{number}"}
                rows.append(tuple(item.values()))
            connection.executemany(f"INSERT INTO media_entries({','.join(template)}) VALUES({','.join('?' for _ in template)})", rows)
            connection.commit()
        first = self.entries(page=1, page_size=60)
        second = self.entries(page=2, page_size=60)
        self.assertEqual(first["total"], 20000)
        self.assertEqual(len(first["items"]), 60)
        self.assertFalse({item["id"] for item in first["items"]} & {item["id"] for item in second["items"]})
        self.assertLess(len(json.dumps(first).encode()), 100000)
        self.assertEqual(len(self.entries(page_size=1000000)["items"]), 200)

    def test_targeted_scan_reads_only_output_and_keeps_root_generation_and_other_entries(self):
        old = self.fixture('26-10-08', item='Old')
        self.scan()
        before = catalog.get_root(self.root_id, database=self.database)
        old_entry = self.entries()['items'][0]
        folder = self.fixture('26-10-09', item='New')
        with patch.object(catalog, '_folders', side_effect=AssertionError('must not traverse siblings')), \
                patch.object(catalog, '_inventory', wraps=catalog._inventory) as inventory:
            result = catalog.scan_entry(self.root_id, folder.relative_to(self.root), database=self.database)
        self.assertEqual((result['status'], result['processed'], result['changed']), ('success', 1, 1))
        inventory.assert_called_once_with(folder.resolve())
        self.assertEqual(self.entries()['total'], 2)
        self.assertEqual(catalog.get_entry(old_entry['id'], database=self.database)['availability'], 'present')
        self.assertEqual(catalog.get_root(self.root_id, database=self.database), before)
        shutil.rmtree(old)
        catalog.scan_entry(self.root_id, folder.relative_to(self.root), database=self.database)
        self.assertEqual(self.entries()['total'], 2, 'a single-entry refresh is not a missing-file census')
        self.scan()
        self.assertEqual(self.entries(status='missing')['total'], 1)

    def test_targeted_scan_handles_partial_completion_and_retains_identity(self):
        entry = archive.begin_entry(str(self.root), 'Example', '26-10-09', 'weibo', 'Ab123')
        folder = Path(entry.folder)
        (folder / 'context.md').write_text('# Partial text', encoding='utf-8')
        catalog.scan_entry(self.root_id, folder.relative_to(self.root), database=self.database)
        partial = self.entries(status='partial')['items'][0]
        entry.complete(['context.md'])
        catalog.scan_entry(self.root_id, folder.relative_to(self.root), database=self.database)
        complete = self.entries(status='complete')['items'][0]
        self.assertEqual(partial['id'], complete['id'])
        self.assertEqual(complete['media_count'], 0)

    def test_targeted_scan_rejects_roots_private_paths_and_nested_media_folders(self):
        self.fixture()
        for relative in ('.', 'Example', '../outside/Example/26-10-09',
                         'data/Example/26-10-09', 'Example/26-10-09/photo/26-10-10',
                         'Example/26-10-09/../26-10-09'):
            with self.subTest(relative=relative), self.assertRaises(ValueError):
                catalog.scan_entry(self.root_id, relative, database=self.database)
        self.assertEqual(self.entries()['total'], 0)

    def test_failed_or_cancelled_targeted_scan_keeps_existing_index(self):
        folder = self.fixture()
        self.scan()
        original = self.entries()['items'][0]
        for cancelled in (False, True):
            cancel = threading.Event()
            if cancelled:
                cancel.set()
            with patch.object(catalog, '_inventory', side_effect=PermissionError('fixture unreadable')) as inventory:
                result = catalog.scan_entry(self.root_id, folder.relative_to(self.root), cancel=cancel, database=self.database)
            self.assertEqual(result['status'], 'cancelled' if cancelled else 'failed')
            self.assertEqual(self.entries()['items'][0], original)
            if cancelled:
                inventory.assert_not_called()

    def test_targeted_scan_waits_for_full_scan_then_publishes_new_entry_as_present(self):
        self.fixture('26-10-08', item='Old')
        enumerated, release, attempting = threading.Event(), threading.Event(), threading.Event()
        original_folders, acquire = catalog._folders, catalog._acquire_scan_lock
        def paused_folders(*args, **kwargs):
            yield from original_folders(*args, **kwargs)
            enumerated.set()
            if not release.wait(5):
                raise TimeoutError('full scan release missing')
        def observe_lock(lock, *, wait, cancel):
            if wait:
                attempting.set()
            return acquire(lock, wait=wait, cancel=cancel)
        with ThreadPoolExecutor(max_workers=2) as pool, \
                patch.object(catalog, '_folders', side_effect=paused_folders), \
                patch.object(catalog, '_acquire_scan_lock', side_effect=observe_lock):
            full = pool.submit(self.scan)
            try:
                self.assertTrue(enumerated.wait(3))
                folder = self.fixture('26-10-09', item='New')
                # Explicit and default DB arguments must also share this lock.
                with patch.object(catalog.config, 'DB_PATH', str(self.database)):
                    single = pool.submit(catalog.scan_entry, self.root_id, folder.relative_to(self.root))
                    self.assertTrue(attempting.wait(3))
                    self.assertFalse(single.done())
                    release.set()
                    self.assertEqual(full.result(5)['processed'], 1)
                    self.assertEqual(single.result(5)['processed'], 1)
            finally:
                release.set()
        self.assertEqual(self.entries()['total'], 2)
        self.assertEqual(self.entries(status='missing')['total'], 0)

    def test_full_scan_waits_for_targeted_index_and_waiting_cancellation_leaves_rows_intact(self):
        folder = self.fixture()
        indexing, release = threading.Event(), threading.Event()
        cancel = threading.Event()
        inventory = catalog._inventory
        def paused_inventory(path):
            indexing.set()
            if not release.wait(5):
                raise TimeoutError('targeted scan release missing')
            return inventory(path)
        with ThreadPoolExecutor(max_workers=2) as pool, patch.object(catalog, '_inventory', side_effect=paused_inventory):
            single = pool.submit(catalog.scan_entry, self.root_id, folder.relative_to(self.root), database=self.database)
            try:
                self.assertTrue(indexing.wait(3))
                cancel.set()
                stopped = pool.submit(self.scan, wait=True, cancel=cancel).result(3)
                self.assertEqual(stopped['status'], 'cancelled')
                self.assertEqual(catalog.get_root(self.root_id, database=self.database)['generation'], 0)
                waiting = pool.submit(self.scan, wait=True)
                self.assertFalse(waiting.done())
                release.set()
                self.assertEqual(single.result(5)['status'], 'success')
                self.assertEqual(waiting.result(5)['status'], 'success')
            finally:
                release.set()
        self.assertEqual(self.entries()['total'], 1)


if __name__ == "__main__":
    unittest.main()
