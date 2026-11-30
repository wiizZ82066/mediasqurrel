#!/usr/bin/env python3
"""
微博内容下载器 (weibo_downloader.py)
纯代码实现，不依赖 AI agent。

功能：
  1. 打开微博帖子页面，提取正文文本、发布时间、作者用户名、图片信息
  2. 按 用户名/yy-mm-dd_weibo_内容ID 格式创建独立文件夹
  3. 下载普通图片（原图）到 <用户名>/<日期>/photo/
  4. 下载 Live 图（.mov 视频 + .jpg 封面）到 <用户名>/<日期>/live/
  5. 保存文本内容到 <用户名>/<日期>/context.md

用法：
  python weibo_downloader.py -url https://weibo.com/1234567890/AbCdEfGh
  python weibo_downloader.py -url https://weibo.com/xxx/yyy --out D:/data --headed

依赖：
  pip install playwright requests opencv-python
  python -m playwright install chromium
"""

import argparse
import hashlib
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

# Windows 控制台默认 GBK，强制用 UTF-8 输出避免中文/emoji 报错
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from app.image_processing import cv2
import requests
from playwright.sync_api import sync_playwright
from app.progress import DownloadProgress, PendingMediaTransfer
from app import config
from app.archive import atomic_output, atomic_write_text, begin_entry
from app.content_text import html_to_text, weibo_post_text
from app.platform_errors import PlatformAccessError
from app.weibo_client import check_access_status, check_api_access
from app.weibo_policy import NO_PHOTOS, NOT_AUTHOR, PLATFORM_ACTIVITY, WeiboSkipped, skip_reason
from app.weibo_images import EXTENSIONS, PatchSkipped, eligibility, image_info, patch_image, reference_url

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36")

HEADERS = {
    "Referer": "https://weibo.com/",
    "User-Agent": UA,
    "Accept": "*/*",
}


# ---------------------------------------------------------------- 工具函数

def parse_publish_time(text: str) -> str:
    """从帖子文本或 created_at 中提取 yy-mm-dd，找不到就用当天日期。"""
    # 格式1: 26-8-27 15:51（页面 innerText）
    m = re.search(r"(\d{2})-(\d{1,2})-(\d{1,2})", text)
    if m:
        y, mo, d = m.groups()
        return f"{y}-{int(mo):02d}-{int(d):02d}"
    # 格式2: Sun Aug 09 19:56:59 +0800 2026（API created_at）
    m = re.search(r"(\w{3}) (\w{3}) (\d{2}) \d{2}:\d{2}:\d{2} \+0800 (\d{4})", text)
    if m:
        months = {
            "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
            "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
        }
        year = m.group(4)[2:]
        mon = months.get(m.group(2), 1)
        day = int(m.group(3))
        return f"{year}-{mon:02d}-{day:02d}"
    return time.strftime("%y-%m-%d")


def parse_publish_datetime(text: str) -> str:
    """
    从 created_at（如 'Sun Aug 09 19:56:59 +0800 2026'）提取 yy-mm-dd hh:mm。
    失败则退回 parse_publish_time 的日期格式。
    """
    visible = re.search(r'(?<!\d)(\d{2}|\d{4})-(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})', text)
    if visible:
        year, month, day, hour, minute = visible.groups()
        return f'{year[-2:]}-{int(month):02d}-{int(day):02d} {int(hour):02d}:{int(minute):02d}'
    m = re.search(r"(\w{3}) (\w{3}) (\d{2}) (\d{2}):(\d{2}):\d{2} \+0800 (\d{4})", text)
    if m:
        months = {
            "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
            "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
        }
        year = m.group(6)[2:]
        mon = months.get(m.group(2), 1)
        day = int(m.group(3))
        hh = int(m.group(4))
        mm = int(m.group(5))
        return f"{year}-{mon:02d}-{day:02d} {hh:02d}:{mm:02d}"
    return parse_publish_time(text)


def sanitize_filename(name: str) -> str:
    """清理 Windows 文件名中的非法字符，并去掉首尾空白。"""
    name = re.sub(r'[\\/:*?"<>|]', "", name).strip()
    return name or "unknown"


