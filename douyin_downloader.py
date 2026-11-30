"""抖音视频/日常/图集下载器（默认 Playwright；媒体由本机保存）。

用法:
    python douyin_downloader.py <作品URL|v.douyin.com短链|分享文案> [-o 输出根目录]

流程:
    1. 打开作品页，读取匹配作品的详情接口或公开的页面数据
    2. 视频保存 mp4 和官方封面，图集按原帖顺序保存图片及 Live 图的封面和动态片段
    3. 在独立作品目录生成 context.md 与完整性清单 entry.json

-o/--out 不传时使用配置中的独立媒体库根目录。
"""
import json
from http.client import HTTPException as HTTPTransferError
import os
import re
import sys
import time
import tempfile
import urllib.request
import warnings
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError, ValueError):
        pass

import requests
from app.progress import DownloadProgress, PendingMediaTransfer
from app import config
from app.archive import atomic_output, atomic_write_text, begin_entry
from app.douyin_content import (album_images, content_id, image_motion_sources, image_source_urls, is_album,
                               is_douyin_url, media_urls, source_url, video_source_urls)
from app.platform_errors import PlatformAccessError
from app.douyin_page import detail_from_scripts

# 统一浏览器引擎（app/browser.py；脚本独立运行时按相对路径加载）
try:
    from app.browser import XHRHunter, get_ua, launch_chrome, stealth_context, sync_playwright
except ImportError:
    import importlib.util
    _spec = importlib.util.spec_from_file_location(
        "_ms_browser", os.path.join(os.path.dirname(os.path.abspath(__file__)), "app", "browser.py")
    )
    _mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    XHRHunter, launch_chrome, stealth_context, sync_playwright = (
        _mod.XHRHunter, _mod.launch_chrome, _mod.stealth_context, _mod.sync_playwright
    )
    get_ua = _mod.get_ua

# 保留 BASE 供旧调用者读取；实际 CLI 默认值每次从配置获取。
BASE = config.LIBRARY_ROOT

# UA 按需惰性生成（browserforge 随机真实 Chrome UA），不再写死
_UA_CACHE = None


def _ua() -> str:
    global _UA_CACHE
    if not _UA_CACHE:
        _UA_CACHE = get_ua()
    return _UA_CACHE


