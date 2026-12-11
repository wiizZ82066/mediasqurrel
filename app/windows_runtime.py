"""Current-user Windows integration, with no registry writes on import/startup."""
import datetime as dt
import io
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from .redaction import redact_text
from . import startup_shortcut, windows_host

RUN_KEY = r'Software\Microsoft\Windows\CurrentVersion\Run'
RUN_NAME = 'MediaSquirrel'
_APPROVED_KEY = r'Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved'
_SHORTCUT_APPROVAL = (_APPROVED_KEY + r'\StartupFolder', startup_shortcut.SHORTCUT_NAME)
_RUN_APPROVAL = (_APPROVED_KEY + r'\Run', RUN_NAME)
PATH_OVERRIDES = ('MS_HOME', 'MS_DATA_DIR', 'MS_APP_DATA_DIR', 'MS_LIBRARY_DIR')
IS_WINDOWS = os.name == 'nt'
_startup_lock = threading.Lock()


def console_python(executable=None):
    """Keep downloader pipes functional when the parent uses pythonw.exe."""
    if executable is None:
        host = windows_host.current_host()
        if host:
            return str(host)
    executable = Path(executable or sys.executable)
    if IS_WINDOWS and executable.name.lower() == 'pythonw.exe':
        console = executable.with_name('python.exe')
        if not console.is_file():
            raise RuntimeError('当前 Python 环境缺少 python.exe，无法读取下载日志')
        return str(console)
    return str(executable)


def windowless_python(executable=None):
    executable = Path(executable or sys.executable)
    if not IS_WINDOWS or getattr(sys, 'frozen', False):
        raise RuntimeError('隐藏后台启动仅支持 Windows Python 源码运行')
    windowless = executable.with_name('pythonw.exe')
    if not windowless.is_file():
        raise RuntimeError('当前 Python 环境缺少 pythonw.exe；请修复 Python 安装，或使用 python run.py')
    return str(windowless)


def launch_background(arguments):
    """Launch the same interpreter environment, never a shell command string."""
    from . import config
    args = [arg for arg in arguments if arg not in ('--background', '--console', '--background-child')]
    try:
        executable = str(windows_host.ensure_host())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print('[startup] ' + redact_text(str(error)), file=sys.stderr)
        executable = windowless_python()
    return subprocess.Popen([executable, str(Path(config.SOURCE_DIR) / 'run.py'),
                             '--background-child', '--no-watchdog', *args],
                            cwd=config.SOURCE_DIR, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=subprocess.CREATE_NO_WINDOW, close_fds=True)


def _startup_arguments():
    from . import config
    if any(os.environ.get(name) for name in PATH_OVERRIDES):
        raise RuntimeError('当前使用临时路径环境变量；请先改用持久路径配置再启用自启动，避免登录后打开另一份数据')
    source = Path(config.SOURCE_DIR).resolve()
    script = source / 'run.py'
    if not script.is_file():
        raise RuntimeError('源码启动器 run.py 不存在')
    args = [str(script), '--background-child', '--no-browser', '--no-watchdog']
    if config.PORT != 8642:
        args += ['--port', str(config.PORT)]
    paths_file = Path(config.PATHS_FILE).resolve()
    if paths_file != source / '.mediasquirrel.local.json':
        args += ['--paths-file', str(paths_file)]
    return args


def startup_command():
    """Legacy Run registration; retained for detection and rollback."""
    command = subprocess.list2cmdline([windowless_python(), *_startup_arguments()])
    # HKCU Run documents a 260-character limit; count UTF-16 code units.
    # https://learn.microsoft.com/windows/win32/setupapi/run-and-runonce-registry-keys
    if len(command.encode('utf-16-le')) // 2 > 260:
        raise RuntimeError('自启动命令超过 Windows 的 260 字符限制；请缩短源码、Python 或路径配置的位置')
    return command


def _startup_shortcut(*, install=False):
    from . import config
    args = _startup_arguments()
    target = windows_host.ensure_host() if install else windows_host.host_path()
    return {'target': str(target), 'arguments': subprocess.list2cmdline([*args, '--autostart']),
            'working_directory': str(Path(config.SOURCE_DIR).resolve())}


def _registry():
    import winreg
    return winreg


def _registered_command():
    registry = _registry()
    try:
        with registry.OpenKey(registry.HKEY_CURRENT_USER, RUN_KEY, 0, registry.KEY_READ) as key:
            value, kind = registry.QueryValueEx(key, RUN_NAME)
        return value if kind == registry.REG_SZ and isinstance(value, str) else None
    except FileNotFoundError:
        return None