def extract_username(text: str) -> str:
    """从帖子文本中提取作者用户名（时间行上面一行，跳过"公开"等状态词）。"""
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    for i, line in enumerate(lines):
        if re.match(r"^\d{2}-\d{1,2}-\d{1,2}\s+\d{2}:\d{2}", line):
            j = i - 1
            while j >= 0 and lines[j] in ("公开", "仅粉丝可见", "仅自己可见"):
                j -= 1
            if j >= 0:
                return sanitize_filename(lines[j])
    # 兜底：时间行在第二行，第一行可能就是用户名
    if len(lines) >= 2:
        return sanitize_filename(lines[1])
    return "unknown"


def extract_ip_region(text: str) -> str:
    """从帖子文本中提取 IP 属地（如 '发布于 安徽' -> '安徽'）。"""
    m = re.search(r"发布于\s*([^\s\u3000]+)", text)
    if m:
        return m.group(1)
    return ""


def download_file(url: str, path: str, referer: str = "https://weibo.com/", progress=None) -> bool:
    attempts = 1 + max(0, min(5, int(os.environ.get('MS_DOWNLOAD_RETRIES', '2'))))
    for attempt in range(attempts):
        if attempt:
            time.sleep(min(attempt, 3))
        if _download_file_once(url, path, referer, progress):
            return True
    return False


def _download_file_once(url: str, path: str, referer: str = "https://weibo.com/", progress=None,
                        *, timeout=None, max_bytes=None, quiet=False) -> bool:
    """带 Referer 下载文件（绕过微博反盗链），返回是否成功。"""
    headers = {"Referer": referer, "User-Agent": UA}
    try:
        timeout = timeout or max(10, min(600, int(os.environ.get('MS_DOWNLOAD_TIMEOUT', '120'))))
        with requests.get(url, headers=headers, timeout=timeout, stream=True) as r:
            if r.status_code != 200:
                if not quiet:
                    print(f"    [x] 下载请求返回 HTTP {r.status_code}")
                return False
            if progress:
                progress.start_file(r.headers.get("Content-Length")
                                    if not r.headers.get("Content-Encoding") else None)
            with atomic_output(path) as temporary:
                written = 0
                with open(temporary, "wb") as f:
                    for chunk in r.iter_content(65536):
                        if max_bytes is not None and written + len(chunk) > max_bytes:
                            raise ValueError('参考图片超过大小限制')
                        f.write(chunk)
                        written += len(chunk)
                        if progress:
                            progress.advance(len(chunk))
                length = r.headers.get("Content-Length") if not r.headers.get("Content-Encoding") else None
                if not written or (length and length.isdigit() and written != int(length)):
                    raise ValueError("下载内容为空或长度不完整")
            if progress:
                progress.finish_file()
        return True
    except Exception as e:
        if not quiet:
            print(f"    [x] 下载失败（{type(e).__name__}）")
        return False


def _publish_image(source, destination):
    # Source is already validated and fsynced, on the same filesystem.
    destination.parent.mkdir(parents=True, exist_ok=True)
    os.replace(source, destination)