def sanitize(s: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", str(s)).strip().strip(".")
    return s or "untitled"


_URL_RE = re.compile(r"https?://[A-Za-z0-9./?=&_%:@+~#-]+")
_IMAGE_SUFFIXES = ('.jpg', '.png', '.webp', '.gif')


def extract_douyin_url(text: str) -> str | None:
    """从分享文案里提取第一个抖音链接。"""
    for u in _URL_RE.findall(text.replace(r'\://', '://')):
        candidate = u.rstrip(".,;:!?。，；：！？")
        if is_douyin_url(candidate):
            return candidate
    return None


def extract_video_id(url: str) -> str | None:
    """Compatibility name: both video and note URLs identify a post."""
    return content_id(url)


def resolve_to_video_url(raw: str) -> str:
    """Compatibility name: retain note URLs, including short-link redirects."""
    return resolve_douyin_link(raw)[0]


def _share_author(url):
    """Keep only the author hint; never retain device IDs or share credentials."""
    try:
        query = parse_qs(urlsplit(url).query, max_num_fields=100)
        text = (query.get('activity_info') or [''])[0]
        if len(text) > 16384:
            return ''
        activity = json.loads(text)
        author = str(activity.get('social_author_id') or '') if isinstance(activity, dict) else ''
        return author if re.fullmatch(r'[0-9]{1,30}', author) else ''
    except (ValueError, TypeError, RecursionError):
        return ''


def resolve_douyin_link(raw: str) -> tuple[str, str]:
    """Resolve once, retaining the author needed by the mobile daily endpoint."""
    url = extract_douyin_url(raw)
    if not url:
        raise ValueError("未找到抖音链接")
    author = ''
    for _ in range(6):
        author = _share_author(url) or author
        vid = extract_video_id(url)
        if vid:
            kind = 'note' if any(f'/{kind}/' in urlsplit(url).path for kind in ('note', 'slides')) else 'video'
            return f"https://www.douyin.com/{kind}/{vid}", author
        # Check each redirect before following it; never fetch an unrelated host.
        try:
            with requests.get(url, headers={"User-Agent": _ua()}, allow_redirects=False,
                              stream=True, timeout=30) as response:
                if response.status_code not in (301, 302, 303, 307, 308):
                    break
                target = urljoin(url, response.headers.get('Location', ''))
        except requests.RequestException:
            raise ValueError('抖音分享链接解析失败，请检查网络后重试') from None
        if not is_douyin_url(target) or target == url:
            break
        url = target
    raise ValueError('无法从分享链接解析出作品 ID，请复制完整的视频或图文作品链接')


def _attach_dy_cookies(ctx):
    """注入本地保存的抖音登录态（若存在）。"""
    try:
        try:
            from app.douyin_auth import attach_cookies
        except ImportError:
            import importlib.util as ilu
            # 源码运行在脚本目录；frozen 后端在 PyInstaller 资源目录
            for base in (config.RESOURCE_DIR, getattr(sys, "_MEIPASS", "")):
                if not base:
                    continue
                p = os.path.join(base, "app", "douyin_auth.py")
                if os.path.isfile(p):
                    s = ilu.spec_from_file_location("_dy_auth", p)
                    m = ilu.module_from_spec(s)
                    s.loader.exec_module(m)
                    attach_cookies = m.attach_cookies
                    break
            else:
                return
        attach_cookies(ctx)
    except Exception:
        pass  # 无登录态时静默跳过


def _fetch_aweme_detail_once(url: str) -> dict | None:
    """Return matching detail as soon as it arrives; do not sleep six extra seconds."""
    from playwright.sync_api import Error as BrowserError
    expected = content_id(url)
    with sync_playwright() as p:
        browser = launch_chrome(p, headless=True)
        try:
            ctx = stealth_context(browser)
            _attach_dy_cookies(ctx)
            page = ctx.new_page()
            hunter = XHRHunter(r"aweme/v1/web/aweme/detail").attach(page)
            response = page.goto(url, wait_until="domcontentloaded", timeout=60000,
                                 referer="https://www.google.com/")
            if response is not None:
                _check_access_status(response.status)
            # Hydration can request the detail well after DOMContentLoaded.
            # Wait within one bounded page session; access errors still stop.
            deadline = time.monotonic() + max(6, min(30, int(os.environ.get('MS_DOWNLOAD_TIMEOUT', '120'))))
            checked = 0
            next_page_check = 0
            while True:
                hits = hunter.results
                for hit in hits[checked:]:
                    _check_access_status(hit.get('status'))
                    try:
                        payload = json.loads(hit['body'])
                    except (ValueError, TypeError):
                        raise PlatformAccessError('抖音详情未返回有效数据，请检查登录或平台验证', 'invalid_response', platform='douyin') from None
                    if not isinstance(payload, dict) or payload.get('status_code', 0) not in (0, '0'):
                        raise PlatformAccessError('抖音未允许读取作品详情，请检查登录或平台验证', platform='douyin')
                    detail = payload.get('aweme_detail')
                    if isinstance(detail, dict) and str(detail.get('aweme_id')) == expected:
                        return detail
                    filtered = payload.get('filter_detail')
                    if isinstance(filtered, dict) and str(filtered.get('aweme_id')) == expected:
                        if filtered.get('filter_reason') == 'story_25_filter':
                            raise PlatformAccessError('此内容是限时日常，电脑版不提供详情', 'story_web_unsupported', platform='douyin')
                        raise PlatformAccessError('此作品当前不可读取，请检查作品可见性和登录状态', 'content_unavailable', platform='douyin')
                checked = len(hits)
                if time.monotonic() >= next_page_check:
                    try:
                        scripts = page.locator('script').evaluate_all("""nodes => {
                            const result = []; let total = 0;
                            for (const node of nodes) {
                                const text = (node.textContent || '').trimStart();
                                if (node.id !== 'RENDER_DATA' && !text.startsWith('self.__pace_f.push(')) continue;
                                total += text.length;
                                if (total > 8 * 1024 * 1024) return null;
                                result.push(text);
                            }
                            return result;
                        }""")
                    except BrowserError as error:
                        # A redirect can destroy this context while the detail
                        # response is still being delivered. Read that response
                        # on the next tick within the original time limit.
                        if 'Execution context was destroyed' not in str(error):
                            raise
                        scripts = []
                    if scripts is None:
                        raise PlatformAccessError('抖音页面数据过大，已停止解析', 'invalid_response', platform='douyin')
                    detail = detail_from_scripts(scripts, expected)
                    if detail:
                        return detail
                    next_page_check = time.monotonic() + .5
                if time.monotonic() >= deadline:
                    break
                page.wait_for_timeout(200)
        finally:
            browser.close()
    raise PlatformAccessError('未收到此作品的完整详情，请检查作品可见性、登录或平台验证后重试', 'invalid_response', platform='douyin')


def _check_access_status(status):
    if status in (401, 403, 429):
        reason = {401: 'login_required', 403: 'risk_control', 429: 'rate_limited'}[status]
        raise PlatformAccessError('抖音请求被拒绝，请检查登录、平台验证或限流状态后手动重试', reason, platform='douyin')
    if status is not None and status >= 500:
        raise PlatformAccessError('抖音暂时无法返回作品详情，请稍后重试', 'platform_error', platform='douyin')


def fetch_aweme_detail(url: str, *, author_uid: str = '') -> dict:
    """Browser remains default; an optional adapter never bypasses access errors."""
    from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout
    channel = os.environ.get('MS_DOUYIN_DETAIL_CHANNEL', 'browser')
    if channel not in ('browser', 'catbus'):
        raise ValueError('抖音解析方式无效')
    started = time.monotonic()
    if channel == 'catbus':
        from app.douyin_detail_adapter import fetch_detail
        try:
            detail = fetch_detail(content_id(url), timeout=max(10, min(120, int(os.environ.get('MS_DOWNLOAD_TIMEOUT', '120')))))
            print(f'详情解析完成：实验性接口，耗时 {time.monotonic() - started:.2f} 秒', flush=True)
            return detail
        except PlatformAccessError as error:
            if not error.fallback_allowed:
                raise
            print('实验性接口尚不可用，本次使用浏览器解析；可在设置中恢复默认方式', flush=True)
    last_err = None
    for attempt in range(1 + max(0, min(5, int(os.environ.get('MS_DOWNLOAD_RETRIES', '2'))))):
        if attempt:
            time.sleep(3)  # Only transport timeouts/errors are retried.
            print(f"[*] 第 {attempt + 1} 次尝试（{url.split('/')[-1][:24]}）…")
        try:
            detail = _fetch_aweme_detail_once(url)
        except PlatformAccessError as error:
            if error.reason == 'story_web_unsupported':
                from app.douyin_story import fetch_story_detail
                print('检测到限时日常，正在使用已保存的抖音登录态读取…', flush=True)
                detail = fetch_story_detail(content_id(url), author_uid,
                                            timeout=max(10, min(60, int(os.environ.get('MS_DOWNLOAD_TIMEOUT', '120')))))
                print(f'日常详情解析完成，耗时 {time.monotonic() - started:.2f} 秒', flush=True)
                return detail
            if not error.retryable:
                raise
            last_err = error
            continue
        except BrowserTimeout:
            last_err = PlatformAccessError('浏览器读取抖音作品超时，请检查网络后重试', 'timeout', platform='douyin')
            continue
        except BrowserError:
            last_err = PlatformAccessError('浏览器无法读取抖音作品，请检查浏览器环境和网络', 'network_error', platform='douyin')
            continue
        if detail:
            print(f'详情解析完成：浏览器，耗时 {time.monotonic() - started:.2f} 秒', flush=True)
            return detail
        raise PlatformAccessError('未捕获到抖音详情，已停止重试，请检查平台验证', 'invalid_response', platform='douyin')
    raise last_err from None


def download(url: str, dest: str, progress=None, *, minimum_frames=1) -> int:
    attempts = 1 + max(0, min(5, int(os.environ.get('MS_DOWNLOAD_RETRIES', '2'))))
    for attempt in range(attempts):
        try:
            return _download_once(url, dest, progress, minimum_frames)
        except Exception:
            if attempt == attempts - 1:
                raise
            time.sleep(min(attempt + 1, 3))


def download_video(sources, dest, progress, *, minimum_frames=1):
    preferred, fallback = sources
    for url in preferred + fallback:
        try:
            size = download(url, dest, progress=progress, minimum_frames=minimum_frames)
        except Exception:
            print('视频地址不可用，尝试下一个地址', flush=True)
            continue
        if url in fallback:
            print('无水印播放源不可用，已使用普通下载源（可能含水印）', flush=True)
        return size
    raise RuntimeError('全部视频直链下载或校验失败，存档保持未完成，可重试')


def _download_once(url: str, dest: str, progress=None, minimum_frames=1) -> int:
    with atomic_output(dest) as temporary:
        _transfer(url, temporary, progress)
        if Path(dest).suffix.lower() == '.mp4':
            _validate_video(temporary, minimum_frames)
    if progress:
        progress.finish_file()
    return os.path.getsize(dest)


def _validate_video(path, minimum_frames=1):
    """Reject error pages and unplayable responses before publishing a video."""
    from app.image_processing import cv2
    with open(path, 'rb') as stream:
        header = stream.read(12)
    if len(header) < 12 or header[4:8] != b'ftyp':
        raise ValueError('视频地址未返回有效 MP4，尝试其他播放源')
    capture = cv2.VideoCapture(str(path))
    try:
        for _ in range(minimum_frames):
            valid, frame = capture.read()
            if not valid or frame is None:
                raise ValueError('可解码视频帧不足，尝试其他播放源')
    finally:
        capture.release()


def _transfer(url, temporary, progress=None):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": _ua(), "Referer": "https://www.douyin.com/"},
    )
    with urllib.request.urlopen(req, timeout=max(10, min(600, int(os.environ.get('MS_DOWNLOAD_TIMEOUT', '120'))))) as resp, open(temporary, "wb") as f:
        if progress:
            progress.start_file(resp.headers.get("Content-Length"))
        written = 0
        while True:
            chunk = resp.read(1 << 16)
            if not chunk:
                break
            f.write(chunk)
            written += len(chunk)
            if progress:
                progress.advance(len(chunk))
        length = resp.headers.get("Content-Length")
        if not written or (length and length.isdigit() and written != int(length)):
            raise ValueError("下载内容为空或长度不完整")


