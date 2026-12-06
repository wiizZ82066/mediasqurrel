"""File-based download identity and atomic completion markers.

Existing date-only archives are never moved or adopted by a new download. A
versioned marker belongs to one platform post; an interrupted download remains
partial until every declared file has been written successfully.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from urllib.parse import urlsplit, urlunsplit
import uuid


SCHEMA_VERSION = 1
MARKER_NAME = "entry.json"
_POST_ID = re.compile(r"^[A-Za-z0-9]{1,128}$")
_DATE_PREFIX = re.compile(r"^\d{2}(?:\d{2})?-\d{2}-\d{2}(?:-\d{2}-\d{2})?$")
_RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", re.I)


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _author_component(author: str) -> str:
    result = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(author)).strip().rstrip(". ")
    if not result or result in (".", ".."):
        result = "unknown"
    if _RESERVED.match(result):
        result = "_" + result
    if len(result) > 80:
        result = result[:64] + "_" + hashlib.sha256(result.encode()).hexdigest()[:12]
    return result


def _inside(folder: Path, relative: str) -> Path:
    """Resolve manifest paths without following a link outside its entry."""
    if Path(relative).is_absolute() or Path(relative).drive or relative.startswith(("/", "\\")):
        raise ValueError("存档文件路径必须是相对路径")
    candidate = (folder / relative).resolve()
    if candidate == folder or os.path.commonpath((str(folder), str(candidate))) != str(folder):
        raise ValueError("存档文件路径越界")
    return candidate


@contextlib.contextmanager
def atomic_output(path: str | Path):
    """Replace a file only after a successful write; preserve any previous file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".part", dir=path.parent)
    os.close(fd)
    try:
        yield temporary
        with open(temporary, "r+b") as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def atomic_write_text(path: str | Path, text: str) -> None:
    with atomic_output(path) as temporary:
        with open(temporary, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)


def is_link(info):
    """Windows junctions and other reparse points can lead back into the same root."""
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def read_manifest(folder: str | Path) -> dict | None:
    """Read a marker. Missing or malformed markers return None, never success."""
    try:
        with open(Path(folder) / MARKER_NAME, encoding="utf-8") as stream:
            value = json.load(stream)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, UnicodeError):
        return None


def entry_status(folder: str | Path, *, verify_files: bool = False) -> str:
    """Return legacy, partial, or complete; callers decide legacy compatibility."""
    folder = Path(folder).resolve()
    if not (folder / MARKER_NAME).exists():
        return "legacy"
    marker = read_manifest(folder)
    if not marker or marker.get("schema_version") != SCHEMA_VERSION or marker.get("status") != "complete":
        return "partial"
    files = marker.get("files")
    if not isinstance(files, list) or not files or not any(
        isinstance(item, dict) and item.get("path") == "context.md" for item in files
    ):
        return "partial"
    if verify_files:
        try:
            for item in files:
                path = _inside(folder, item["path"])
                if not path.is_file() or path.stat().st_size != item["size"] or item["size"] <= 0:
                    return "partial"
        except (OSError, ValueError, TypeError, KeyError):
            return "partial"
    return "complete"


def ordered_gallery(gallery, media_order):
    """Use the post's presentation order only when it names the complete gallery."""
    if isinstance(media_order, list) and len(media_order) == len(gallery) and all(isinstance(rel, str) for rel in media_order):
        by_path = {item['rel']: item for item in gallery}
        if set(media_order) == by_path.keys():
            return [by_path[rel] for rel in media_order]
    return gallery


class ArchiveEntry:
    def __init__(self, folder: Path, marker: dict, existing_complete: bool):
        self.folder = str(folder)
        self.marker = marker
        self.existing_complete = existing_complete

    def complete(self, files: list[str]) -> None:
        """Validate declared outputs before atomically publishing success."""
        folder = Path(self.folder).resolve()
        if "context.md" not in files:
            raise ValueError("完成存档前必须保存 context.md")
        inventory = []
        for relative in sorted(set(files)):
            path = _inside(folder, relative)
            if not path.is_file() or path.stat().st_size <= 0:
                raise ValueError("存档文件缺失或为空，不能标记下载完成")
            inventory.append({"path": relative.replace("\\", "/"), "size": path.stat().st_size})
        self.marker.update(status="complete", completed_at=_now(), files=inventory)
        atomic_write_text(folder / MARKER_NAME, json.dumps(self.marker, ensure_ascii=False, indent=2) + "\n")


