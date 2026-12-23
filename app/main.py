"""FastAPI 入口：REST API + WebSocket + 媒体静态资源 + 前端托管。"""
import asyncio
import contextlib
import datetime as _dt
import os
import secrets
import subprocess
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from . import config, task_manager, watcher, library_service
from .library_api import router as library_router
from .security import LocalOnlyMiddleware, media_path
from .media_response import MediaFileResponse
from .redaction import redact_text
from .runtime import InstanceLock, runtime_identity
from . import settings
from . import web_release, web_bundle, runtime
from . import mail_api, mail_delivery, weibo_homepage
from . import settings_api, maintenance, db
from . import windows_api, subscription_batch, live_service, subscription_standby
from .live_api import router as live_router
from .live_playback import router as live_playback_router
from .home_api import router as home_router
from . import scanners  # noqa: F401  (import 即注册各平台扫描器)


# Freeze the identity of the loaded application, not whatever source files a
# later health request happens to find after git pull or a directory copy.
_STARTUP_HEALTH = {"status": "ok", "application": "media-squirrel",
                   "version": settings.app_version(), **runtime_identity()}

_DEV_MODE = os.environ.get("MS_DEV") == "1"

app = FastAPI(title="Media Squirrel", docs_url=None, redoc_url=None)

# CORS：仅开发模式放行 Vite dev server；桌面生产为同源访问，无需 CORS
if _DEV_MODE:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

app.add_middleware(LocalOnlyMiddleware)


