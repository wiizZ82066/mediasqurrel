"""Small, opt-in progress protocol shared by downloader subprocesses."""
import json
import math
import os
import re
import time

PREFIX = "__MS_PROGRESS__"
MEDIA_NAMES = {"photo": ("张", "图片"), "live": ("张", "Live 图"),
              "video": ("个", "视频"), "cover": ("张", "封面")}


def parse_progress(line: str):
    if not line.startswith(PREFIX) or len(line) > 4096:
        return None
    try:
        value = json.loads(line[len(PREFIX):])
        if not isinstance(value, dict) or not isinstance(value.get("label"), str):
            return None
        result = {"label": value["label"][:160], "percent": None}
        percent = value.get("percent")
        if percent is not None:
            if type(percent) not in (int, float) or not math.isfinite(percent):
                return None
            # A subprocess cannot declare the task successful before it exits.
            result["percent"] = min(99, max(0, percent))
        for key in ("completed", "total", "bytes_done", "bytes_total"):
            number = value.get(key)
            if type(number) is int and 0 <= number <= 2**53 - 1:
                result[key] = number
        if value.get("unit") in ("个文件", "条内容"):
            result["unit"] = value["unit"]
        media = value.get("media")
        if isinstance(media, dict):
            counts = {}
            for kind in MEDIA_NAMES:
                item = media.get(kind)
                if not isinstance(item, dict):
                    continue
                done, total = item.get("completed"), item.get("total")
                if type(done) is int and type(total) is int and 0 <= done <= total <= 2**53 - 1 and total:
                    counts[kind] = {"completed": done, "total": total}
            if counts:
                result["media"] = counts
        author = value.get("author")
        if isinstance(author, str) and author.strip():
            result["author"] = " ".join(author.split())[:160]
        identity = value.get("author_id")
        if isinstance(identity, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", identity):
            result["author_id"] = identity
        if value.get("reused") is True:
            result["reused"] = True
        return result
    except (ValueError, TypeError):
        return None


class PendingMediaTransfer:
    """Report bytes now; the caller counts the media once all its parts are saved."""
    def __init__(self, progress):
        self.progress = progress

    def start_file(self, length):
        self.progress.start_file(length)

    def advance(self, size):
        self.progress.advance(size)

    def finish_file(self):
        pass


class DownloadProgress:
    def __init__(self, total=0, *, media=None, author=None, author_id=None):
        self.enabled = os.environ.get("MS_PROGRESS") == "1"
        self.media = {kind: {"completed": 0, "total": count}
                      for kind, count in (media or {}).items() if count > 0}
        self.total = sum(item["total"] for item in self.media.values()) if media is not None else total
        self.author = author
        self.author_id = author_id
        self.kind = None
        self.transfer_label = None
        self.reused = False
        self.completed = 0
        self.bytes_done = 0
        self.bytes_total = None
        self.label = "正在下载文件"
        self.last_emit = 0.0

    def _emit(self, percent=None, force=False):
        if not self.enabled:
            return
        now = time.monotonic()
        if not force and now - self.last_emit < 0.2:
            return
        self.last_emit = now
        value = {
            "label": self.label, "percent": percent,
            "completed": self.completed, "total": self.total or None,
            "unit": "个文件", "bytes_done": self.bytes_done,
            "bytes_total": self.bytes_total,
        }
        if self.author:
            value["author"] = self.author[:160]
        if self.author_id:
            value["author_id"] = self.author_id
        if self.reused:
            value["reused"] = True
            value.pop("total")
        elif self.media:
            value["media"] = self.media
        print(PREFIX + json.dumps(value, ensure_ascii=False), flush=True)

    def existing_archive(self):
        self.reused = True
        self.stage("已核验本地存档")

    def select(self, kind, index=None, *, part=""):
        self.kind = kind
        unit, name = MEDIA_NAMES[kind]
        counts = self.media[kind]
        if index is None:
            index = counts["completed"] + 1
        item = f"第 {index} {unit}{name}" if counts["total"] > 1 else name
        self.transfer_label = f"正在下载{item}{part}"
        self.stage(self.transfer_label)

    def stage(self, label):
        self.label = label
        self.bytes_done = 0
        self.bytes_total = None
        self._emit(force=True)

    def start_file(self, content_length=None):
        # Retried URLs start a fresh transfer; their bytes are not double counted.
        self.bytes_done = 0
        try:
            self.bytes_total = max(0, int(content_length)) or None
        except (TypeError, ValueError):
            self.bytes_total = None
        self.label = self.transfer_label or f"正在下载第 {self.completed + 1} / {self.total} 个文件"
        self._emit(self._percent(), force=True)

    def _percent(self):
        if not self.total or not self.bytes_total:
            return None
        fraction = min(1, self.bytes_done / self.bytes_total)
        return min(99, (self.completed + fraction) * 100 / self.total)

    def advance(self, size):
        self.bytes_done += size
        self._emit(self._percent())

    def finish_file(self):
        self.completed += 1
        if self.kind:
            self.media[self.kind]["completed"] += 1
        self._emit(min(99, self.completed * 100 / self.total) if self.total else None,
                   force=True)
