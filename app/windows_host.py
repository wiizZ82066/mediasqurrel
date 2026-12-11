"""A cached, locally compiled process identity for source-mode Windows runs.

No installer, bundled Python or downloaded executable. The existing interpreter
and virtual environment remain authoritative. Console/debug modes are unchanged.
"""
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import threading

_BUILD_LOCK = threading.Lock()
IS_WINDOWS = os.name == 'nt'
_SOURCE = Path(__file__).with_suffix('.cs')
_ARTWORK = _SOURCE.parent / 'assets' / 'squirrel-tray.png'


def host_inputs():
    if not IS_WINDOWS or getattr(sys, 'frozen', False):
        raise RuntimeError('独立进程名称仅支持 Windows 源码运行')
    architecture = platform.machine().lower()
    if architecture not in ('amd64', 'x86_64', 'x86', 'i386', 'i686'):
        raise RuntimeError('此架构暂不支持本地进程宿主，继续使用原 Python 启动')
    bits = 64 if sys.maxsize > 2**32 else 32
    base = Path(sys.base_prefix)
    python = Path(sys.executable)
    if python.name.lower() == 'pythonw.exe':
        python = python.with_name('python.exe')
    dll = base / f'python{sys.version_info.major}{sys.version_info.minor}{getattr(sys, "abiflags", "")}.dll'
    compiler = Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Microsoft.NET' / (
        'Framework64' if bits == 64 else 'Framework') / 'v4.0.30319' / 'csc.exe'
    if not python.is_file() or not dll.is_file():
        raise RuntimeError('缺少本地 Python 解释器或 DLL，请检查 Python 安装')
    return python.resolve(), dll.resolve(), compiler, 'x64' if bits == 64 else 'x86'


def host_path(inputs=None):
    from . import config
    python, dll, _, architecture = inputs or host_inputs()
    fingerprint = hashlib.sha256(_SOURCE.read_bytes() + _ARTWORK.read_bytes() +
        json.dumps([str(python), str(dll), sys.version, architecture, str(Path(sys.prefix).resolve())]).encode()).hexdigest()[:20]
    # A login shortcut must survive cache cleanup and an offline media drive.
    return Path(config._default_home()) / 'runtime' / fingerprint / 'MediaSquirrel.exe'


def current_host():
    if IS_WINDOWS and os.environ.get('MS_BRANDED_HOST') == str(os.getpid()):
        from _winapi import GetModuleFileName
        executable = Path(GetModuleFileName(0))
        if executable.name.lower() == 'mediasquirrel.exe':
            return executable
    return None


def ensure_host():
    inputs = host_inputs()
    python, dll, compiler, architecture = inputs
    host = host_path(inputs)
    folder = host.parent
    marker = folder / 'verified.json'
    with _BUILD_LOCK:
        if host.is_file() and marker.is_file():
            try:
                expected = json.loads(marker.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                expected = {}
            if not isinstance(expected, dict):
                expected = {}
            if expected.get('sha256') == hashlib.sha256(host.read_bytes()).hexdigest():
                return host
        if not compiler.is_file():
            raise RuntimeError('本机缺少生成 Media Squirrel 启动器所需的 .NET Framework C# 编译器')
        from PIL import Image
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='build-', dir=folder) as temporary:
            temp = Path(temporary)
            icon, output, probe = temp / 'squirrel.ico', temp / 'MediaSquirrel.exe', temp / 'probe.json'
            runtime = temp / 'python-runtime.txt'
            runtime.write_text(f'{python}\n{dll}\n', encoding='utf-8')
            with Image.open(_ARTWORK) as image:
                image.save(icon, format='ICO', sizes=[(16, 16), (32, 32), (48, 48),
                                                    (64, 64), (128, 128), (256, 256)])
            result = subprocess.run([str(compiler), '/nologo', '/target:winexe', '/optimize+',
                '/platform:' + architecture, '/win32icon:' + str(icon), '/out:' + str(output),
                '/resource:python-runtime.txt,PythonRuntime', str(_SOURCE)],
                cwd=temp, capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
            if result.returncode or not output.is_file():
                raise RuntimeError('本地进程宿主生成失败，继续使用原 Python 启动')
            # Verify interpreter/venv identity before making this a startup path.
            script = ('import json,sys,pathlib; pathlib.Path(sys.argv[1]).write_text('
                      'json.dumps({"prefix":sys.prefix,"executable":sys.executable}),encoding="utf-8")')
            result = subprocess.run([str(output), '-I', '-c', script, str(probe)],
                capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
            if result.returncode or not probe.is_file():
                raise RuntimeError('本地进程宿主无法载入 Python，继续使用原方式启动')
            details = json.loads(probe.read_text(encoding='utf-8'))
            if (Path(details['prefix']).resolve() != Path(sys.prefix).resolve() or
                    Path(details['executable']).resolve() != python):
                raise RuntimeError('进程宿主的 Python 环境不一致，继续使用原方式启动')
            os.replace(output, host)
            from .archive import atomic_write_text
            atomic_write_text(marker, json.dumps({'sha256': hashlib.sha256(host.read_bytes()).hexdigest()}))
    return host


def relaunch_if_needed(arguments):
    """Return true only after a branded child has been launched successfully."""
    if not IS_WINDOWS or getattr(sys, 'frozen', False):
        return False
    from . import config
    try:
        current = current_host()
        if current and current == host_path():
            from multiprocessing import set_executable
            set_executable(str(current))
            return False
        host = ensure_host()
        process = subprocess.Popen([str(host), str(Path(config.SOURCE_DIR) / 'run.py'), *arguments], cwd=config.SOURCE_DIR,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW, close_fds=True)
        try:
            code = process.wait(timeout=.5)
        except subprocess.TimeoutExpired:
            return True
        if code == 0:
            return True  # Existing matching service may have been reused.
        raise RuntimeError('独立进程启动失败，继续使用原 Python 启动')
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        from .redaction import redact_text
        print('[startup] ' + redact_text(str(error)))
        return False