def _candidate_dirs(root, platform, item_id, suffix):
    """Only enumerate author folders changed since the last complete inventory."""
    from . import config, db
    indexed = set()
    cutoff = None
    if root == Path(config.LIBRARY_ROOT).resolve() and Path(config.DB_PATH).is_file():
        with db.connect(existing=True) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='media_roots'").fetchone():
                row = conn.execute("SELECT id,last_scan_at FROM media_roots WHERE path_key=?",
                                   (os.path.normcase(str(root)),)).fetchone()
                if row and row["last_scan_at"]:
                    # Start time is conservative: an author may change during a long scan.
                    scan = conn.execute("""SELECT started_at FROM media_scans WHERE root_id=?
                        AND status='success' AND started_at<=? AND finished_at>=? ORDER BY started_at DESC LIMIT 1""",
                        (row["id"], row["last_scan_at"], row["last_scan_at"])).fetchone()
                    if scan:
                        cutoff = dt.datetime.fromisoformat(scan[0]).timestamp() - 2
                    indexed = {r[0] for r in conn.execute("""SELECT rel_dir FROM media_entries
                        WHERE root_id=? AND platform=? AND item_id=? AND availability='present'""",
                        (row["id"], platform, item_id)) if len(Path(r[0]).parts) == 2 and r[0].endswith(suffix)}
    # Windows returns directory mtimes in the root listing. No child listings for
    # unchanged authors. Unindexed roots, moves and interrupted downloads still work.
    with os.scandir(root) as authors:
        for author in authors:
            if author.name.startswith('.') or not author.is_dir(follow_symlinks=False):
                continue
            info = author.stat(follow_symlinks=False)
            if is_link(info) or config.is_library_data_path(Path(author.path)):
                continue
            if cutoff is not None and info.st_mtime < cutoff:
                for rel in indexed:
                    if Path(rel).parts[0] == author.name:
                        yield root / rel
            else:
                yield from (p for p in Path(author.path).iterdir() if p.name.endswith(suffix))


def begin_entry(root: str, author: str, date_prefix: str, platform: str,
                item_id: str, source_url: str = "", *, required_files=None,
                required_file_groups=None) -> ArchiveEntry:
    """Reuse the same post on retry, including a changed date or author label.

    Only versioned, matching entries are reused. Unmarked old archives remain
    untouched. A required group accepts one of several extensions for a media
    slot. The caller must finish with complete() after all required media.
    """
    if platform not in ("weibo", "douyin") or not _POST_ID.fullmatch(str(item_id)):
        raise ValueError("无法确定有效的平台内容 ID，已停止保存以避免覆盖其他内容")
    if not _DATE_PREFIX.fullmatch(date_prefix):
        raise ValueError("存档日期格式无效")
    from . import config
    item_id = str(item_id)
    root_path = Path(root).resolve()
    if config.is_library_data_path(root_path):
        raise ValueError("应用数据目录不能用来保存媒体")
    root_path.mkdir(parents=True, exist_ok=True)
    suffix = f"_{platform}_{item_id}"
    matches = []
    for entry_dir in _candidate_dirs(root_path, platform, item_id, suffix):
        if not entry_dir.is_dir() or is_link(entry_dir.lstat()):
            continue
        resolved = entry_dir.resolve()
        if not resolved.is_relative_to(root_path) or config.is_library_data_path(resolved):
            continue
        marker = read_manifest(entry_dir)
        if marker and marker.get("platform") == platform and marker.get("item_id") == item_id:
            matches.append((entry_dir, marker))
    if len(matches) > 1:
        raise ValueError("同一内容存在多个存档位置，请先检查冲突；未覆盖任何目录")
    if matches:
        folder, previous = matches[0]
        if previous.get("schema_version") != SCHEMA_VERSION:
            raise ValueError("存档标记版本不兼容，未覆盖已有数据")
        recorded_files = {item.get('path') for item in previous.get('files', []) if isinstance(item, dict)}
        if (entry_status(folder, verify_files=True) == "complete" and
                set(required_files or ()).issubset(recorded_files) and
                all(set(group) & recorded_files for group in (required_file_groups or ()))):
            return ArchiveEntry(folder, previous, True)
    else:
        folder = _inside(root_path, f"{_author_component(author)}/{date_prefix}{suffix}")
        if config.is_library_data_path(folder):
            raise ValueError("作者目录与应用数据目录冲突")
        if folder.exists():
            raise FileExistsError("目标目录已有未确认归属的数据，已停止保存")
        folder.mkdir(parents=True)
        previous = {}
    parsed = urlsplit(source_url)
    safe_url = urlunsplit((parsed.scheme, parsed.hostname or "", parsed.path, "", ""))
    marker = {
        "schema_version": SCHEMA_VERSION,
        "entry_id": previous.get("entry_id") or str(uuid.uuid4()),
        "platform": platform,
        "item_id": item_id,
        "source_url": safe_url,
        "status": "partial",
        "started_at": previous.get("started_at") or _now(),
        "updated_at": _now(),
        "attempt": int(previous.get("attempt", 0)) + 1,
        "files": [],
    }
    atomic_write_text(folder / MARKER_NAME, json.dumps(marker, ensure_ascii=False, indent=2) + "\n")
    return ArchiveEntry(folder, marker, False)
