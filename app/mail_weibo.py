"""Fit one complete Weibo post into one SMTP envelope. Originals are read-only."""
import math
from pathlib import Path
import subprocess

from . import live_merge
from .mail_media import Attachment


class PreparationStopped(Exception):
    pass


def payload_size(size):
    # SMTP policy encodes 57 source bytes as 76 base64 characters followed by CRLF.
    return 4 * ((size + 2) // 3) + 2 * ((size + 56) // 57)


def _check_stop(stop):
    if stop.is_set():
        raise PreparationStopped


def _is_motion(part):
    if part.mime.startswith('video/'):
        return True
    if part.path.suffix.lower() in ('.gif', '.webp', '.png'):
        from PIL import Image
        with Image.open(part.path) as source:
            return getattr(source, 'is_animated', False)
    return False


def _video_copy(part, target, dest, stop):
    duration, (_, audio) = live_merge.probe(part.path)
    if duration <= 0:
        raise ValueError('无法读取视频时长。')
    bitrate = int(8 * target * .88 / duration)
    audio_rate = min(96000, max(24000, bitrate // 8))
    video_rate = min(8000000, max(64000, bitrate - (audio_rate if audio else 0)))
    side = 1280 if video_rate >= 1200000 else 720 if video_rate >= 350000 else 360
    scale = (f"scale=w='min({side},iw)':h='min({side},ih)':"
             'force_original_aspect_ratio=decrease:force_divisible_by=2')
    live_merge._run(['-loglevel', 'error', '-xerror', '-protocol_whitelist', 'file', '-threads', '2',
                     '-i', str(part.path), '-map', '0:v:0', '-map', '0:a:0?', '-map_metadata', '-1',
                     '-filter_threads', '1', '-vf', scale, '-c:v', 'libx264', '-threads', '2',
                     '-preset', 'veryfast', '-crf', '22', '-maxrate', str(video_rate),
                     '-bufsize', str(2 * video_rate), '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', str(audio_rate),
                     '-movflags', '+faststart', str(dest)], stop, timeout=300)
    return Attachment(dest, f'{part.name}（邮件版）.mp4', 0, dest.stat().st_size, 'video/mp4')


def _image_copy(part, target, dest, stop):
    from PIL import Image, ImageOps
    with Image.open(part.path) as source:
        if getattr(source, 'is_animated', False):
            raise ValueError('动图需要保留动态内容。')
        source.thumbnail((2560, 2560), Image.Resampling.LANCZOS)
        image = ImageOps.exif_transpose(source)
        transparent = 'A' in image.getbands() or 'transparency' in image.info
        image = image.convert('RGBA' if transparent else 'RGB')
    fmt, ext = ('WEBP', 'webp') if transparent else ('JPEG', 'jpg')
    for _ in range(6):
        _check_stop(stop)
        image.save(dest, format=fmt, quality=85)
        size = dest.stat().st_size
        if size <= target or max(image.size) <= 128:
            break
        factor = max(128 / max(image.size), min(.85, .9 * math.sqrt(target / size)))
        image.thumbnail(tuple(max(1, round(n * factor)) for n in image.size), Image.Resampling.LANCZOS)
    return Attachment(dest, f'{part.name}（邮件版）.{ext}', 0, size, f'image/{fmt.lower()}')


def fit_attachments(originals, limit, scratch, wire_size, stop):
    """Measure actual MIME framing. Only replace enough media to make the whole post fit."""
    parts = list(originals)
    _check_stop(stop)
    if wire_size(parts, False) <= limit:
        return parts, False
    motion, images = [], []
    for i, part in enumerate(parts):
        try:
            if _is_motion(part):
                motion.append(i)
            elif part.mime.startswith('image/'):
                images.append(i)
        except (OSError, ValueError):
            continue  # A file we cannot convert can still travel intact.
    scratch = Path(scratch)
    for indexes, make_copy, suffix in ((motion, _video_copy, '.mp4'), (images, _image_copy, '.image')):
        indexes.sort(key=lambda i: originals[i].size, reverse=True)
        original_bytes = sum(originals[i].size for i in indexes)
        if not original_bytes:
            continue
        excess = wire_size(parts, True) - limit
        pool = max(0, original_bytes - math.ceil(excess * 57 / 78) - 128 * len(indexes))
        for attempt, fraction in enumerate((1, .5)):
            for i in indexes:
                _check_stop(stop)
                original = originals[i]
                target = max(1, int(pool * fraction * original.size / original_bytes))
                if parts[i].size <= target:
                    continue
                dest = scratch / f'preview-{i}-{attempt}{suffix}'
                try:
                    copy = make_copy(original, target, dest, stop)
                except (OSError, ValueError, subprocess.SubprocessError):
                    _check_stop(stop)
                    dest.unlink(missing_ok=True)
                    continue
                if not 0 < copy.size < parts[i].size:
                    dest.unlink(missing_ok=True)
                    continue
                if parts[i].path != original.path:
                    parts[i].path.unlink()
                parts[i] = copy
                if wire_size(parts, True) <= limit:
                    return parts, True
            if pool == 0:
                break
    raise ValueError('整条微博仍无法装进一封邮件。请检查原文件、临时空间和邮箱容量后重试；完整作品已保存在媒体库。')
