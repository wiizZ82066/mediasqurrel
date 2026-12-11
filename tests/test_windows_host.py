"""Source host checks: no service, registry changes or production cache writes."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from textwrap import dedent
import unittest
from unittest.mock import patch

from app import config, windows_host as host


class HostLaunchTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(host, 'IS_WINDOWS', True))
        self.stack.enter_context(patch.dict(os.environ, {'MS_BRANDED_HOST': ''}))
        self.stack.enter_context(patch.object(subprocess, 'CREATE_NO_WINDOW', 0x08000000, create=True))
        self.exe = Path('fixture host.exe')
        self.build = self.stack.enter_context(patch.object(host, 'ensure_host', return_value=self.exe))
        self.launch = self.stack.enter_context(patch.object(subprocess, 'Popen'))

    def test_current_host_does_not_recurse_but_parent_marker_does_not_hide_child(self):
        with patch.object(host, 'current_host', return_value=self.exe), patch.object(host, 'host_path', return_value=self.exe), \
                patch('multiprocessing.set_executable') as select:
            self.assertFalse(host.relaunch_if_needed(['--background-child']))
            select.assert_called_once_with(str(self.exe))
        self.build.assert_not_called()
        self.launch.assert_not_called()
        with patch.dict(os.environ, {'MS_BRANDED_HOST': 'old-parent-pid'}):
            self.launch.return_value.wait.return_value = 0
            self.assertTrue(host.relaunch_if_needed(['--background-child']))
        self.launch.assert_called_once()

    def test_arguments_remain_separate_and_background_host_is_hidden(self):
        self.launch.return_value.wait.side_effect = subprocess.TimeoutExpired('fixture', .5)
        args = ['--background-child', '--paths-file', 'fixture path/中文 config.json', '--port', '9000']
        self.assertTrue(host.relaunch_if_needed(args))
        command = self.launch.call_args.args[0]
        self.assertEqual(command, [str(self.exe), str(Path(config.SOURCE_DIR) / 'run.py'), *args])
        self.assertEqual(self.launch.call_args.kwargs['creationflags'], subprocess.CREATE_NO_WINDOW)
        self.assertFalse(self.launch.call_args.kwargs.get('shell', False))

    def test_failed_build_or_child_falls_back_to_existing_python(self):
        with patch('builtins.print'):
            self.build.side_effect = RuntimeError('compiler unavailable')
            self.assertFalse(host.relaunch_if_needed([]))
            self.launch.assert_not_called()
            self.build.side_effect = None
            self.launch.return_value.wait.return_value = 126
            self.assertFalse(host.relaunch_if_needed([]))

    def test_console_launcher_does_not_build_a_host(self):
        import run
        with patch.object(run, '_BACKGROUND', False), \
                patch.object(sys, 'argv', ['run.py', '--no-tray', '--no-browser']), \
                patch('app.runtime.runtime_identity', side_effect=RuntimeError('fixture stop')):
            with self.assertRaisesRegex(SystemExit, 'fixture stop'):
                run.main()
        self.build.assert_not_called()

    def test_background_launcher_defers_service_start_to_host(self):
        import run
        with patch.object(run, '_BACKGROUND', True), \
                patch.object(sys, 'argv', ['run.py', '--background-child', '--no-browser']), \
                patch.object(host, 'relaunch_if_needed', return_value=True) as relaunch, \
                patch('app.runtime.coordinate_startup') as coordinate:
            run.main()
        relaunch.assert_called_once_with(['--background-child', '--no-browser'])
        coordinate.assert_not_called()


@unittest.skipUnless(os.name == 'nt', 'Native host requires Windows')
class NativeHostTests(unittest.TestCase):
    def test_native_host_keeps_interpreter_child_pipes_and_repairs_cache(self):
        try:
            _, _, compiler, _ = host.host_inputs()
            if not compiler.is_file():
                self.skipTest('No local C# compiler')
        except RuntimeError as error:
            self.skipTest(str(error))
        with tempfile.TemporaryDirectory(prefix='host fixture ') as temporary, \
                patch.dict(os.environ, {'LOCALAPPDATA': temporary}):
            executable = host.ensure_host()
            result = Path(temporary) / '中文 probe.json'
            script = (
                'import ctypes,json,os,pathlib,subprocess,sys; '
                'buf=ctypes.create_unicode_buffer(32768); '
                'ctypes.windll.kernel32.GetModuleFileNameW(None,buf,len(buf)); '
                'child=subprocess.run([sys.executable,"-X","utf8","-c","print(chr(0x677e))"],'
                'capture_output=True,text=True,encoding="utf-8",check=True,'
                'creationflags=subprocess.CREATE_NO_WINDOW); '
                'pathlib.Path(sys.argv[1]).write_text(json.dumps({'
                '"process":buf.value,"prefix":sys.prefix,"executable":sys.executable,'
                '"marker":os.environ.get("MS_BRANDED_HOST"),"pid":os.getpid(),'
                '"child":child.stdout}),encoding="utf-8")')
            subprocess.run([str(executable), '-I', '-c', script, str(result)],
                           check=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
            details = json.loads(result.read_text(encoding='utf-8'))
            self.assertEqual(Path(details['process']), executable)
            self.assertEqual(Path(details['executable']).resolve(), Path(sys.executable).resolve())
            self.assertEqual(Path(details['prefix']).resolve(), Path(sys.prefix).resolve())
            self.assertEqual(details['marker'], str(details['pid']))
            self.assertEqual(details['child'].strip(), '松')
            # Exercise the same pipe and spawn entry points used by downloads and scans.
            worker = Path(temporary) / 'worker probe.py'
            worker.write_text(dedent('''\
                import multiprocessing as mp
                from pathlib import Path
                import subprocess
                import sys
                from _winapi import GetModuleFileName

                def report(conn):
                    conn.send(GetModuleFileName(0))
                    conn.close()

                if __name__ == '__main__':
                    sys.path.insert(0, sys.argv[1])
                    from app import windows_host, windows_runtime
                    assert not windows_host.relaunch_if_needed([])
                    own = Path(GetModuleFileName(0))
                    assert Path(windows_runtime.console_python()) == own
                    pipe = subprocess.run([str(own), '-X', 'utf8', '-c',
                        'import sys; print(sys.stdin.readline().strip()); print("error", file=sys.stderr)'],
                        input='中文\\n', capture_output=True, encoding='utf-8', timeout=10, check=True)
                    assert pipe.stdout.strip() == '中文' and pipe.stderr.strip() == 'error'
                    ctx = mp.get_context('spawn')
                    read, write = ctx.Pipe(False)
                    child = ctx.Process(target=report, args=(write,))
                    child.start()
                    write.close()
                    try:
                        assert read.poll(10) and Path(read.recv()) == own
                    finally:
                        read.close()
                        child.join(5)
                        if child.is_alive():
                            child.kill()
                            child.join()
                    assert child.exitcode == 0
                '''), encoding='utf-8')
            subprocess.run([str(executable), str(worker), config.SOURCE_DIR], check=True, timeout=30,
                           creationflags=subprocess.CREATE_NO_WINDOW)
            # Reusing a valid cache never invokes the compiler or another probe.
            with patch.object(subprocess, 'run', side_effect=AssertionError('cache was rebuilt')):
                self.assertEqual(host.ensure_host(), executable)
            executable.write_bytes(b'broken host cache')
            executable.with_name('verified.json').write_text('{', encoding='utf-8')
            self.assertEqual(host.ensure_host(), executable)
            self.assertEqual(executable.read_bytes()[:2], b'MZ')
            self.assertFalse(list(executable.parent.glob('build-*')))


if __name__ == '__main__':
    unittest.main()