def download_photo(url, folder, index, progress=None):
    """Save one verified photo, preserving the source of every patched image."""
    folder = Path(folder)
    for directory in ('photo', '.originals'):
        target = folder / directory
        if (target.is_symlink() or getattr(target, 'is_junction', lambda:False)()
                or target.resolve().parent != folder.resolve()):
            raise ValueError('图片保存目录存在路径重定向，未写入文件')
    stem = f'img{index:02d}'
    with tempfile.TemporaryDirectory(prefix='.weibo-image-', dir=folder) as working:
        working = Path(working)
        original = working / 'source'
        if not download_file(url, str(original), progress=PendingMediaTransfer(progress) if progress else None):
            return None
        try:
            info = image_info(original)
        except Exception as exc:
            print(f'    [x] {stem} 原图校验失败（{type(exc).__name__}）')
            return None
        reason = eligibility(info)
        candidate = reference_url(url)
        if not candidate:
            reason = reason or '图片来源不支持无水印参考图'
        record = {'status':'original', 'size':info['size']}
        prepared = None
        if not reason:
            if progress:
                progress.stage('正在获取无水印参考图与局部补图…')
            reference = working / 'reference'
            if not _download_file_once(candidate, str(reference), timeout=20, max_bytes=8*1024*1024, quiet=True):
                reason = '无水印参考图不可用'
            else:
                try:
                    prepared = working / 'patched.webp'
                    record.update(patch_image(original, reference, prepared))
                except PatchSkipped as exc:
                    reason = str(exc)
                    prepared = None
                except Exception as exc:
                    reason = f'补图处理异常（{type(exc).__name__}）'
                    prepared = None
        try:
            files = []
            if prepared is not None:
                backup = f'.originals/{stem}{info["extension"]}'
                with original.open('rb') as source:
                    digest = hashlib.file_digest(source, 'sha256').hexdigest()
                _publish_image(original, folder / backup)
                relative = f'photo/{stem}.webp'
                _publish_image(prepared, folder / relative)
                record.update(status='patched', original=backup, original_sha256=digest)
                files.append(backup)
                print(f'    [+] {stem} 已局部补图，原图已保留')
            else:
                relative = f'photo/{stem}{info["extension"]}'
                _publish_image(original, folder / relative)
                record['reason'] = reason
                print(f'    [*] {stem} 保留高清原图：{reason}')
            # A partial retry can change from a patched WebP to an original JPG.
            # Remove only alternate files belonging to this exact managed slot.
            for extension in (*set(EXTENSIONS.values()), '.jpeg'):
                alternate = folder / 'photo' / (stem + extension)
                if alternate != folder / relative:
                    alternate.unlink(missing_ok=True)
            files.append(relative)
            record.update(file=relative, files=files)
            if progress:
                progress.finish_file()
            return record
        except OSError as exc:
            print(f'    [x] {stem} 图片保存失败（{type(exc).__name__}）')
            return None


def orj360_to_large(url: str) -> str:
    """
    微博压缩规格 URL 转原图 URL。
    压缩规格：orj360 / orj480 / orj960 / orj1080 / wap180 / wap360 / cmw960 / mw690 等，
    原图规格是 large/ 前缀（等价于 pic_infos 里的 largest，即"下载原图"）。
    """
    if not url:
        return url
    # 已是原图/大规格则不动（large / mw2000 / original / largest）
    if any(x in url for x in ("/large/", "/mw2000/", "/original/", "/largest/")):
        return url
    m = re.search(r"/(?:orj\d+|wap\d+|cmw\d+|mw\d+)/", url)
    if m:
        return url[: m.start() + 1] + "large" + url[m.end() - 1 :]
    return url


def extract_cover_from_mov(mov_path: str, jpg_path: str) -> bool:
    """用 OpenCV 从 .mov 提取第一帧作为 .jpg 封面。"""
    if not os.path.isdir(os.path.dirname(os.path.abspath(jpg_path))):
        return False
    try:
        cap = cv2.VideoCapture(mov_path)
        if not cap.isOpened():
            return False
        ret, frame = cap.read()
        cap.release()
        if not ret:
            return False
        # OpenCV's Windows filename handling can silently fail for Chinese paths.
        # Encode in memory and let Python write the Unicode filesystem path.
        encoded, jpeg = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 92])
        if not encoded:
            return False
        with atomic_output(jpg_path) as temporary:
            with open(temporary, 'wb') as output:
                output.write(jpeg.tobytes())
        return True
    except Exception as e:
        print(f"    [x] 提取封面失败 {mov_path}: {e}")
        return False


# ---------------------------------------------------------------- 页面提取

def scroll_page_gradually(page):
    """缓慢滚动页面，触发图片/视频懒加载。"""
    try:
        for _ in range(8):
            page.mouse.wheel(0, 600)
            time.sleep(0.4)
        page.keyboard.press("Home")
        time.sleep(0.8)
    except Exception:
        pass


