"""Disposable process ownership and the private scan/session boundary, offline."""
import asyncio
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from app import config, platform_worker as worker
from app.runtime import InstanceBusyError, InstanceLock
from app.scanners.common import run_sync_scan


def fixture_process(pipe, stop):
    if os.name != 'nt':
        os.setsid()
    request = json.loads(pipe.recv_bytes())
    if request.get('case') == 'reply':
        pipe.send_bytes(worker._encode({'value': os.getpid()}))
        return
    directory = Path(request['folder'])
    child = subprocess.Popen([sys.executable, '-B', '-c',
        "import sys,time; from pathlib import Path; from app.runtime import InstanceLock; "
        "p=Path(sys.argv[1]); lock=InstanceLock(p).acquire(); (p/'ready').touch(); time.sleep(12)",
        str(directory)], creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    try:
        limit = time.monotonic() + 8
        while not (directory / 'ready').exists() and time.monotonic() < limit:
            time.sleep(.01)
        if request['case'] == 'crash':
            os._exit(7)
        stop.wait(8)
        time.sleep(8)  # Simulate an unresponsive browser transport during shutdown.
    finally:
        child.terminate()
        child.wait()


class PlatformWorkerTests(unittest.IsolatedAsyncioTestCase):
    def test_private_pipe_returns_after_real_child_is_reaped(self):
        with patch.object(worker, '_serve', fixture_process):
            pid = worker._request({'case': 'reply'}, threading.Event(), 8)['value']
        self.assertNotEqual(os.getpid(), pid)
        self.assertNotIn(pid, [p.pid for p in multiprocessing.active_children()])

    def test_real_entrypoint_returns_error_without_scanning_a_platform(self):
        with self.assertRaisesRegex(RuntimeError, '平台或当前数据目录不匹配'):
            worker.verify_account('unsupported', threading.Event())

    def assert_released(self, directory):
        self.assertTrue((Path(directory) / 'ready').exists())
        deadline = time.monotonic() + 2
        while True:
            try:
                InstanceLock(directory).acquire().release()
                return
            except InstanceBusyError:
                if time.monotonic() >= deadline:
                    self.fail('descendant still owns its test resource')
                time.sleep(.02)

    def test_abnormal_exit_reaps_grandchild_before_returning_error(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(worker, '_serve', fixture_process):
            with self.assertRaisesRegex(RuntimeError, '进程意外退出'):
                worker._request({'case': 'crash', 'folder': folder}, threading.Event(), 10)
            self.assert_released(folder)

    async def test_cancelling_scan_reaps_hung_worker_and_descendant(self):
        with (tempfile.TemporaryDirectory() as folder, patch.object(worker, '_serve', fixture_process),
              patch.object(worker, '_GRACE', .2)):
            def scan(sub):
                return worker._request({'case': 'hang', 'folder': folder}, sub['_cancel_event'], 10)
            task = asyncio.create_task(run_sync_scan(scan, {}))
            try:
                async with asyncio.timeout(8):
                    while not (Path(folder) / 'ready').exists():
                        await asyncio.sleep(.02)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assert_released(folder)

    def test_only_owner_commits_checkpoint_and_scan_result_contains_no_credentials(self):
        from app import account_status, douyin_auth
        from app.scanners import douyin
        cookies = [{'name': 'sample', 'value': 'private-fixture'}]
        result = {'items': [], 'coverage': {'reason': 'platform_end'}}
        def collect(sub, checkpoint):
            checkpoint('old-revision', verified_cookies=cookies)
            return result
        def local_request(request, cancel, timeout):
            return worker._execute({**request, 'data_dir': config.DATA_DIR}, cancel)
        with (patch.object(douyin, '_scan_sync', side_effect=collect),
              patch.object(worker, '_request', side_effect=local_request),
              patch.object(douyin_auth, 'record_scan_session', side_effect=[False, True]) as commit,
              patch.object(account_status, 'wake') as wake):
            sub = {'platform': 'douyin', 'blogger_id': 'sample', '_cancel_event': threading.Event()}
            self.assertEqual(worker.scan(sub), result)
            wake.assert_not_called()
            self.assertEqual(worker.scan(sub), result)
            commit.assert_called_with(revision='old-revision', verified_cookies=cookies)
            wake.assert_called_once_with('douyin')

    def test_scan_refuses_changed_database_before_opening_browser(self):
        from app.scanners import weibo
        with patch.object(weibo, '_scan_sync') as scan, self.assertRaisesRegex(ValueError, '目录已变化'):
            worker._execute({'platform': 'weibo', 'action': 'scan', 'data_dir': config.DATA_DIR,
                             'database': 'other-database'}, threading.Event())
        scan.assert_not_called()