def _image_extension(path):
    """Check actual image bytes before publishing a correctly named media file."""
    from PIL import Image
    extensions = {'JPEG': '.jpg', 'PNG': '.png', 'WEBP': '.webp', 'GIF': '.gif'}
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        with Image.open(path) as picture:
            extension = extensions.get(picture.format)
            if extension is None:
                raise ValueError('图片格式暂不支持，尝试其他图片地址')
            picture.verify()
        with Image.open(path) as picture:
            picture.load()  # JPEG verify alone does not detect truncated pixel data.
    return extension


def download_image(urls, base, progress=None, *, fallback_urls=()):
    """Try each candidate; failures never count as a completed image."""
    base = Path(base)
    base.parent.mkdir(parents=True, exist_ok=True)
    attempts = 1 + max(0, min(5, int(os.environ.get('MS_DOWNLOAD_RETRIES', '2'))))
    for url in urls:
        for attempt in range(attempts):
            fd, temporary = tempfile.mkstemp(prefix='.' + base.name + '.', suffix='.part', dir=base.parent)
            os.close(fd)
            try:
                _transfer(url, temporary, progress)
                destination = base.with_suffix(_image_extension(temporary))
                with open(temporary, 'r+b') as stream:
                    os.fsync(stream.fileno())
                os.replace(temporary, destination)
                if progress:
                    progress.finish_file()
                if url in fallback_urls:
                    print('未能获取无水印图片，已使用普通下载源（可能含水印）', flush=True)
                return destination
            except (OSError, ValueError, Warning, SyntaxError, HTTPTransferError):
                if attempt + 1 < attempts:
                    time.sleep(min(attempt + 1, 3))
            finally:
                Path(temporary).unlink(missing_ok=True)
        print('图片地址不可用，正在尝试备用地址…', flush=True)
    raise RuntimeError('图片所有候选地址均下载或校验失败；存档保持未完成，可重试') from None


