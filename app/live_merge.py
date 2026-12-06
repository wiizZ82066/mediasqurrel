"""Shared FFmpeg probes, repair and the original daily-archive schema migration."""
from pathlib import Path
import re
import shutil
import subprocess
import time

from . import live_recorder


SCHEMA = """
ALTER TABLE live_recordings ADD COLUMN broadcast_started_at TEXT NOT NULL DEFAULT '';
ALTER TABLE live_recordings ADD COLUMN is_aggregate INTEGER NOT NULL DEFAULT 0;
ALTER TABLE live_recordings ADD COLUMN merged_into TEXT;
ALTER TABLE media_entries ADD COLUMN superseded_by TEXT;
CREATE INDEX live_record_merged ON live_recordings(merged_into);
CREATE TABLE live_day_merges (
 sub_id INTEGER NOT NULL, day TEXT NOT NULL, record_id TEXT,
 fingerprint TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
 retry_at TEXT NOT NULL DEFAULT '', PRIMARY KEY(sub_id,day)
);
UPDATE live_recordings SET error='直播连接提前结束，平台未确认下播；旧记录未保存更具体的连接原因'
 WHERE status='interrupted' AND reason='disconnect' AND error='';
"""


class _VideoProcessError(ValueError):
    """A completed FFmpeg command failed; cancellation is never recoverable."""


def _run(args, cancel, *, timeout=3600, disk_root=None):
    # Drain diagnostics to a temporary file, not an unbounded in-memory PIPE.
    import tempfile
    if cancel.is_set():
        raise ValueError('合并已中止，原始片段和上次合并结果保留')
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen([live_recorder.ffmpeg_exe(), '-hide_banner', '-nostdin', *args],
            stdout=subprocess.DEVNULL, stderr=errors, creationflags=live_recorder.CREATE_HIDDEN)
        deadline = time.monotonic() + timeout
        check_space_at = 0
        try:
            while process.poll() is None:
                if cancel.wait(.25) or time.monotonic() >= deadline:
                    raise ValueError('合并已中止，原始片段和上次合并结果保留')
                if disk_root and time.monotonic() >= check_space_at:
                    if shutil.disk_usage(disk_root).free < live_recorder.MIN_FREE:
                        raise ValueError('合并空间不足，已停止处理并保留原件')
                    check_space_at = time.monotonic() + 2
            if cancel.is_set():
                raise ValueError('合并已中止，原始片段和上次合并结果保留')
            if process.returncode:
                raise _VideoProcessError('视频合并或校验失败，原始片段保留，未替换媒体库内容')
            errors.seek(0)
            return errors.read(65536).decode('utf-8', errors='replace')
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)


def probe(path):
    result = subprocess.run([live_recorder.ffmpeg_exe(), '-hide_banner', '-nostdin', '-i', str(path)],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30, creationflags=live_recorder.CREATE_HIDDEN)
    text = result.stderr.decode('utf-8', errors='replace')
    match = re.search(r'Duration: (\d+):(\d+):([\d.]+)', text)
    video = re.search(r'Video: (\w+).*?, (\d{2,5}x\d{2,5})(?:[ ,])', text)
    audio = re.search(r'Audio: (\w+).*?, (\d+) Hz, ([^,\r\n]+)', text)
    if not match or not video:
        raise ValueError('无法确认片段时长或编码，未合并原件')
    duration = int(match[1])*3600 + int(match[2])*60 + float(match[3])
    return duration, (video.groups(), audio.groups() if audio else None)


def _verify_video(path, cancel):
    _run(['-v','error','-xerror','-threads','2','-i',str(path),'-map','0:v:0','-map','0:a:0?',
          '-threads','2','-fps_mode','passthrough','-enc_time_base','demux','-f','null','-'], cancel)


def repair_video(source, destination, cancel):
    """Create a strictly verified derivative; retain source timestamps and bytes.

    Interrupted live streams can contain damaged frames even after a successful
    remux. Decode with FFmpeg's recovery and encode a clean browser-compatible
    file. This cannot restore missing pictures; callers must expose that gap.
    """
    source, destination = Path(source), Path(destination)
    if source.resolve() == destination.resolve() or destination.exists() or destination.is_symlink():
        raise ValueError('修复输出已存在或与原件相同，未覆盖文件')
    expected, _ = probe(source)
    if shutil.disk_usage(destination.parent).free < source.stat().st_size * 1.1 + live_recorder.MIN_FREE:
        raise ValueError('修复空间不足，原件保留')
    try:
        _run(['-v','error','-n','-fflags','+discardcorrupt','-err_detect','ignore_err',
              '-copyts','-start_at_zero','-threads','2','-i',str(source),'-map','0:v:0','-map','0:a:0?',
              '-c:v','libx264','-preset','veryfast','-crf','18','-threads','2',
              '-pix_fmt','yuv420p','-fps_mode','passthrough','-enc_time_base','demux',
              '-c:a','aac','-b:a','192k','-map_metadata','-1','-movflags','+faststart',
              '-f','mp4',str(destination)], cancel, timeout=max(3600, expected*4), disk_root=destination.parent)
        measured, _ = probe(destination)
        if abs(measured - expected) > 2:
            raise ValueError('修复后时间轴变化超过 2 秒，原件保留，未切换索引')
        _verify_video(destination, cancel)
        return measured
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