async def _dispatch_new_items(items):
    """扫描发现新内容的统一处理：页面内通知 + 自动创建下载任务。"""
    queued, failed = 0, 0
    profiles = {sub['id']: sub for sub in watcher.list_subs()}
    for it in items:
        identity = (it["platform"], it["blogger_id"], str(it["item_id"]))
        claim = watcher.claim_item(*identity)
        if not claim:
            continue
        try:
            profile = profiles.get(it.get("sub_id"), {})
            task = await task_manager.create(
                it["script_id"], it["params"],
                content_key=f"{identity[0]}:{identity[2]}",
                metadata={"subscription": dict(platform=identity[0], blogger_id=identity[1],
                    item_id=identity[2], sub_id=it.get("sub_id"), scan_id=it.get("scan_id"),
                    author=profile.get("nickname") if profile.get("nickname") != identity[1] else None,
                    title=it.get("title"), published_at=it.get("created_at"), claim_token=claim)},
            )
            watcher.mark_enqueued(*identity, task["id"], claim)
            await _record_task_result(task_manager.get_task(task["id"]) or task)
            queued += 1
        except Exception as error:
            watcher.mark_dispatch_failed(*identity, str(error), claim)
            failed += 1
    if queued or failed:
        await task_manager.broadcast({"type": "notification", "level": "error" if failed else "info",
            "title": "订阅扫描结果", "text": f"已入队 {queued} 条，入队失败 {failed} 条",
            "time": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")})


async def _record_task_result(task):
    reason = ((task.get('progress') or {}).get('label') if task['status'] == 'skipped' else task.get('error')) or ''
    changed = watcher.record_task_result(task["id"], task["status"], reason,
                                        complete_verified=task["status"] == "success" and watcher.task_complete(task))
    source = (task.get('metadata') or {}).get('subscription') or {}
    if changed and source.get('sub_id'):
        subscription_standby.task_changed()
        scan = watcher.refresh_scan_downloads(source['sub_id'])
        if scan:
            await task_manager.broadcast({'type':'sub_scan', 'sub_id':source['sub_id'], 'scan':scan})


def _invalidate_library(task):
    if (task.get('metadata') or {}).get('diagnostic'):
        return
    scan = library_service.start_entry_scan(task)
    if not scan:
        return  # External and diagnostic outputs are not the default library.
    state = library_service._scans.get(scan['id'])
    if state:
        def link(finished):
            if finished.cancelled() or finished.exception() is not None:
                return
            try:
                entry = library_service.task_entry(task)
                if entry:
                    from .task_authors import enrich
                    summary = enrich([dict(task)])[0]
                    # A scan can return failed/cancelled without raising. Only an
                    # actual linked entry proves this task can now be opened.
                    asyncio.create_task(task_manager.broadcast({'type': 'library_indexed',
                        'task_id': task['id'], 'entry_id': entry['id'], 'root_id': entry['root_id'],
                        **{key: summary[key] for key in ('author', 'author_avatar_url', 'display_title', 'published_at')}}))
            except Exception as error:
                print('[catalog] 任务媒体关联失败: ' + redact_text(str(error)))
        state['task'].add_done_callback(link)


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    lock = InstanceLock().acquire()
    database_lock = None
    try:
        config.ensure_runtime_dirs()
        await web_release.start(_STARTUP_HEALTH)
        if config._database_override:
            from .database_location import inspect_database
            inspect_database(Path(config.DB_PATH))
        database_lock = InstanceLock(Path(config.DB_PATH).parent, filename='.database-owner.lock').acquire()
        db.migrate()
        if config.STANDBY_ACTIVE:
            subscription_standby.begin_local()
        from .path_transition import apply_pending_startup
        await asyncio.to_thread(apply_pending_startup)
        settings.apply(settings.load())
        watcher.init_db()
        maintenance.recover_interrupted()
        library_service.start()
        task_manager.ON_TASK_FINISHED.append(_record_task_result)
        task_manager.ON_TASK_DONE.append(_invalidate_library)
        await mail_delivery.start()
        task_manager.ON_TASK_DONE.append(mail_delivery.completed)
        await task_manager.initialize()
        watcher.reconcile_tasks()
        await subscription_standby.start()
        watcher.start_scheduler(_dispatch_new_items)
        if not config.STANDBY_ACTIVE:
            live_service.start()
        from . import account_status
        account_status.start()
        yield
    finally:
        try:
            from .sub_search import stop_searches
            # Each owner receives shutdown even if a different cleanup fails.
            from . import account_status
            for stop in (web_release.stop, subscription_standby.stop, account_status.stop, settings_api.stop, stop_searches,
                         weibo_homepage.windows.stop, subscription_batch.stop, live_service.stop, watcher.stop_scheduler,
                         task_manager.shutdown, mail_delivery.stop, library_service.stop):
                try:
                    await stop()
                except Exception as error:
                    print('[shutdown] ' + redact_text(str(error)))
        finally:
            if _record_task_result in task_manager.ON_TASK_FINISHED:
                task_manager.ON_TASK_FINISHED.remove(_record_task_result)
            if _invalidate_library in task_manager.ON_TASK_DONE:
                task_manager.ON_TASK_DONE.remove(_invalidate_library)
            if mail_delivery.completed in task_manager.ON_TASK_DONE:
                task_manager.ON_TASK_DONE.remove(mail_delivery.completed)
            try:
                if database_lock:
                    database_lock.release()
            finally:
                lock.release()


# 将 lifespan 附加到已创建的 app（保持中间件顺序）
app.router.lifespan_context = lifespan
app.include_router(library_router)
app.include_router(settings_api.router)
app.include_router(mail_api.router)
app.include_router(windows_api.router)
app.include_router(live_router)
app.include_router(live_playback_router)
app.include_router(home_router)


# ---------------------------------------------------------------- 健康检查

@app.get("/api/health")
def api_health():
    """Local launcher identity and readiness check."""
    return {**_STARTUP_HEALTH, **(web_release.manager.health() if web_release.manager else {})}


@app.get('/api/runtime/release')
async def release_status():
    return web_release.manager.status() if web_release.manager else {'state': 'external', 'message': '', 'web': '', 'previous': ''}


@app.post('/api/runtime/release')
async def publish_release(request: Request, body: dict):
    service = web_release.manager
    if not service or not service.authorize(request.headers.get('x-ms-launcher', '')):
        raise HTTPException(403, '请通过本机源码启动器发布')
    try:
        if body == {'action': 'rollback'}:
            await service.rollback()
        elif set(body) == {'code_signature'}:
            await service.publish(web_bundle.key(body['code_signature']))
        else:
            raise ValueError('无效的发布操作')
    except (ValueError, OSError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as error:
        await task_manager.broadcast({'type': 'web_release', 'release': service.status()})
        detail = service.message if service.state == 'failed' else str(error) if isinstance(error, ValueError) else ''
        raise HTTPException(409, detail or '发布未能完成，请核对构建和接口兼容性') from None
    await task_manager.broadcast({'type': 'web_release', 'release': service.status()})
    return service.status()


@app.get('/api/web/{name}')
async def web_endpoint(name: str, request: Request):
    return await web_release.render('/api/web/' + name, request.headers.get('x-ms-web', ''))


@app.get('/api/activity')
async def api_activity(request: Request):
    return await web_release.render('/api/activity', request.headers.get('x-ms-web', ''))


# ---------------------------------------------------------------- 脚本清单

@app.get('/api/emoticons/weibo')
def api_weibo_emoticons():
    from .emoticons import get_names
    return {"names": get_names()}


@app.get('/api/emoticons/weibo/{name}')
def api_weibo_emoticon(name: str):
    from .emoticons import get_emoticon
    path = get_emoticon(name)
    if not path:
        raise HTTPException(404, '暂无可用表情', headers={'Cache-Control': 'no-store'})
    return FileResponse(path, media_type='image/png', headers={
        'Cache-Control': 'private, max-age=86400', 'X-Content-Type-Options': 'nosniff'})

@app.post('/api/desktop/update-lock')
async def api_update_lock(request: Request, body: dict):
    # Only the owning Electron main process receives this per-launch token.
    token = os.environ.get('MS_DESKTOP_TOKEN', '')
    supplied = request.headers.get('x-desktop-token', '')
    if not token or not secrets.compare_digest(token, supplied):
        raise HTTPException(status_code=403, detail='Forbidden')
    action = body.get('action')
    if action == 'release':
        task_manager.release_update_lock()
    elif action not in ('status', 'acquire'):
        raise HTTPException(status_code=400, detail='Invalid action')
    return task_manager.update_state(acquire=action == 'acquire')

@app.get("/api/scripts")
async def api_scripts(request: Request):
    return await web_release.render('/api/scripts', request.headers.get('x-ms-web', ''))


# ---------------------------------------------------------------- 任务

@app.post("/api/tasks")
async def api_create_task(body: dict):
    script_id = body.get("script_id", "")
    params = body.get("params", {}) or {}
    try:
        task = await task_manager.create(script_id, params)
        return task
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/tasks")
def api_list_tasks():
    from .task_authors import enrich
    return enrich(task_manager.list_page(limit=50)["items"])


@app.get("/api/tasks/page")
def api_task_page(limit: int = 50, cursor: str | None = None, status: str | None = None, q: str | None = None,
                  include_hidden: bool = False, scope: str | None = None):
    try:
        from .task_authors import enrich
        page = task_manager.list_page(limit=limit, cursor=cursor, status=status, q=q, include_hidden=include_hidden, scope=scope)
        enrich(page['items'])
        return page
    except ValueError as error:
        raise HTTPException(400, str(error))


@app.get("/api/tasks/{task_id}")
def api_get_task(task_id: str):
    task = task_manager.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    from .task_authors import enrich
    return enrich([task])[0]


@app.post("/api/tasks/{task_id}/cancel")
async def api_cancel_task(task_id: str):
    ok = await task_manager.cancel(task_id)
    if not ok:
        raise HTTPException(status_code=400, detail="任务无法取消（可能已结束）")
    return {"ok": True}


@app.get("/api/tasks/{task_id}/logs")
def api_task_logs(task_id: str, after: int = 0, limit: int = 200, tail: bool = False):
    if not task_manager.get_task(task_id):
        raise HTTPException(404, "任务不存在")
    return task_manager.read_logs(task_id, after=after, limit=limit, tail=tail)


@app.post("/api/tasks/{task_id}/retry")
async def api_retry_task(task_id: str):
    try:
        task = await task_manager.retry(task_id)
        watcher.link_retry(task_id, task["id"])
        await _record_task_result(task_manager.get_task(task["id"]) or task)
        return task
    except ValueError as error:
        raise HTTPException(400, str(error))


@app.delete("/api/tasks/{task_id}")
async def api_delete_task(task_id: str):
    try:
        return {"ok": await task_manager.delete_record(task_id)}
    except ValueError as error:
        raise HTTPException(400, str(error))


@app.delete("/api/tasks/{task_id}/logs")
def api_delete_task_logs(task_id: str):
    if config.MAINTENANCE_ACTIVE:
        raise HTTPException(409, '维护期间不能删除日志')
    try:
        task_manager.delete_logs(task_id)
        return {"ok": True}
    except ValueError as error:
        raise HTTPException(400, str(error))


@app.post("/api/tasks/{task_id}/restore")
async def api_restore_task(task_id: str):
    return {"ok": await task_manager.restore_record(task_id)}


# ---------------------------------------------------------------- WebSocket

@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    service, pinned = web_release.manager, None
    try:
        if service and ws.query_params.get('web'):
            try:
                pinned = await service.pin(ws.query_params['web'])
            except HTTPException:
                # Task and recording events keep flowing to a previously opened page.
                pass
        storage = subscription_standby.status()
        if storage['message'] and storage['mode'] != 'primary':
            await ws.send_json({'type': 'notification', 'level': 'info', 'title': '订阅存储', 'text': storage['message']})
        task_manager.WS_CLIENTS.add(ws)
        while True:
            # 客户端心跳/空消息
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        if pinned:
            service.unpin(pinned)
        await task_manager.detach_socket(ws)


@app.get('/api/subscription-storage')
def subscription_storage():
    return subscription_standby.status()


# ---------------------------------------------------------------- 媒体库

def _safe_join(rel: str) -> str:
    """相对路径 -> 绝对路径，带穿越防护。"""
    return media_path(rel)


IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
VID_EXT = {".mp4", ".mov", ".m4v", ".webm"}


@app.get("/api/browse")
def api_browse(path: str = ""):
    """目录浏览器：列出指定相对目录下的子目录（供输出目录选择器）。"""
    from . import media_library as ml

    abs_path = _safe_join(path) if path else os.path.abspath(config.LIBRARY_ROOT)
    if not os.path.isdir(abs_path):
        raise HTTPException(status_code=404, detail="目录不存在")
    dirs = []
    try:
        for name in sorted(os.listdir(abs_path)):
            full = os.path.join(abs_path, name)
            if not os.path.isdir(full):
                continue
            try:
                media_path(os.path.relpath(full, config.LIBRARY_ROOT))
            except HTTPException:
                continue
            if name in ml._SKIP_DIRS or name.startswith("."):
                continue
            rel = os.path.relpath(full, config.LIBRARY_ROOT).replace("\\", "/")
            count = sum(
                1 for e in os.listdir(full)
                if os.path.isdir(os.path.join(full, e)) and ml._is_date_dir(e)
            )
            dirs.append({"name": name, "rel": rel, "entries": count})
    except OSError:
        pass
    return {"current": path or ".", "dirs": dirs}


@app.get("/api/preview")
def api_preview(dir: str):
    """输出预览：返回目录内媒体文件（图片/视频分类，相对路径）。"""
    abs_path = _safe_join(dir)
    if not os.path.isdir(abs_path):
        raise HTTPException(status_code=404, detail="目录不存在")

    images, videos = [], []
    for root, _dirs, files in os.walk(abs_path, followlinks=False):
        _dirs[:] = [name for name in _dirs if not name.startswith(".") and not os.path.islink(os.path.join(root, name))]
        for f in sorted(files):
            ext = os.path.splitext(f)[1].lower()
            full = os.path.join(root, f)
            rel = os.path.relpath(full, config.LIBRARY_ROOT).replace("\\", "/")
            try:
                media_path(rel, file_only=True)
            except HTTPException:
                continue
            if f.endswith("_cover.jpg"):
                # 官方封面是元数据（视频已自带画面），预览不单独展示
                continue
            if ext in IMG_EXT:
                images.append(rel)
            elif ext in VID_EXT:
                videos.append(rel)
    return {"dir": dir, "images": images, "videos": videos}


# ---------------------------------------------------------------- 订阅

@app.get("/api/subs")
def api_list_subs():
    return watcher.list_subs()


@app.get("/api/subs/scans")
def api_scan_history(sub_id: int | None = None, limit: int = 50, offset: int = 0):
    return {"items": watcher.list_scans(sub_id, limit=limit, offset=offset)}


@app.get("/api/subs/local-authors")
def api_local_authors():
    """本地存档作者（含可订阅的平台身份）。"""
    from . import sub_search
    return sub_search.local_authors()


@app.get("/api/subs/search")
async def api_search_blogger(request: Request, platform: str, q: str):
    """线上博主搜索：按粉丝数降序前 5。

    抖音触发人机验证时返回 captcha_required=True，前端引导用户完成一次
    有头验证（POST /api/subs/verify-douyin）后自动重搜。
    """
    from . import sub_search

    kw = (q or "").strip()
    if not kw or platform not in ("weibo", "douyin"):
        return {"results": []}
    if len(kw) > 500:
        raise HTTPException(400, '搜索内容过长，请输入昵称、ID 或主页链接')
    task = asyncio.create_task(sub_search.search_online_async(platform, kw))
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=.2)
            if await request.is_disconnected():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise HTTPException(499, '搜索已取消')
        results = await task
    except sub_search.CaptchaRequiredError:
        return {"results": [], "captcha_required": True}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"搜索失败: {redact_text(str(e))}")
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    return {"results": results}


@app.get("/api/subs/douyin-auth")
def api_douyin_auth_status():
    """抖音登录状态查询（供 UI 展示）。"""
    from . import douyin_auth
    return douyin_auth.auth_status()


@app.get("/api/subs/weibo-auth")
def api_weibo_auth_status():
    """Only local login metadata; never expose saved credentials."""
    from . import weibo_auth
    return weibo_auth.auth_status()


@app.post("/api/subs/login-weibo")
async def api_login_weibo():
    """A visible login window opens only after the user's explicit click."""
    from . import weibo_auth
    try:
        result = await weibo_auth.login_async()
        if result.get('ok'):
            from . import account_status
            account_status.changed('weibo')
        return result
    except asyncio.CancelledError:
        raise
    except Exception as error:
        raise HTTPException(502, redact_text(str(error))) from error


@app.post('/api/subs/{sub_id}/open-weibo')
async def api_open_weibo_profile(sub_id: int):
    from . import account_status
    from .weibo_client import WeiboAccessError
    sub = await asyncio.to_thread(watcher.get_sub, sub_id) if 0 < sub_id < 2**63 else None
    if not sub or sub['platform'] != 'weibo':
        raise HTTPException(404, '找不到这条微博订阅，请刷新订阅页面。')
    if account_status.snapshot()['items']['weibo']['status'] == 'expired':
        raise HTTPException(409, '微博登录已失效，请在设置中重新登录，或按住 Ctrl 点击，用当前浏览器打开。')
    try:
        await weibo_homepage.windows.open(sub['blogger_id'])
    except weibo_homepage.ProfileUnavailable as error:
        raise HTTPException(409, str(error)) from None
    except WeiboAccessError as error:
        raise HTTPException(502, str(error)) from None
    except Exception:
        # Browser exceptions can echo session data or navigation URLs.
        raise HTTPException(502, '微博窗口未能打开，请重试或按住 Ctrl 点击，用当前浏览器打开。') from None
    return {'ok': True}


@app.get('/api/subs/{sub_id}/avatar')
def api_avatar(sub_id: int):
    from .avatars import get_avatar
    path = get_avatar(sub_id)
    if not path:
        raise HTTPException(404, '暂无可用头像')
    return FileResponse(path, media_type='image/jpeg', headers={'Cache-Control': 'private, max-age=3600'})


@app.get('/api/authors/{platform}/{identity}/avatar')
def api_author_avatar(platform: str, identity: str):
    from .author_profiles import get_avatar
    path = get_avatar(platform, identity)
    if not path:
        raise HTTPException(404, '暂无可用头像')
    return FileResponse(path, media_type='image/jpeg', headers={'Cache-Control': 'private, max-age=3600'})


@app.post("/api/subs/login-douyin")
async def api_login_douyin():
    """打开可见浏览器窗口：用户完成滑块验证 + 扫码登录（最长 180 秒）。

    登录 cookies 导出到 app_data/douyin_cookies.json（仅本地），
    之后的抖音搜索/扫描/下载自动注入登录态。
    """
    from . import sub_search
    result = await sub_search.douyin_login_async()
    if result.get('ok'):
        from . import account_status
        account_status.changed('douyin')
    return result


@app.post("/api/subs/verify-douyin")
async def api_verify_douyin():
    """兼容旧路径：等价 login-douyin。"""
    return await api_login_douyin()


@app.post("/api/subs")
def api_add_sub(body: dict):
    platform = (body.get("platform") or "").strip()
    blogger_id = (body.get("blogger_id") or "").strip()
    if platform not in ('weibo', 'douyin') or not blogger_id:
        raise HTTPException(status_code=400, detail="platform 与 blogger_id 必填")
    try:
        return watcher.add_sub(
            platform=platform, blogger_id=blogger_id,
            nickname=(body.get('nickname') or '').strip(),
            homepage=(body.get('homepage') or '').strip(),
            interval_minutes=int(body.get('interval_minutes') or 30),
            avatar_url=str(body.get('avatar_url') or body.get('avatar') or ''),
            download_filter=body.get('download_filter'),
        )
    except (ValueError, TypeError) as error:
        raise HTTPException(400, str(error))


@app.patch("/api/subs/{sub_id}")
def api_update_sub(sub_id: int, body: dict):
    try:
        ok = watcher.update_sub(sub_id, **body)
    except (ValueError, TypeError) as error:
        raise HTTPException(400, str(error))
    if not ok:
        raise HTTPException(status_code=400, detail="无有效更新字段")
    return {"ok": True}


@app.delete("/api/subs/{sub_id}")
async def api_delete_sub(sub_id: int):
    if sub_id in live_service._active or sub_id in live_service._checks:
        raise HTTPException(409, '请先停止此博主的直播录制并等待检查结束')
    ok = watcher.remove_sub(sub_id)
    return {"ok": ok}


@app.get('/api/subs/{sub_id}/items')
def api_subscription_items(sub_id: int, limit: int = 20, offset: int = 0):
    return watcher.subscription_store.list_items(sub_id, limit=limit, offset=offset)


@app.get('/api/subs/refresh-all')
def api_refresh_all_status():
    return subscription_batch.snapshot()


@app.post('/api/subs/refresh-all')
async def api_refresh_all():
    try:
        return subscription_batch.start(_dispatch_new_items)
    except ValueError as error:
        raise HTTPException(409, str(error))


@app.post("/api/subs/{sub_id}/scan")
async def api_scan_sub(sub_id: int):
    subs = [s for s in watcher.list_subs() if s["id"] == sub_id]
    if not subs:
        raise HTTPException(status_code=404, detail="订阅不存在")
    try:
        result = await watcher.scan_sub(subs[0])
    except ValueError as error:
        raise HTTPException(409, str(error))
    if result["new_items"]:
        await _dispatch_new_items(result["new_items"])
    return result


# ---------------------------------------------------------------- 静态资源

# Never expose the entire directory: credentials, databases and source are not media.
@app.get("/media/{path:path}")
def api_media_file(path: str):
    return MediaFileResponse(media_path(path, file_only=True), headers={"X-Content-Type-Options": "nosniff"})

# 前端构建产物（存在才挂载）
_DIST = config.FRONTEND_DIST
if runtime.web_publishing or (os.path.isfile(os.path.join(_DIST, 'index.html')) and os.path.isdir(os.path.join(_DIST, 'assets'))):
    def public_file(name, **options):
        try:
            service = web_release.manager
            path = service.active.bundle.public(name) if service else web_bundle.child(Path(_DIST), name)
            if not path or not path.is_file():
                raise ValueError
        except (ValueError, OSError):
            raise HTTPException(404, '网页资源不存在') from None
        return FileResponse(path, **options)

    @app.api_route('/assets/{asset:path}', methods=['GET', 'HEAD'])
    async def serve_asset(asset: str):
        return public_file('assets/' + asset)

    @app.api_route('/licenses/{name:path}', methods=['GET', 'HEAD'])
    async def serve_license(name: str):
        return public_file('licenses/' + name)

    @app.api_route('/squirrel.png', methods=['GET', 'HEAD'])
    def serve_logo():
        return public_file('squirrel.png', media_type='image/png', headers={'Cache-Control': 'no-cache'})

    @app.get('/squirrel.svg', include_in_schema=False)
    def serve_legacy_logo():
        # A rolled-back web release can still reference its own SVG.
        try:
            return public_file('squirrel.svg', media_type='image/svg+xml')
        except HTTPException:
            return RedirectResponse('/squirrel.png', status_code=307)

    @app.get("/")
    async def serve_index():
        headers = {'Cache-Control': 'no-cache, max-age=0, must-revalidate'}
        if web_release.manager:
            return HTMLResponse(web_release.manager.active.bundle.html, headers=headers)
        return public_file('index.html', headers=headers)

    # SPA fallback：未知路径（非 API/媒体）返回 index.html，交给前端路由
    @app.exception_handler(404)
    async def spa_fallback(request, exc):
        path = request.url.path
        if (
            not path.startswith(("/api", "/media", "/assets", "/licenses", "/ws", "/squirrel.svg", "/squirrel.png"))
            and not path.startswith("/docs")
            and "text/html" in request.headers.get("accept", "")
        ):
            return await serve_index()
        return JSONResponse({"detail": "Not Found"}, status_code=404)
else:
    @app.get("/")
    async def serve_index_dev():
        return JSONResponse(
            {"status": "frontend 未构建，请先运行: cd frontend && npm run build"}
        )
