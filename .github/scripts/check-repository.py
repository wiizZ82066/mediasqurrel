"""Check tracked paths and obvious credential literals without printing values."""
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
BLOCKED_PATH = re.compile(
    r'(?i)(?:^|/)(?:app_data|release|backend-dist|node_modules|playwright-report|test-results)/'
    r'|(?:^|/)(?:\.local-results|browser-profile|douyin_profile)/'
    r'|(?:^|/)(?:\.mediasquirrel\.local|douyin_mobile_device)\.json$'
    r'|(?:^|/)\.env(?:\..+)?$'
    r'|\.(?:pem|key|pfx|p12|keystore|har|log|dmp|bak)$'
    r'|\.(?:db|sqlite3?)(?:-.*)?$'
    r'|(?:cookie|storage-state|storageState|session)[^/]*\.json$'
    r'|(?:report|audit)[^/]*\.md$'
    r'|(?:^|/)(?:RELEASE_[^/]*|CURRENT_BASELINE)\.md$'
)
PATTERNS = {
    'private-key': re.compile(r'-----BEGIN (?:RSA |EC |OPENSSH |ENCRYPTED )?PRIVATE KEY-----'),
    'github-token': re.compile(r'\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})\b'),
    'aws-access-key': re.compile(r'\b(?:AKIA|ASIA)[A-Z0-9]{16}\b'),
    'google-api-key': re.compile(r'\bAIza[A-Za-z0-9_-]{35}\b'),
    'bearer-literal': re.compile(r'(?i)Bearer\s+[A-Za-z0-9_.-]{32,}'),
    'cookie-literal': re.compile(r'(?i)\b(?:SUB|SUBP|sessionid|sessionid_ss|ttwid|SESSDATA)=[A-Za-z0-9_%.-]{20,}'),
    'credential-literal': re.compile(r'''(?i)["']?(?:api[_-]?key|access[_-]?token|client[_-]?secret|password)["']?\s*[:=]\s*["'][A-Za-z0-9_+/=.-]{16,}["']'''),
    'personal-home-path': re.compile(r'(?:[A-Za-z]:[/\\](?:Users|Documents and Settings)[/\\][^\s/\\"\']+|/(?:Users|home)/[a-zA-Z0-9_.-]+/)'),
}


def findings(text):
    return [(number, kind) for number, line in enumerate(text.splitlines(), 1)
            for kind, pattern in PATTERNS.items() if pattern.search(line)]


def git(*args):
    return subprocess.check_output(['git', *args], cwd=ROOT)


def check_content(name, raw, problems):
    if b'\0' not in raw:
        for number, kind in findings(raw.decode('utf-8', errors='replace')):
            problems.append(f'{name}:{number}: {kind}')


def main():
    paths = git('ls-files', '-z').decode().split('\0')
    changed = set(git('diff', '--name-only', '--no-renames', '-z').decode().split('\0'))
    problems = []
    for name in filter(None, paths):
        if BLOCKED_PATH.search(name) and not name.endswith(('.env.example', '.env.sample')):
            problems.append(f'{name}: blocked tracked path')
            continue
        path = ROOT / name
        if path.is_file() and not path.is_symlink():
            check_content(name, path.read_bytes(), problems)
        # Editing or deleting a file after git add does not change what will be committed.
        if name in changed or path.is_symlink():
            check_content(f'{name} (index)', git('cat-file', 'blob', ':' + name), problems)
    for problem in problems:
        print(problem)
    print(f'Repository privacy check: {len(problems)} finding(s); credential values are never printed.')
    return int(bool(problems))


if __name__ == '__main__':
    sys.exit(main())
