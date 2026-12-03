"""One disposable process per subscription scan or online account check."""
import json
import multiprocessing
from multiprocessing.connection import wait
import os
import signal
import threading
import time

from . import config
from .redaction import redact_text

_LIMIT = 64 * 1024 * 1024
_GRACE = 5


def _encode(value):
    data = json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
    if len(data) > _LIMIT:
        raise ValueError('平台检查结果超过大小限制，未提交本次结果')
    return data


def _execute(request, stop):
    platform = request['platform']
    if platform not in ('weibo', 'douyin') or request['data_dir'] != config.DATA_DIR:
        raise ValueError('平台或当前数据目录不匹配')
    if request['action'] == 'account':
        from .account_status import _verify
        return {'value': _verify(platform, stop)}
    if request['action'] != 'scan' or request['database'] != config.DB_PATH:
        raise ValueError('扫描数据目录已变化，请等待后台切换后重试')
    sub = {**request['sub'], 'platform': platform, '_cancel_event': stop}
    if platform == 'weibo':
        from .scanners import weibo
        return {'value': weibo._scan_sync(sub)}
    from .scanners import douyin
    proof = {}

    def checkpoint(revision, **evidence):
        if revision:
            proof.update(revision=revision, **evidence)

    return {'value': douyin._scan_sync(sub, checkpoint), 'checkpoint': proof}


def _serve(pipe, stop):
    # Browsers only start after the parent owns the Windows job or this child
    # has its own POSIX process group. A dying parent also signals the browser.
    if os.name != 'nt':
        os.setsid()
    parent = multiprocessing.parent_process()

    def parent_exited():
        wait([parent.sentinel])
        stop.set()
        if os.name != 'nt':
            time.sleep(_GRACE)
            os.killpg(os.getpid(), signal.SIGKILL)

    threading.Thread(target=parent_exited, daemon=True).start()
    try:
        request = json.loads(pipe.recv_bytes(_LIMIT))
        if stop.is_set():
            return
        try:
            reply = _encode(_execute(request, stop))
        except Exception as error:
            reply = _encode({'error': redact_text(str(error))[:2048] or '平台检查失败'})
        pipe.send_bytes(reply)
    except (EOFError, BrokenPipeError):
        pass
    finally:
        pipe.close()


def _windows_job(pid):
    """Keep any browser grandchildren owned as well, including on service exit."""
    import win32api
    import win32con
    import win32job
    job = win32job.CreateJobObject(None, '')
    try:
        info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        info['BasicLimitInformation']['LimitFlags'] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
        process = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, pid)
        try:
            win32job.AssignProcessToJobObject(job, process)
        finally:
            process.Close()
    except BaseException:
        job.Close()
        raise
    return job


def _request(request, cancel, timeout):
    if cancel.is_set():
        raise RuntimeError('平台检查已取消')
    payload = _encode({**request, 'data_dir': config.DATA_DIR})
    ctx = multiprocessing.get_context('spawn')
    stop = ctx.Event()
    pipe, child = ctx.Pipe()
    process = ctx.Process(target=_serve, args=(child, stop), name='Media Squirrel platform check', daemon=True)
    job = None
    try:
        process.start()
        child.close()
        if os.name == 'nt':
            job = _windows_job(process.pid)
        pipe.send_bytes(payload)
        deadline = time.monotonic() + timeout
        while not cancel.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('平台检查进程超时，稍后可重试')
            if pipe.poll(min(.25, remaining)):
                try:
                    reply = json.loads(pipe.recv_bytes(_LIMIT))
                except (EOFError, OSError, ValueError) as error:
                    raise RuntimeError('平台检查进程意外退出或结果不完整') from error
                if 'error' in reply:
                    raise RuntimeError(reply['error'])
                return reply
        raise RuntimeError('平台检查已取消')
    finally:
        stop.set()
        child.close()
        pipe.close()
        if process.pid is not None:
            # Keep the child PID reserved until its entire group is cleaned up,
            # even if the child crashed and left a browser behind.
            exited = wait([process.sentinel], timeout=_GRACE)
            if job is not None:
                job.Close()
            if os.name != 'nt':
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass  # The child can be cancelled before setsid().
            if not exited:
                process.kill()
            process.join()
        process.close()


def scan(sub):
    request = {'action': 'scan', 'platform': sub['platform'], 'database': config.DB_PATH,
               'sub': {key: sub[key] for key in ('id', 'blogger_id', 'download_filter', 'scan_options') if key in sub}}
    timeout = sub.get('scan_options', {}).get('timeout_seconds', 60) + 30
    reply = _request(request, sub['_cancel_event'], timeout)
    # Only the owner may commit a refreshed login under its session revision
    # lock. Private evidence never enters the scan history, UI or diagnostics.
    proof = reply.get('checkpoint')
    if proof and not sub['_cancel_event'].is_set():
        from . import account_status, douyin_auth
        if douyin_auth.record_scan_session(**proof):
            account_status.wake('douyin')
    return reply['value']


def verify_account(platform, stop):
    reply = _request({'action': 'account', 'platform': platform}, stop, 40)
    value = reply['value']
    return value if value in ('signed_in', 'expired', 'unknown') else 'unknown'