def parse_args(argv: list[str]) -> tuple[str, str]:
    """拆出 (分享文案/链接, 输出根目录)。

    分享文案里可能有空格、& 等字符，所以除 -o/--out 及其取值之外的参数一律原样拼回文案；
    不传 -o 时使用配置的媒体库根；显式输出目录保持兼容。
    """
    text_parts: list[str] = []
    out_root = config.LIBRARY_ROOT
    index = 0
    while index < len(argv):
        item = argv[index]
        if item in ("-o", "--out"):
            if index + 1 >= len(argv):
                print(f"{item} 后面要跟一个输出目录")
                sys.exit(1)
            out_root = os.path.abspath(argv[index + 1])
            index += 2
            continue
        if item.startswith("--out="):
            out_root = os.path.abspath(item.split("=", 1)[1])
            index += 1
            continue
        text_parts.append(item)
        index += 1
    return " ".join(text_parts).strip(), out_root


def main() -> None:
    raw, out_root = parse_args(sys.argv[1:])
    if not raw:
        print("用法: python douyin_downloader.py <作品URL|v.douyin.com短链|分享文案> [-o 输出根目录]")
        sys.exit(1)
    try:
        url, author_uid = resolve_douyin_link(raw)
    except ValueError as e:
        print(e)
        sys.exit(1)
    print("解析到:", url, flush=True)

    try:
        ad = fetch_aweme_detail(url, author_uid=author_uid)
        save_content(ad, out_root)
    except PlatformAccessError as error:
        print(f'下载未完成：{error}', flush=True)
        sys.exit(1)


