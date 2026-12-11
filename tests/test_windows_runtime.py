"""Windows integration uses temporary files and mocked OS effects only."""
from contextlib import ExitStack, nullcontext
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from app import config, script_registry, windows_api, windows_runtime as windows


class WindowsRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = self.stack.enter_context(tempfile.TemporaryDirectory())
        # Windows hosted runners may expose TEMP through an 8.3 alias.
        self.root = Path(root).resolve()
        self.source = self.root / 'Media Squirrel'
        self.source.mkdir()
        (self.source / 'run.py').write_text('# fixture', encoding='utf-8')
        self.python = self.root / 'python.exe'
        self.python.write_bytes(b'fixture')
        self.pythonw = self.root / 'pythonw.exe'
        self.pythonw.write_bytes(b'fixture')
        self.host = self.root / 'MediaSquirrel.exe'
        self.host.touch()
        self.host_path = self.stack.enter_context(patch.object(windows.windows_host, 'host_path', return_value=self.host))
        self.build_host = self.stack.enter_context(patch.object(windows.windows_host, 'ensure_host', return_value=self.host))
        self.stack.enter_context(patch.object(windows, 'IS_WINDOWS', True))
        # Exercise the mocked Windows branch on Linux CI too; never launch it.
        self.stack.enter_context(patch.object(subprocess, 'CREATE_NO_WINDOW', 0x08000000, create=True))
        self.stack.enter_context(patch.object(sys, 'executable', str(self.python)))
        self.stack.enter_context(patch.object(config, 'SOURCE_DIR', str(self.source)))
        self.stack.enter_context(patch.object(config, 'PATHS_FILE', str(self.source / '.mediasquirrel.local.json')))
        self.stack.enter_context(patch.object(config, 'PORT', 8642))
        self.stack.enter_context(patch.dict(windows.os.environ, {name: '' for name in windows.PATH_OVERRIDES}))
        self.registry = MagicMock(HKEY_CURRENT_USER='current-user', REG_SZ=1, REG_BINARY=3,
                                  KEY_READ=2, KEY_SET_VALUE=4, KEY_WOW64_64KEY=256)
        self.values = {'UnrelatedApp': 'untouched'}
        self.approvals = {}
        self.registry.OpenKey.side_effect = self.registry.CreateKeyEx.side_effect = (
            lambda _user, path, _reserved, _access: nullcontext(path))
        self.registry.QueryValueEx.side_effect = self.query
        self.registry.SetValueEx.side_effect = self.set_value
        self.registry.DeleteValue.side_effect = lambda _key, name: self.values.pop(name, None)
        self.stack.enter_context(patch.object(windows, '_registry', return_value=self.registry))
        self.link = None
        self.shortcut = self.stack.enter_context(patch.object(windows.startup_shortcut, 'shortcut', side_effect=self.manage_shortcut))

    def manage_shortcut(self, action='read', *, value=None, content=None):
        if action == 'write':
            self.link = {**value, 'content': json.dumps(value)}
        elif action == 'remove':
            self.link = None
        elif action == 'restore':
            self.link = {**json.loads(content), 'content': content} if content else None
        return self.link

    def query(self, path, name):
        try:
            if path == windows.RUN_KEY:
                return self.values[name], self.registry.REG_SZ
            return self.approvals[path, name]
        except KeyError:
            raise FileNotFoundError(name) from None

    def set_value(self, path, name, _reserved, kind, value):
        if path == windows.RUN_KEY:
            self.values[name] = value
        else:
            self.approvals[path, name] = (value, kind)

    def test_status_is_read_only_and_default_disabled(self):
        status = windows.startup_status()
        self.assertTrue(status['supported'])
        self.assertTrue(status['available'])
        self.assertFalse(status['enabled'])
        self.build_host.assert_not_called()
        self.registry.SetValueEx.assert_not_called()
        self.registry.CreateKeyEx.assert_not_called()

    def test_startup_current_user_enable_and_disable_only_own_value(self):
        status = windows.set_startup(True)
        self.assertTrue(status['enabled'])
        self.assertTrue(status['matches_current'])
        self.assertEqual(status['method'], 'shortcut')
        self.assertNotIn(windows.RUN_NAME, self.values)
        command = self.link['target'] + ' ' + self.link['arguments']
        self.assertEqual(self.link['target'], str(self.host))
        self.assertNotIn('pythonw.exe', command)
        self.assertIn('"' + str(self.source / 'run.py') + '"', command)
        self.assertIn('--no-browser', command)
        self.assertNotIn('--paths-file', command)
        self.assertIn('--autostart', command)
        self.assertEqual(self.link['working_directory'], str(self.source))
        self.assertFalse(windows.set_startup(False)['enabled'])
        self.assertEqual(self.values, {'UnrelatedApp': 'untouched'})

    def test_stale_registration_is_detected_and_can_be_updated(self):
        self.values[windows.RUN_NAME] = 'old-launcher'
        self.assertFalse(windows.startup_status()['matches_current'])
        self.assertTrue(windows.set_startup(True)['matches_current'])

    def test_windows_disabled_a_correct_shortcut_and_explicit_enable_repairs_only_its_switch(self):
        windows.set_startup(True)
        original_link = dict(self.link)
        for state in (3, 7):
            with self.subTest(state=state):
                disabled = state.to_bytes(4, 'little') + b'disabled'
                other = (windows._SHORTCUT_APPROVAL[0], 'Another app.lnk')
                self.approvals = {windows._SHORTCUT_APPROVAL: (disabled, self.registry.REG_BINARY),
                                  other: (disabled, self.registry.REG_BINARY)}
                self.registry.SetValueEx.reset_mock()
                self.shortcut.reset_mock()
                status = windows.startup_status()
                self.assertFalse(status['enabled'])
                self.assertTrue(status['matches_current'])
                self.assertIn('Windows 已禁用', status['message'])
                self.registry.SetValueEx.assert_not_called()
                self.assertTrue(windows.set_startup(True)['enabled'])
                self.assertEqual(self.approvals[windows._SHORTCUT_APPROVAL],
                                 (bytes([state-1]) + bytes(11), self.registry.REG_BINARY))
                self.assertEqual(self.approvals[other][0], disabled)
                self.assertEqual(self.link, original_link)
                self.assertFalse(any(call.args for call in self.shortcut.call_args_list))

    def test_unrecognized_or_malformed_windows_state_is_not_overwritten(self):
        windows.set_startup(True)
        for record in ((bytes([9]) + bytes(11), self.registry.REG_BINARY),
                       (bytes([2]), self.registry.REG_BINARY), ('unexpected', self.registry.REG_SZ)):
            with self.subTest(record=record):
                self.approvals[windows._SHORTCUT_APPROVAL] = record
                self.assertFalse(windows.startup_status()['available'])
                with self.assertRaisesRegex(RuntimeError, '无法识别'):
                    windows.set_startup(True)
                self.registry.SetValueEx.assert_not_called()
                self.assertEqual(self.approvals[windows._SHORTCUT_APPROVAL], record)

    def test_windows_block_survives_remove_and_is_cleared_only_on_explicit_reenable(self):
        windows.set_startup(True)
        blocked = (bytes([3])+bytes(11), self.registry.REG_BINARY)
        self.approvals[windows._SHORTCUT_APPROVAL] = blocked
        self.assertFalse(windows.set_startup(False)['enabled'])
        self.assertEqual(self.approvals[windows._SHORTCUT_APPROVAL], blocked)
        self.assertTrue(windows.set_startup(True)['enabled'])

    def test_failed_migration_restores_exact_shell_disable_flag_and_timestamp(self):
        self.values[windows.RUN_NAME] = 'old-launcher'
        blocked = (bytes([3, 0, 0, 0])+b'old-time', self.registry.REG_BINARY)
        self.approvals[windows._SHORTCUT_APPROVAL] = blocked
        self.registry.DeleteValue.side_effect = PermissionError('legacy entry is busy')
        with self.assertRaises(PermissionError):
            windows.set_startup(True)
        self.assertIsNone(self.link)
        self.assertEqual(self.approvals[windows._SHORTCUT_APPROVAL], blocked)
        self.assertEqual(self.values[windows.RUN_NAME], 'old-launcher')

    def test_failed_windows_readback_cannot_claim_success(self):
        windows.set_startup(True)
        blocked = (bytes([3])+bytes(11), self.registry.REG_BINARY)
        self.approvals[windows._SHORTCUT_APPROVAL] = blocked
        self.registry.SetValueEx.side_effect = lambda *args: None
        with self.assertRaisesRegex(RuntimeError, '无法核实'):
            windows.set_startup(True)
        self.assertEqual(self.approvals[windows._SHORTCUT_APPROVAL], blocked)

    def test_legacy_run_and_shortcut_use_separate_windows_switches(self):
        self.values[windows.RUN_NAME] = 'old-launcher'
        blocked = (bytes([3])+bytes(11), self.registry.REG_BINARY)
        self.approvals[windows._RUN_APPROVAL] = blocked
        self.assertFalse(windows.startup_status()['enabled'])
        self.assertTrue(windows.set_startup(True)['enabled'])
        self.assertEqual(self.approvals, {windows._RUN_APPROVAL: blocked})

    def test_disable_still_works_when_runtime_is_missing(self):
        self.values[windows.RUN_NAME] = 'old-launcher'
        self.host_path.side_effect = RuntimeError('runtime missing')
        status = windows.startup_status()
        self.assertTrue(status['enabled'])
        self.assertFalse(status['available'])
        self.assertFalse(windows.set_startup(False)['enabled'])

    def test_failed_upgrade_keeps_existing_pythonw_shortcut_and_windows_switch(self):
        args = subprocess.list2cmdline([*windows._startup_arguments(), '--autostart'])
        self.manage_shortcut('write', value={'target': str(self.pythonw), 'arguments': args, 'working_directory': str(self.source)})
        original = dict(self.link)
        self.approvals[windows._SHORTCUT_APPROVAL] = (bytes([3]) + bytes(11), self.registry.REG_BINARY)
        self.assertFalse(windows.startup_status()['matches_current'])
        self.build_host.side_effect = RuntimeError('compiler unavailable')
        with self.assertRaisesRegex(RuntimeError, 'compiler unavailable'):
            windows.set_startup(True)
        self.assertEqual(self.link, original)
        self.registry.SetValueEx.assert_not_called()

    def test_invalid_enable_and_long_command_do_not_write_registry(self):
        for invalid in ('true', 1, None):
            with self.assertRaises(ValueError):
                windows.set_startup(invalid)
        with patch.object(config, 'PATHS_FILE', str(self.root / ('x' * 220 + '.json'))):
            with self.assertRaisesRegex(RuntimeError, '260'):
                windows.startup_command()
            # Startup shortcuts do not inherit the legacy Run value limit.
            self.assertTrue(windows.set_startup(True)['matches_current'])
        self.registry.SetValueEx.assert_not_called()

    def test_temporary_path_override_rejects_enable_but_allows_disable(self):
        self.values[windows.RUN_NAME] = 'old-launcher'
        with patch.dict(windows.os.environ, {'MS_LIBRARY_DIR': str(self.root)}):
            with self.assertRaisesRegex(RuntimeError, '临时路径'):
                windows.set_startup(True)
            self.assertFalse(windows.set_startup(False)['enabled'])
        self.registry.SetValueEx.assert_not_called()

    def test_custom_paths_file_and_port_are_explicit(self):
        # This checks command arguments, not host-specific TEMP path length.
        # A paths file need not exist while constructing a startup command.
        paths = Path(self.root.anchor) / 'ms-paths.json'
        with patch.object(config, 'PATHS_FILE', str(paths)), patch.object(config, 'PORT', 9000):
            command = windows.startup_command()
        self.assertIn('--port 9000', command)
        self.assertIn('--paths-file ' + subprocess.list2cmdline([str(paths)]), command)
        self.assertLessEqual(len(command.encode('utf-16-le')) // 2, 260)

    def test_permission_denied_returns_actionable_status(self):
        self.registry.OpenKey.side_effect = PermissionError('registry denied')
        self.assertIn('registry denied', windows.startup_status()['message'])
        self.assertFalse(windows.startup_status()['available'])
        with self.assertRaises(PermissionError):
            windows.set_startup(False)

    def test_legacy_removal_failure_restores_shortcut_and_preserves_registration(self):
        self.values[windows.RUN_NAME] = 'old-launcher'
        self.link = {'target': 'old-python', 'arguments': 'old-args', 'working_directory': 'old-source'}
        self.link['content'] = json.dumps(self.link)
        previous = dict(self.link)
        self.registry.DeleteValue.side_effect = PermissionError('cannot remove legacy entry')
        with self.assertRaises(PermissionError):
            windows.set_startup(True)
        self.assertEqual(self.link, previous)
        self.assertEqual(self.values[windows.RUN_NAME], 'old-launcher')

    def test_incorrect_shortcut_readback_rolls_back_before_removing_legacy_entry(self):
        self.values[windows.RUN_NAME] = 'old-launcher'
        def incorrect(action='read', **kwargs):
            result = self.manage_shortcut(action, **kwargs)
            return {**result, 'working_directory': 'wrong-directory'} if action == 'write' else result
        self.shortcut.side_effect = incorrect
        with self.assertRaisesRegex(RuntimeError, '核实'):
            windows.set_startup(True)
        self.assertIsNone(self.link)
        self.registry.DeleteValue.assert_not_called()
        self.assertEqual(self.values[windows.RUN_NAME], 'old-launcher')

    def test_shortcut_with_wrong_working_directory_needs_repair(self):
        windows.set_startup(True)
        self.link['working_directory'] = str(self.root)
        self.assertFalse(windows.startup_status()['matches_current'])
        self.assertTrue(windows.set_startup(True)['matches_current'])

    def test_windowless_parent_downloads_use_same_environment_console_python(self):
        with patch.object(sys, 'executable', str(self.pythonw)):
            self.assertEqual(script_registry._launcher_argv(), [str(self.python), '-u'])
        self.python.unlink()
        with self.assertRaisesRegex(RuntimeError, 'python.exe'):
            windows.console_python(self.pythonw)

    def test_background_launch_uses_argument_vector_cwd_and_hidden_child(self):
        with patch.object(windows.subprocess, 'Popen') as launch:
            windows.launch_background(['--background', '--port', '9001'])
        argv = launch.call_args.args[0]
        self.assertEqual(argv[:2], [str(self.host), str(self.source / 'run.py')])
        self.assertIn('--background-child', argv)
        self.assertNotIn('--background', argv)
        self.assertEqual(launch.call_args.kwargs['cwd'], str(self.source))
        self.assertEqual(launch.call_args.kwargs['creationflags'], subprocess.CREATE_NO_WINDOW)
        self.assertEqual(launch.call_args.kwargs['stdin'], subprocess.DEVNULL)

    def test_folder_opens_only_allowlisted_existing_directory(self):
        with patch.object(windows.os, 'startfile', create=True) as show, \
                patch.object(config, 'LIBRARY_ROOT', str(self.source)):
            windows.open_directory('library')
            show.assert_called_once_with(str(self.source.resolve()), 'explore')
            for target in ('../', str(self.root), 'https://example.com'):
                with self.assertRaises(ValueError):
                    windows.open_directory(target)
            self.assertEqual(show.call_count, 1)

    def test_settings_body_rejects_extra_fields_and_non_booleans(self):
        with patch.object(windows, 'set_startup') as change:
            for body in ({'enabled': 'true'}, {'enabled': True, 'command': 'anything'}, {}):
                with self.assertRaises(HTTPException) as failure:
                    windows_api.change_startup(body)
                self.assertEqual(failure.exception.status_code, 400)
            change.assert_not_called()
        with patch.object(windows, 'open_directory') as show:
            with self.assertRaises(HTTPException):
                windows_api.open_directory({'kind': 'library', 'path': 'anything'})
            show.assert_not_called()


class LogAndTrayTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        isolated_data = patch.object(config, 'DATA_DIR', temporary.name)
        isolated_data.start()
        self.addCleanup(isolated_data.stop)

    def test_logs_redact_across_print_writes_and_bound_overlong_lines(self):
        logger = MagicMock()
        stream = windows.LogStream(logger)
        stream.write('Cookie: ')
        stream.flush()
        stream.write('private-value\n')
        stream.write('token=')
        stream.write('x' * 20000)
        stream.write('tail-must-not-appear\n')
        stream.close()
        text = '\n'.join(call.args[0] for call in logger.info.call_args_list)
        self.assertNotIn('private-value', text)
        self.assertNotIn('tail-must-not-appear', text)
        self.assertNotIn('xxxxxxxx', text)
        self.assertLess(len(text), 17000)

    def test_log_rotation_keeps_task_logs_untouched(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            unrelated = directory / 'task-example.log'
            unrelated.write_text('keep task history', encoding='utf-8')
            for number in range(8):
                (directory / f'startup-20200101-{number}.log').write_text('old', encoding='utf-8')
            path, stream, handler = windows.configure_background_logging(directory)
            try:
                handler.maxBytes = 200
                for _ in range(15):
                    stream.write('a short runtime log line\n')
                self.assertTrue(path.is_file())
                self.assertTrue(path.with_name(path.name + '.1').is_file())
                self.assertLessEqual(len(list(directory.glob('startup-*.log'))), 5)
                self.assertEqual(unrelated.read_text(), 'keep task history')
            finally:
                stream.close()
                handler.close()

    def test_busy_tray_exit_confirmation_and_cleanup_indicator(self):
        import run
        server = MagicMock(should_exit=False)
        tray = MagicMock()
        with patch.object(run, '_tray_activity', return_value={'running': 1, 'queued': 2, 'scanning': 1}), \
                patch.object(windows, 'message_box', return_value=False) as confirm:
            run._request_tray_exit(server, tray)
            self.assertFalse(server.should_exit)
            tray.stop.assert_not_called()
            confirm.return_value = True
            run._request_tray_exit(server, tray)
            self.assertTrue(server.should_exit)
            self.assertIn('清理', tray.title)
            tray.stop.assert_not_called()
            # Windows refreshes on open, never from the confirmation thread.
            self.assertEqual(tray.update_menu.call_count, int(windows.os.name != 'nt'))

    def test_busy_confirmation_does_not_block_tray_or_open_duplicate_prompts(self):
        import run
        service = MagicMock(should_exit=False)
        entered, release, completed = threading.Event(), threading.Event(), threading.Event()
        def wait_for_choice(server, tray):
            entered.set()
            release.wait(3)
            completed.set()
        with patch.object(run, '_request_tray_exit', side_effect=wait_for_choice) as confirm:
            handler = run._tray_exit_handler(service)
            try:
                handler(MagicMock())
                self.assertTrue(entered.wait(1))
                self.assertFalse(completed.is_set())
                handler(MagicMock())
                confirm.assert_called_once()
                self.assertFalse(service.should_exit)
            finally:
                release.set()
                self.assertTrue(completed.wait(1))

    def test_idle_tray_exit_does_not_ask_and_waits_for_worker(self):
        import run
        server = MagicMock(should_exit=False)
        tray = MagicMock()
        with patch.object(run, '_tray_activity', return_value={'running': 0, 'queued': 0, 'scanning': 0}), \
                patch.object(windows, 'message_box') as confirm:
            run._request_tray_exit(server, tray)
            confirm.assert_not_called()
            self.assertTrue(server.should_exit)
            tray.stop.assert_not_called()
        finished = threading.Event()
        finished.set()
        run._watch_backend(finished, tray, threading.Event(), MagicMock())
        tray.stop.assert_called_once()

    def test_hidden_tray_failure_requests_normal_backend_shutdown(self):
        import run
        from app import runtime
        worker = MagicMock()
        worker.is_alive.return_value = True
        service = MagicMock(started=True, should_exit=False)
        with patch.object(sys, 'argv', ['run.py', '--no-browser']), \
                patch.object(run, '_BACKGROUND', True), \
                patch('app.windows_host.relaunch_if_needed', return_value=False), \
                patch.object(runtime, 'probe_server', return_value=None), \
                patch.object(runtime, 'port_in_use', return_value=False), \
                patch.object(runtime, 'runtime_identity', return_value={}), \
                patch.object(runtime, 'ensure_frontend'), \
                patch.object(run.uvicorn, 'Server', return_value=service), \
                patch.object(run.threading, 'Thread', return_value=worker), \
                patch.object(run, '_run_tray', side_effect=RuntimeError('tray missing')):
            with self.assertRaisesRegex(RuntimeError, '后台服务将正常退出'):
                run.main()
        self.assertTrue(service.should_exit)
        worker.join.assert_called_once()

    def test_long_startup_keeps_tray_and_does_not_abort_healthy_worker(self):
        import run
        from app import runtime
        worker = MagicMock()
        worker.is_alive.return_value = True
        service = MagicMock(started=False, should_exit=False)
        def tray(_url, actual, _worker):
            self.assertIs(actual, service)
            self.assertFalse(actual.should_exit)
            self.assertIn('正在启动', run._tray_status(actual))
            # Simulate eventual successful startup, then normal user exit.
            actual.started = True
            actual.should_exit = True
        with patch.object(sys, 'argv', ['run.py', '--no-browser']), \
                patch.object(run, '_BACKGROUND', True), \
                patch('app.windows_host.relaunch_if_needed', return_value=False), \
                patch.object(runtime, 'probe_server', return_value=None), \
                patch.object(runtime, 'port_in_use', return_value=False), \
                patch.object(runtime, 'runtime_identity', return_value={}), \
                patch.object(runtime, 'ensure_frontend'), \
                patch.object(run.uvicorn, 'Server', return_value=service), \
                patch.object(run.threading, 'Thread', return_value=worker), \
                patch('time.sleep') as wait, \
                patch.object(run, '_run_tray', side_effect=tray) as show:
            run.main()
        self.assertEqual(wait.call_count, 200)
        show.assert_called_once()
        worker.join.assert_called_once()

    def test_tray_status_distinguishes_starting_running_and_stopping(self):
        import run
        service = MagicMock(started=False, should_exit=False)
        with patch.object(run, '_tray_activity', return_value={'running': 1, 'queued': 2, 'scanning': 3}) as activity:
            self.assertIn('正在启动', run._tray_status(service))
            activity.assert_not_called()
            service.started = True
            self.assertEqual(run._tray_status(service), '下载：1 · 扫描：3 · 排队：2')
            activity.return_value = {'recording': 1, 'running': 0, 'scanning': 0, 'queued': 0}
            self.assertEqual(run._tray_status(service), '录播：1')
            activity.return_value = {}
            self.assertEqual(run._tray_status(service), '空闲')
            service.should_exit = True
            self.assertIn('正在退出', run._tray_status(service))


if __name__ == '__main__':
    unittest.main()
