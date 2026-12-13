"""The repository guard must inspect what will be committed without printing secrets."""
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest


CHECK = Path(__file__).resolve().parents[1] / '.github' / 'scripts' / 'check-repository.py'


class RepositoryPrivacyTests(unittest.TestCase):
    def test_sidecars_device_state_and_local_results_are_blocked(self):
        blocked = runpy.run_path(str(CHECK))['BLOCKED_PATH']
        for name in ('a.db-wal', 'app/media.sqlite-shm', 'mail.sqlite3-journal',
                     '.mediasquirrel.local.json', 'douyin_mobile_device.json',
                     'douyin_profile/History', 'browser-profile/Local State', '.local-results/notes.md'):
            self.assertRegex(name, blocked)
        self.assertNotRegex('app/db.py', blocked)

    def test_clean_edit_does_not_hide_a_staged_secret(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            # Never inherit a parent repository, index or partial config from a test runner.
            env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
            env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
            script = root / '.github' / 'scripts' / CHECK.name
            script.parent.mkdir(parents=True)
            script.write_bytes(CHECK.read_bytes())
            subprocess.run(['git', 'init', '-q', '--template='], cwd=root, env=env, check=True)
            token = 'ghp_' + 'x' * 34
            path = root / 'fixture.txt'
            path.write_text(token, encoding='utf-8')
            subprocess.run(['git', 'add', '--', path.name], cwd=root, env=env, check=True)
            path.write_text('safe', encoding='utf-8')
            result = subprocess.run([sys.executable, str(script)], cwd=root, env=env, capture_output=True, text=True)
            self.assertNotIn(token, result.stdout + result.stderr)
            self.assertEqual(result.returncode, 1)
            self.assertIn('fixture.txt (index):1: github-token', result.stdout)