def fetch_status_api(page, url: str) -> dict:
    """
    通过微博官方接口 https://weibo.com/ajax/statuses/show 获取帖子完整数据。
    从 URL 提取 mblogid（最后一段），用页面会话的 cookie 请求。
    返回 API 返回的 data 字典；失败返回 None。
    """
    m = re.search(r"/weibo\.com/\d+/([A-Za-z0-9]+)", url)
    if not m:
        return None
    mblogid = m.group(1)
    api_url = f"https://weibo.com/ajax/statuses/show?id={mblogid}&locale=zh-CN&isGetLongText=true"
    for attempt in range(2):
        try:
            response = page.evaluate(
            """async (apiUrl) => {
                const controller = new AbortController();
                const timeout = setTimeout(() => controller.abort(), 10000);
                try {
                    const r = await fetch(apiUrl, { credentials: 'include', signal: controller.signal });
                    let data = null;
                    try { data = await r.json(); } catch {}
                    return {status: r.status, data};
                } finally { clearTimeout(timeout); }
            }""",
            api_url,
            )
        except Exception:
            response = None
        if isinstance(response, dict):
            status, data = response.get('status'), response.get('data')
            if isinstance(status, int) and 500 <= status < 600 and not attempt:
                page.wait_for_timeout(750)
                continue
            check_access_status(status, '作品详情')
            if isinstance(data, dict):
                check_api_access(data, '作品详情')
                if data.get('ok') in (1, '1'):
                    identities = {str(data.get(key) or '') for key in ('mblogid', 'idstr', 'id')}
                    if mblogid not in identities:
                        raise PlatformAccessError('微博详情与目标作品不匹配，已停止保存', 'invalid_response', platform='weibo')
                    return data
                if data.get('ok') is not None:
                    raise PlatformAccessError('微博未允许读取作品详情，请检查作品可见性或登录状态', platform='weibo')
        if not attempt:
            page.wait_for_timeout(750)
    return None


def decode_live_video_url(video_field) -> str:
    """
    pic_infos[].video 两种形态：
      - 直接是完整 URL 字符串（最常见）
      - {序号: 字符} 分片字典，按序号拼接即完整 URL
    """
    if not video_field:
        return ""
    if isinstance(video_field, str):
        return video_field if "livephoto" in video_field else ""
    if isinstance(video_field, dict):
        try:
            keys = [k for k in video_field.keys() if str(k).isdigit()]
            keys.sort(key=lambda k: int(k))
            return "".join(str(video_field[k]) for k in keys)
        except Exception:
            return ""
    return ""


