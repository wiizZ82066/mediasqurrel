"""Read original media; place every generated cache in an isolated directory.

This measures a fresh application cache, not a flushed operating-system cache.
Use --output only for a local, ignored results file. No filenames are reported.
"""
import argparse
import json
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time


def timed(function, repetitions=1):
    samples = []
    value = None
    for _ in range(repetitions):
        started = time.perf_counter()
        value = function()
        samples.append((time.perf_counter() - started) * 1000)
    return value, {"median_ms": round(statistics.median(samples), 3),
                   "max_ms": round(max(samples), 3), "samples": repetitions}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--output")
    parser.add_argument("--metadata-only", action="store_true")
    args = parser.parse_args()
    source = Path(args.root).resolve()
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    with tempfile.TemporaryDirectory(prefix="media-squirrel-benchmark-") as temporary:
        os.environ["MS_DATA_DIR"] = temporary
        os.environ["MS_LIBRARY_DIR"] = str(source)
        os.environ["MS_APP_DATA_DIR"] = os.path.join(temporary, "data")
        os.environ["MS_PATHS_FILE"] = str(Path(temporary) / "paths.json")
        from app import catalog, config, db, library_service, media_library as library
        db.migrate()
        root = catalog.register_root(source)["id"]
        result = {"method": "isolated SQLite catalog; OS disk cache not flushed",
                  "source_modified": False, "metadata_only": args.metadata_only}
        scan, result["metadata_scan"] = timed(lambda: catalog.scan_root(root))
        if scan["status"] != "success":
            raise RuntimeError("Indexing failed")
        with db.connect() as conn:
            result["inventory"] = dict(conn.execute("""SELECT COUNT(DISTINCT author) authors,
                COUNT(*) entry_folders, SUM(photo_count+live_count+video_count) viewable_items,
                SUM(size) media_bytes FROM media_entries""").fetchone())
            result["inventory"].update(conn.execute(
                "SELECT COUNT(*) media_files, SUM(size) media_file_bytes FROM media_assets").fetchone())
        page, result["first_page"] = timed(lambda: catalog.list_entries(root_id=root, page_size=60), 10)
        _, result["unchanged_rescan"] = timed(lambda: catalog.scan_root(root))
        if not args.metadata_only:
            faces = {"calls": 0, "total_ms": 0.0}
            original_face = library._detect_face

            def face(*values):
                started = time.perf_counter()
                try:
                    return original_face(*values)
                finally:
                    faces["calls"] += 1
                    faces["total_ms"] += (time.perf_counter() - started) * 1000

            library._detect_face = face
            def covers():
                for entry in page["items"]:
                    library_service._analyze(entry["id"], entry["signature"])

            _, result["first_page_covers"] = timed(covers)
            _, result["warm_first_page_covers"] = timed(covers)
            faces["total_ms"] = round(faces["total_ms"], 3)
            result["face_detection_combined"] = faces
            result["isolated_cache_bytes"] = sum(path.stat().st_size for path in Path(config.CACHE_DIR).rglob("*") if path.is_file())
        payload = json.dumps(result, ensure_ascii=False, indent=2)
        if args.output:
            target = Path(args.output)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(payload + "\n", encoding="utf-8")
        print(payload)


if __name__ == "__main__":
    main()