def save_content(ad: dict, out_root: str) -> str:
    """Save a single resolved post; separate from network extraction for testing."""
    if is_album(ad):
        return _save_album(ad, out_root)
    nickname = ad["author"]["nickname"]
    aweme_id = str(ad["aweme_id"])
    desc = (ad.get("desc") or "").strip()
    create_time = ad.get("create_time")
    video = ad.get("video") or {}
    cover_urls = list(dict.fromkeys(media_urls(video.get('origin_cover')) + media_urls(video.get('cover'))))
    progress = DownloadProgress(media={'video': 1, 'cover': int(bool(cover_urls))},
                                author=nickname, author_id=ad["author"].get("sec_uid"))
    progress.stage('正在核对本地存档…')
    preferred_urls, fallback_urls = video_source_urls(video)
    urls = preferred_urls + fallback_urls

    if not urls:
        print("没有可用的视频直链")
        raise RuntimeError("没有可用的视频直链")

    title_field = re.sub(r"\s+", " ", desc).strip() if desc else "（无文案）"
    t = time.localtime(create_time) if create_time else time.localtime()
    pub_time = time.strftime("%y-%m-%d %H:%M", t) if create_time else "未知"
    ts = time.strftime("%Y-%m-%d-%H-%M", t)

    archive = begin_entry(out_root, sanitize(nickname), ts, "douyin", aweme_id,
                          f"https://www.douyin.com/video/{aweme_id}")
    out_dir = archive.folder
    print("保存目录:", out_dir)
    if archive.existing_complete:
        progress.existing_archive()
        print("此内容已有完整存档，已校验文件清单")
        return out_dir
    out_path = os.path.join(out_dir, aweme_id + ".mp4")
    files = ["context.md", aweme_id + ".mp4"]

    print('优先下载平台播放源，避免使用带水印的下载副本', flush=True)
    progress.select('video')
    size = download_video((preferred_urls, fallback_urls), out_path, progress)
    print("下载完成:", out_path, f"({size} bytes)")

    # 下载官方封面（origin_cover 优先，比抽帧质量高；供媒体库卡片使用）
    if cover_urls:
        progress.select('cover')
        cover_path = os.path.join(out_dir, aweme_id + "_cover.jpg")
        for cover_url in cover_urls:
            try:
                download(cover_url, cover_path, progress=progress)
                print("官方封面已保存:", cover_path)
                files.append(aweme_id + "_cover.jpg")
                break
            except Exception:
                print("封面地址不可用，尝试下一个地址")
        else:
            raise RuntimeError("官方封面下载失败，存档保持未完成，可重试") from None

    progress.stage("正在保存正文与整理文件…")
    context = (
        "# 抖音内容\n\n"
        f"- **作者**: {nickname}\n"
        f"- **作者UID**: {ad['author'].get('uid', '')}\n"
        f"- **作者sec_uid**: {ad['author'].get('sec_uid', '')}\n"
        f"- **原文链接**: https://www.douyin.com/video/{aweme_id}\n"
        f"- **发布时间**: {pub_time}\n"
        + ('- **内容类型**: 日常视频\n' if ad.get('is_story') else '') +
        f"- **视频标题**: {title_field}\n"
        f"- **视频文件**: {aweme_id}.mp4\n"
        + (f"- **封面文件**: {aweme_id}_cover.jpg\n" if cover_urls else "")
    )
    ctx_path = os.path.join(out_dir, "context.md")
    atomic_write_text(ctx_path, context)
    print("context.md 已生成:", ctx_path)
    archive.complete(files)
    return out_dir