def extract_post(page, url: str, *, for_download=False) -> dict:
    """从已打开的页面提取帖子数据。优先走官方 API（一次拿到全部图片和 Live 视频）。"""
    # ---- 1. 官方 API 提取（最可靠） ----
    # 先等 visitor 重定向完成、页面稳定，确保会话 cookie 就绪
    try:
        page.wait_for_selector("article", timeout=30000)
    except Exception:
        pass
    try:
        page.wait_for_load_state("networkidle", timeout=30000)
    except Exception:
        pass
    time.sleep(1.5)

    api_data = fetch_status_api(page, url)
    if api_data:
        owner = urlsplit(url).path.strip('/').split('/')[0]
        reason = skip_reason(api_data, owner if owner.isdigit() else None)
        if reason:
            raise WeiboSkipped(reason)
        pic_infos = api_data.get("pic_infos") or {}
        pic_ids = api_data.get("pic_ids") or []

        # 普通图片 & Live 视频：按 pic_ids 顺序
        normal_imgs = []
        live_videos = []
        media_order = []
        for pid in pic_ids:
            info = pic_infos.get(pid) or {}
            # 图片原图：largest（large/ 前缀）是"下载原图"规格，质量最高；
            # 其次 mw2000 / original / large（后两者是压缩版，仅兜底）
            orig = (
                (info.get("largest") or {}).get("url")
                or (info.get("mw2000") or {}).get("url")
                or (info.get("original") or {}).get("url")
                or (info.get("large") or {}).get("url")
                or ""
            )
            # Live 视频（type == 'livephoto' 时存在 video 分片）
            vurl = ""
            if (info.get("type") or "") == "livephoto":
                vurl = decode_live_video_url(info.get("video"))
            if vurl:
                live_videos.append(vurl)
                media_order.append(('live', len(live_videos)))
            elif orig:
                if (info.get('type') or '') == 'livephoto':
                    raise ValueError('微博 Live 图缺少视频地址，未将静态封面当作完整下载')
                normal_imgs.append(orig)
                media_order.append(('photo', len(normal_imgs)))

        expected = max(len(pic_ids), int(api_data.get('pic_num') or 0))
        if len(normal_imgs) + len(live_videos) != expected:
            raise ValueError('微博图片列表不完整，未将缺失媒体当作纯文字存档')
        if not expected and (pic_infos or api_data.get('pics')):
            raise ValueError('微博详情包含配图，但未能确认图片顺序，请稍后重试')
        if (api_data.get('page_info') or {}).get('type') == 'video' or api_data.get('is_show_mixed'):
            raise ValueError('此微博包含尚未支持的普通视频或混合媒体，未将正文当作完整下载')

        # 文本/用户名/时间从 API 提取（比 innerText 更干净）
        full_text = weibo_post_text(api_data)
        if not expected and for_download:
            if isinstance(api_data.get('pic_ids'), list) or isinstance(api_data.get('pics'), list):
                raise WeiboSkipped(NO_PHOTOS)
            raise ValueError('微博详情缺少配图信息，请稍后重试')
        if not expected and not full_text.strip():
            raise ValueError('微博没有可保存的正文或媒体，请检查作品状态')
        page_title = page.title()
        user = api_data.get("user") or {}
        nickname = user.get("screen_name") or ""
        username = sanitize_filename(nickname)
        created = api_data.get("created_at") or ""
        # IP 属地：region_name 形如 '发布于 安徽'，去掉前缀
        ip_region = re.sub(r"^发布于\s*", "", api_data.get("region_name") or "").strip()

        print(f"[*] [API] 图片 {len(pic_ids)} 张, Live 视频 {len(live_videos)} 个, 用户 {username}")
        # created_at 优先（格式稳定），fallback 到文本
        # publish_time 用于文件夹名（仅日期）；publish_datetime 用于 context.md（含 hh:mm）
        if created:
            publish_datetime = parse_publish_datetime(created)
            publish_time = publish_datetime.split(" ")[0]
        else:
            publish_time = parse_publish_time(full_text)
            publish_datetime = publish_time
        return {
            "title": page_title,
            "text": full_text,
            "username": username,
            "nickname": nickname,
            "author_id": str(user.get("idstr") or user.get("id") or ""),
            "created_at": created,
            "ip_region": ip_region,
            "publish_time": publish_time,
            "publish_datetime": publish_datetime,
            "normal_imgs": normal_imgs,
            "live_videos": live_videos,
            "media_order": media_order,
            "mblogid": api_data.get("mblogid") or "",
            "item_id": str(api_data.get("mblogid") or api_data.get("idstr") or api_data.get("id") or ""),
            "api": True,
        }

    # ---- 2. 兜底：DOM 提取（API 失败时） ----
    live_video_urls = []
    seen = set()

    def on_response(resp):
        u = resp.url
        if "livephoto.us.sinaimg.cn" in u and ".mov" in u and u not in seen:
            seen.add(u)
            live_video_urls.append(u)

    page.on("response", on_response)

    try:
        page.wait_for_selector("article", timeout=30000)
    except Exception:
        pass
    try:
        page.wait_for_load_state("networkidle", timeout=30000)
    except Exception:
        pass
    time.sleep(2)
    scroll_page_gradually(page)

    art = page.query_selector("article")
    if not art:
        raise RuntimeError("未找到帖子内容，可能被微博反爬拦截，请重试或使用 --headed 观察")
    post_id = _post_identity({'url': url})
    if not art.query_selector(f'a[href$="/{post_id}"], a[href*="/{post_id}?"]'):
        raise ValueError('页面中的微博与目标链接无法对应，已停止保存')
    if art.evaluate("""article => !!article.querySelector(
            '.wbpro-feed-reText, .WB_feed_expand, [class*="_retweet_"]')""") is True:
        raise WeiboSkipped(NOT_AUTHOR)
    if art.evaluate("""article => Array.from(article.querySelectorAll('header a, [class*="_from_"] a'))
            .some(link => link.textContent.trim() === '会员特权专用')""") is True:
        raise WeiboSkipped(PLATFORM_ACTIVITY)

    # innerText omits inline emoji images. Parse their alt text from the HTML,
    # while keeping the original visible layout for the existing metadata rules.
    visible_text = art.inner_text()
    body = art.query_selector('[class*="_wbtext_"]') or art.query_selector('.wbpro-feed-ogText')
    if not body:
        raise ValueError('未能定位微博正文，已停止保存以避免混入页面导航或互动文字')
    full_text = html_to_text(body.inner_html())
    page_title = page.title()

    normal_imgs = []
    for img in art.query_selector_all('img.woo-picture-img, img[class*="_focusImg_"]'):
        src = img.get_attribute("src") or img.get_attribute("currentSrc") or ""
        if "sinaimg" in src:
            normal_imgs.append(src)

    live_posters = []
    for _ in range(6):
        live_posters = art.query_selector_all('img[class*="customPoster"]')
        if len(live_posters) >= 1:
            time.sleep(1.5)
            again = art.query_selector_all('img[class*="customPoster"]')
            if len(again) == len(live_posters):
                break
    print(f"[*] [DOM] 普通图片 {len(normal_imgs)} 张, Live 图 {len(live_posters)} 张")

    # 逐个点击 Live 图触发视频加载
    live_poster_srcs = []
    for el in live_posters:
        s = (el.get_attribute("src") or "").split("?")[0]
        if s and s not in live_poster_srcs:
            live_poster_srcs.append(s)

    for src in live_poster_srcs:
        target = None
        for img in page.query_selector_all("article img[src]"):
            if (img.get_attribute("src") or "").split("?")[0] == src:
                target = img
                break
        if target is None:
            continue
        try:
            target.scroll_into_view_if_needed(timeout=5000)
            target.click(timeout=5000)
        except Exception:
            continue
        time.sleep(3.0)
        try:
            back = page.query_selector("._back_137iq_72")
            if back:
                back.click(timeout=3000)
            else:
                page.keyboard.press("Escape")
        except Exception:
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
        try:
            page.wait_for_selector("[class*=previewList]", state="detached", timeout=5000)
        except Exception:
            pass
        time.sleep(1.0)

    # 兜底收集：performance 缓存 + DOM video
    try:
        perf = page.evaluate(
            "() => performance.getEntriesByType('resource')"
            ".map(r => r.name).filter(n => n.includes('livephoto.us.sinaimg.cn') && n.includes('.mov'))"
        )
        for u in perf:
            if u and u not in seen:
                seen.add(u)
                live_video_urls.append(u)
    except Exception:
        pass

    if len(live_video_urls) < len(live_posters):
        try:
            vids = page.eval_on_selector_all(
                "video",
                "els => els.map(v => v.currentSrc || v.src).filter(s => s && s.includes('livephoto'))",
            )
            for v in vids:
                if v and v not in seen:
                    seen.add(v)
                    live_video_urls.append(v)
        except Exception:
            pass

    print(f"[*] [DOM] 捕获到 {len(live_video_urls)} 个 Live 视频")

    seen_n = set()
    normal_imgs = [u for u in normal_imgs if not (u in seen_n or seen_n.add(u))]
    live_img_urls = {
        (el.get_attribute("src") or "").split("?")[0]
        for el in live_posters
    }
    normal_imgs = [u for u in normal_imgs if u.split("?")[0] not in live_img_urls]

    if not normal_imgs and not live_posters:
        raise ValueError('未能确认微博媒体列表；纯文字作品需完整详情确认，请稍后重试')
    if len(live_video_urls) != len(live_posters):
        raise ValueError('微博 Live 图未全部解析，未将部分媒体标记为下载成功')
    if art.query_selector('video') and not live_posters:
        raise ValueError('此微博包含尚未支持的普通视频，未将正文当作完整下载')

    return {
        "title": page_title,
        "text": full_text,
        "username": extract_username(visible_text),
        "created_at": "",
        "ip_region": extract_ip_region(visible_text),
        "publish_time": parse_publish_time(visible_text),
        "publish_datetime": parse_publish_datetime(visible_text),
        "normal_imgs": normal_imgs,
        "live_videos": live_video_urls,
        "api": False,
    }