def _read_approval(entry):
    """Explorer keeps its per-user switch separately from the launcher itself."""
    registry = _registry()
    path, name = entry
    try:
        with registry.OpenKey(registry.HKEY_CURRENT_USER, path, 0,
                              registry.KEY_READ | registry.KEY_WOW64_64KEY) as key:
            data, kind = registry.QueryValueEx(key, name)
    except FileNotFoundError:
        return None  # A registered entry without an override is enabled by default.
    if (kind != registry.REG_BINARY or not isinstance(data, bytes) or len(data) != 12
            or int.from_bytes(data[:4], 'little') not in (2, 3, 6, 7)):
        raise RuntimeError('无法识别 Windows 启动项状态，请在 Windows 设置的“应用 → 启动”中核对 Media Squirrel。')
    return data


def _approved(data):
    return data is None or data[0] in (2, 6)


def _write_shortcut_approval(data):
    # Only called for an existing override of this user's own Startup shortcut.
    registry = _registry()
    path, name = _SHORTCUT_APPROVAL
    with registry.OpenKey(registry.HKEY_CURRENT_USER, path, 0,
                          registry.KEY_SET_VALUE | registry.KEY_WOW64_64KEY) as key:
        registry.SetValueEx(key, name, 0, registry.REG_BINARY, data)


def startup_status():
    status = {'supported': IS_WINDOWS and not getattr(sys, 'frozen', False), 'available': False,
              'enabled': False, 'matches_current': False, 'method': None,
              'message': '开机自启动仅支持 Windows Python 源码运行'}
    if not status['supported']:
        return status
    try:
        actual = _registered_command()
        link = startup_shortcut.shortcut()
        status['method'] = 'shortcut' if link else 'legacy_run' if actual is not None else None
        shortcut_on = link is not None and _approved(_read_approval(_SHORTCUT_APPROVAL))
        legacy_on = actual is not None and _approved(_read_approval(_RUN_APPROVAL))
        status['enabled'] = shortcut_on or legacy_on
        expected = _startup_shortcut()
        current = startup_shortcut.matches(link, expected) and Path(expected['target']).is_file() and actual is None
        status.update(available=True, matches_current=current)
        status['message'] = ('Windows 已禁用此启动项，勾选可重新启用。' if current and not shortcut_on else
                             '已核验 Windows 启动项，登录后在托盘运行。' if current else
                             '检测到旧版自启动登记或重复入口，勾选可修复。' if actual is not None else
                             '自启动快捷方式指向旧位置，勾选可修复。' if link else
                             '默认关闭；开启后在当前用户登录 Windows 时后台运行，不会唤醒电脑')
    except (OSError, RuntimeError) as error:
        status['message'] = redact_text(str(error))
    return status


def _restore_registered_command(command):
    registry = _registry()
    if command is not None:
        with registry.CreateKeyEx(registry.HKEY_CURRENT_USER, RUN_KEY, 0, registry.KEY_SET_VALUE) as key:
            registry.SetValueEx(key, RUN_NAME, 0, registry.REG_SZ, command)
    else:
        try:
            with registry.OpenKey(registry.HKEY_CURRENT_USER, RUN_KEY, 0, registry.KEY_SET_VALUE) as key:
                registry.DeleteValue(key, RUN_NAME)
        except FileNotFoundError:
            pass


def set_startup(enabled):
    if type(enabled) is not bool:
        raise ValueError('enabled 必须是布尔值')
    if not IS_WINDOWS or getattr(sys, 'frozen', False):
        raise RuntimeError('开机自启动仅支持 Windows Python 源码运行')
    with _startup_lock:
        expected = _startup_shortcut(install=True) if enabled else None
        previous_link = startup_shortcut.shortcut()
        previous_command = _registered_command()
        previous_approval = _read_approval(_SHORTCUT_APPROVAL) if enabled else None
        link_change = (not startup_shortcut.matches(previous_link, expected)) if enabled else previous_link is not None
        approval_changed = False
        legacy_changed = False
        try:
            if link_change:
                current = startup_shortcut.shortcut('write', value=expected) if enabled else startup_shortcut.shortcut('remove')
                if (current is not None) != enabled or (enabled and not startup_shortcut.matches(current, expected)):
                    raise RuntimeError('无法核实自启动快捷方式是否已保存')
            if enabled and not _approved(previous_approval):
                # Preserve the state family (3→2 or 7→6) and clear the disable time.
                _write_shortcut_approval(bytes([previous_approval[0] - 1]) + bytes(11))
                approval_changed = True
            if previous_command is not None:
                _restore_registered_command(None)
                legacy_changed = True
            if _registered_command() is not None:
                raise RuntimeError('无法移除旧自启动登记，已取消修改以避免重复启动')
            status = startup_status()
            if enabled and not (status['available'] and status['enabled'] and status['matches_current']):
                raise RuntimeError('无法核实 Windows 启动项是否已按所选状态保存')
            if not enabled and (status['method'] is not None or startup_shortcut.shortcut() is not None):
                raise RuntimeError('无法核实 Windows 启动项是否已关闭')
            return status
        except Exception:
            try:
                if approval_changed:
                    _write_shortcut_approval(previous_approval)
                if link_change:
                    startup_shortcut.shortcut('restore', content=previous_link['content'] if previous_link else None)
                if legacy_changed and _registered_command() != previous_command:
                    _restore_registered_command(previous_command)
            except Exception as rollback_error:
                raise RuntimeError('自启动修改失败且未能完整还原，请重新检查启动状态') from rollback_error
            raise