def _save_album(ad, out_root):
    author = ad.get('author') or {}
    nickname = author.get('nickname')
    if not isinstance(nickname, str) or not nickname.strip():
        raise ValueError('图集作者资料缺失，无法建立存档')
    canonical = source_url(ad)
    identity = str(ad['aweme_id'])
    created = ad.get('create_time')
    date = time.localtime(created) if created else time.localtime()
    published = time.strftime('%y-%m-%d %H:%M', date) if created else '未知'
    images = ad.get('images')
    motions = [image_motion_sources(image) for image in images] if isinstance(images, list) else []
    stems, clips, poster_groups = [], [], []
    for index, motion in enumerate(motions, 1):
        live_stem = f'live/live{index:04d}'
        still_stem = f'photo/img{index:04d}'
        if motion is not None:
            stems.append(live_stem)
            clips.append(live_stem + '.mp4')
            poster_groups.append([live_stem + ext for ext in _IMAGE_SUFFIXES])
        else:
            stems.append(still_stem)
            # A less detailed response must also accept an already verified Live for this slot.
            poster_groups.append([path + ext for path in (still_stem, live_stem) for ext in _IMAGE_SUFFIXES])
    progress = DownloadProgress(media={'photo': len(motions) - len(clips), 'live': len(clips)},
                                author=nickname, author_id=author.get('sec_uid'))
    progress.stage('正在核对本地存档…')
    archive = begin_entry(out_root, sanitize(nickname), time.strftime('%Y-%m-%d-%H-%M', date),
                          'douyin', identity, canonical, required_files=clips, required_file_groups=poster_groups)
    folder = Path(archive.folder)
    print('保存目录:', archive.folder, flush=True)
    if archive.existing_complete:
        if not motions:
            raise ValueError('图集没有返回图片列表，无法核对已存媒体')
        progress.existing_archive()
        print('此内容已有完整存档，已校验文件清单')
        return archive.folder
    text = str(ad.get('desc') or '').strip()
    title = re.sub(r'\s+', ' ', text).strip() or '（无文案）'
    # Keep the legacy title field for existing context.md readers and searches.
    context = ('# 抖音内容\n\n'
               f'- **作者**: {nickname}\n'
               f'- **作者UID**: {author.get("uid", "")}\n'
               f'- **作者sec_uid**: {author.get("sec_uid", "")}\n'
               f'- **原文链接**: {canonical}\n'
               f'- **发布时间**: {published}\n'
               f'- **内容类型**: {"日常图集" if ad.get("is_story") else "图集"}\n'
               f'- **视频标题**: {title}\n')
    atomic_write_text(folder / 'context.md', context)
    candidates = album_images(ad)  # Missing one image is an error, never silently skip.
    for index, motion in enumerate(motions, 1):
        if motion is not None and not any(motion):
            raise ValueError(f'图集第 {index} 张是 Live 图，但没有返回动态视频地址，存档未完成')
    files = ['context.md']
    posters, gallery = [], []
    for index, urls in enumerate(candidates, 1):
        stem, motion = stems[index - 1], motions[index - 1]
        base = folder / stem
        if base.parent.resolve() != base.parent:
            raise ValueError('图集媒体目录不能指向其他位置')
        _, fallback_urls = image_source_urls(images[index - 1])
        kind = 'live' if motion is not None else 'photo'
        progress.select(kind, part='的封面' if motion is not None else '')
        poster_progress = PendingMediaTransfer(progress) if motion is not None else progress
        image = download_image(urls, base, poster_progress, fallback_urls=fallback_urls)
        relative = image.relative_to(folder).as_posix()
        posters.append(relative)
        files.append(relative)
        if motion is not None:
            clip = stem + '.mp4'
            progress.select('live', part='的动态视频')
            download_video(motion, folder / clip, progress, minimum_frames=2)
            files.append(clip)
            gallery.append(clip)
        else:
            gallery.append(relative)
        print(f'图集图片 {index}/{len(candidates)} 已保存: {relative}', flush=True)
        # On a retry a CDN may serve a different image format. Remove only this
        # slot's older generated variants after its replacement is verified.
        for ext in _IMAGE_SUFFIXES:
            old = image.with_suffix(ext)
            if old != image:
                old.unlink(missing_ok=True)
        atomic_write_text(folder / 'context.md', context + '- **图片文件**: ' + ', '.join(posters) + '\n')
    if clips:
        atomic_write_text(folder / 'context.md', context + '- **图片文件**: ' + ', '.join(posters)
                          + '\n- **Live 图视频**: ' + ', '.join(clips) + '\n')
    archive.marker['media_order'] = gallery
    progress.stage('正在保存正文与整理文件…')
    archive.complete(files)
    return archive.folder


if __name__ == "__main__":
    main()