# ---------------------------------------------------------------- 保存

def _post_identity(data: dict) -> str:
    identity = data.get("item_id") or data.get("mblogid")
    if identity:
        return str(identity)
    url = urlsplit(data.get("url", ""))
    if url.hostname in ("weibo.com", "www.weibo.com", "m.weibo.cn", "weibo.cn"):
        parts = url.path.strip("/").split("/")
        if len(parts) == 2 and (parts[0].isdigit() or parts[0] in ("detail", "status")):
            return parts[1]
    raise ValueError("无法确认微博内容 ID，未写入存档")


def save_content(data: dict, out_root: str) -> str:
    nickname = data.get("nickname") or (data["username"] if data["username"] != "unknown" else None)
    progress = DownloadProgress(media={"photo": len(data["normal_imgs"]), "live": len(data["live_videos"])},
                                author=nickname, author_id=data.get("author_id"))
    progress.stage("正在核对本地存档…")
    required = ['context.md']
    photo_groups = [[f'photo/img{index:02d}{extension}' for extension in (*EXTENSIONS.values(), '.jpeg')]
                    for index in range(1, len(data['normal_imgs']) + 1)]
    for index in range(1, len(data['live_videos']) + 1):
        required.extend((f'live/live{index:02d}.mov', f'live/live{index:02d}.jpg'))
    archive = begin_entry(out_root, data["username"], data["publish_time"],
                          "weibo", _post_identity(data), data.get("url", ""), required_files=required,
                          required_file_groups=photo_groups)
    folder = archive.folder
    print(f"[*] 保存目录: {folder}")
    if archive.existing_complete:
        progress.existing_archive()
        print("[*] 此内容已有完整存档，已校验文件清单")
        return folder
    failed = 0
    files = ["context.md"]
    photo_processing = []
    saved_media = {}
    # 只有存在对应内容时才创建 photo/ 或 live/ 文件夹
    has_photos = bool(data["normal_imgs"])
    has_lives = bool(data["live_videos"])
    photo_dir = os.path.join(folder, "photo") if has_photos else None
    live_dir = os.path.join(folder, "live") if has_lives else None
    os.makedirs(folder, exist_ok=True)
    if photo_dir:
        os.makedirs(photo_dir, exist_ok=True)
    if live_dir:
        os.makedirs(live_dir, exist_ok=True)

    # 1. 下载普通图片
    if photo_dir:
        print(f"[*] 下载 {len(data['normal_imgs'])} 张普通图片 -> {photo_dir}")
        for idx, url in enumerate(data["normal_imgs"], 1):
            progress.select("photo", idx)
            large = orj360_to_large(url)
            result = download_photo(large, folder, idx, progress)
            if result:
                saved_media['photo', idx] = result['file']
                files.extend(result.pop('files'))
                photo_processing.append(result)
            else:
                failed += 1
    else:
        print("[*] 无普通图片，跳过 photo/")

    # 2. 下载 Live 视频 + 提取封面
    if live_dir:
        print(f"[*] 下载 {len(data['live_videos'])} 个 Live 视频 -> {live_dir}")
        for idx, url in enumerate(data["live_videos"], 1):
            progress.select("live", idx)
            name = f"live{idx:02d}"
            mov_path = os.path.join(live_dir, f"{name}.mov")
            jpg_path = os.path.join(live_dir, f"{name}.jpg")
            if download_file(url, mov_path, progress=PendingMediaTransfer(progress)):
                print(f"    [+] {name}.mov")
                progress.stage("正在提取 Live 图封面…")
                if extract_cover_from_mov(mov_path, jpg_path):
                    progress.finish_file()
                    saved_media['live', idx] = f"live/{name}.mov"
                    print(f"    [+] {name}.jpg (封面)")
                    files.extend((f"live/{name}.mov", f"live/{name}.jpg"))
                else:
                    failed += 1
            else:
                failed += 1
    else:
        print("[*] 无 Live 图，跳过 live/")

    # 3. 写 context.md
    progress.stage("正在保存正文与整理文件…")
    text = data["text"]
    md = []
    md.append("# 微博内容\n")
    md.append(f"- **作者**: {data['username']}")
    md.append(f"- **原文链接**: {data.get('url', '')}")
    # mblogid（base62 短 ID）：订阅扫描去重用（长数字 ID 与短 ID 双体系兼容）
    if data.get("mblogid"):
        md.append(f"- **mblogid**: {data['mblogid']}")
    md.append(f"- **发布时间**: {data.get('publish_datetime', data['publish_time'])}")
    if data.get("ip_region"):
        md.append(f"- **IP属地**: {data['ip_region']}")
    if has_photos:
        md.append(f"- **图片数量**: {len(data['normal_imgs'])} 张 (photo/)")
        patched = sum(item['status'] == 'patched' for item in photo_processing)
        md.append(f'- **图片处理**: {patched} 张局部补图（无损 WebP，平台原图保留在 .originals/），'
                  f'{len(photo_processing)-patched} 张保留原图；补图区域可能损失细节。')
    if has_lives:
        md.append(f"- **Live 图数量**: {len(data['live_videos'])} 个 (live/)\n")
    md.append("## 页面文本\n")
    md.append("```")
    md.append(text)
    md.append("```\n")
    md_path = os.path.join(folder, "context.md")
    atomic_write_text(md_path, "\n".join(md))
    print(f"[*] 已保存: {md_path}")
    if failed:
        raise RuntimeError(f"{failed} 个媒体文件下载失败，请查看日志后重试")
    archive.marker['photo_processing'] = photo_processing
    order = data.get('media_order')
    if order and len(order) == len(saved_media) and set(order) == saved_media.keys():
        archive.marker['media_order'] = [saved_media[key] for key in order]
    archive.complete(files)
    return folder