def open_directory(target):
    """Fixed directory allowlist; no arbitrary path/verb/command input."""
    from . import config
    directories = {'library': config.LIBRARY_ROOT, 'data': config.store_data_dir(),
                   'logs': config.LOG_DIR, 'source': config.SOURCE_DIR}
    if target not in directories:
        raise ValueError('未知目录；请选择媒体、数据、日志或项目目录')
    if not IS_WINDOWS:
        raise RuntimeError('资源管理器入口仅支持 Windows')
    path = Path(directories[target]).resolve()
    if not path.is_dir():
        raise FileNotFoundError('目录不存在，请检查路径设置或磁盘连接')
    os.startfile(str(path), 'explore')


def message_box(message, *, question=False):
    if not IS_WINDOWS:
        return not question
    import ctypes
    from ctypes import wintypes
    show = ctypes.WinDLL('user32', use_last_error=True).MessageBoxW
    show.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
    show.restype = ctypes.c_int
    # Questions default to No; failures are explicit startup dialogs, not notifications.
    flags = 0x00000004 | 0x00000030 | 0x00000100 if question else 0x00000010
    # The tray calls this on a separate thread so its own message loop stays
    # responsive. Do not attach to pystray's invisible cross-thread window.
    flags |= 0x00010000  # MB_SETFOREGROUND
    result = show(None, redact_text(str(message))[:3500], 'Media Squirrel', flags)
    return result == 6 if question else True


class StartupLogHandler(RotatingFileHandler):
    """A failed startup log must never report its own failure to redirected stderr."""

    _retry_at = 0.0

    def emit(self, record):
        if time.monotonic() >= self._retry_at:
            super().emit(record)

    def handleError(self, record):
        # logging's default handleError writes a traceback to sys.stderr, which
        # is this very logger in a tray launch. Reopen on a later record instead.
        self._retry_at = time.monotonic() + 30
        stream, self.stream = self.stream, None
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                pass


class LogStream(io.TextIOBase):
    """Bounded line buffering keeps split print writes together before redaction."""
    encoding = 'utf-8'
    errors = 'replace'

    def __init__(self, logger):
        super().__init__()
        self.logger = logger
        self.pending = ''
        self.overflow = False
        self._emitting = False
        self.lock = threading.RLock()

    def isatty(self):
        return False

    def write(self, value):
        text = str(value)
        with self.lock:
            if self._emitting:
                return len(text)
            for part in text.splitlines(keepends=True):
                end = part.endswith(('\n', '\r'))
                if not self.overflow:
                    self.pending += part
                    if len(self.pending) > 16384:
                        # Drop the rest of an overlong line instead of leaking a
                        # credential whose key was in the previous chunk.
                        self.pending = self.pending[:16384] + ' [日志过长，后续已省略]'
                        self.overflow = True
                if end:
                    self._emit()
        return len(text)

    def _emit(self):
        line, self.pending = self.pending, ''
        self.overflow = False
        if line.strip():
            self._emitting = True
            try:
                self.logger.info(redact_text(line.rstrip('\r\n')))
            finally:
                self._emitting = False

    def flush(self):
        # The file handler flushes on each emitted line. Uvicorn also flushes
        # this adapter; incomplete lines must wait for a newline or close().
        pass

    def close(self):
        if not self.closed:
            with self.lock:
                self._emit()
            super().close()


def configure_background_logging(directory):
    """Startup diagnostics are bounded separately from permanent task logs."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    path = directory / f'startup-{stamp}-{os.getpid()}.log'
    handler = StartupLogHandler(path, maxBytes=1024 * 1024, backupCount=2,
                                encoding='utf-8', errors='replace')
    handler.setFormatter(logging.Formatter('%(asctime)s %(message)s', datefmt='%Y-%m-%dT%H:%M:%S%z'))
    logger = logging.Logger('media-squirrel-startup', level=logging.INFO)
    logger.addHandler(handler)
    logger.propagate = False
    # Keep the current run and four earlier runs; an open file on Windows is
    # retained when deletion fails, then reconsidered on the next launch.
    previous = sorted(directory.glob('startup-*.log'), key=lambda item: item.name, reverse=True)
    for old in previous[5:]:
        for candidate in (old, old.with_name(old.name + '.1'), old.with_name(old.name + '.2')):
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                pass
    stream = LogStream(logger)
    return path, stream, handler