# ---------------------------------------------------------------- 主流程

def main():
    ap = argparse.ArgumentParser(description="微博内容下载器：文本 + 图片 + Live 图(mov+jpg)")
    ap.add_argument("-url", required=True, help="微博帖子链接，如 https://weibo.com/1234567890/AbCdEfGh")
    ap.add_argument("--out", default=config.LIBRARY_ROOT, help="输出根目录（默认配置的媒体库），创建 <用户名>/<日期_weibo_内容ID>/ 子目录")
    ap.add_argument("--headed", action="store_true", help="显示浏览器窗口（默认无头）")
    ap.add_argument("--timeout", type=int, default=60000, help="页面加载超时毫秒（默认 60000）")
    args = ap.parse_args()

    url = args.url.strip()
    print(f"[*] 目标: {url}")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not args.headed)
        ctx = browser.new_context(
            user_agent=UA,
            viewport={"width": 1280, "height": 900},
            locale="zh-CN",
        )
        from app.weibo_auth import attach_cookies
        attach_cookies(ctx)
        page = ctx.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=args.timeout)
            data = extract_post(page, url, for_download=True)
            data["url"] = url
        except WeiboSkipped as skipped:
            print(f"[*] 已跳过：{skipped}")
            browser.close()
            sys.exit(skipped.code)
        except Exception as e:
            print(f"[!] 提取失败: {e}")
            browser.close()
            sys.exit(1)
        browser.close()

    folder = save_content(data, os.path.abspath(args.out))
    print(f"\n✅ 完成！文件保存在: {folder}")
    print("   - photo/   普通图片 (局部补图或高清原图)")
    print("   - .originals/  已补图图片的平台原文件（如有）")
    print("   - live/    Live 图 (.mov 视频 + .jpg 封面)")
    print("   - context.md  文本内容")


if __name__ == "__main__":
    main()
