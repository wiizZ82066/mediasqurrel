"""Machine-local QQ Mail preferences and delivery receipts, independent of removable media."""
from contextlib import contextmanager
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid

from . import config, db, mail_media, mail_recording
from .archive import atomic_write_text

LIMIT = 32 * 1024**2  # Multipart ceiling and fallback when SMTP does not advertise SIZE.
RESEND_DELAY = 120
LOGIN_PLATFORMS = {'weibo': '微博', 'douyin': '抖音'}
_ADDRESS = re.compile(r'[A-Za-z0-9][A-Za-z0-9._+-]{0,63}@(?:qq|foxmail)\.com', re.I)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS preferences(
 id INTEGER PRIMARY KEY CHECK(id=1), sender TEXT DEFAULT '', recipient TEXT DEFAULT '',
 sealed BLOB, enabled INTEGER DEFAULT 0, since TEXT DEFAULT '');
INSERT OR IGNORE INTO preferences(id) VALUES(1);
CREATE TABLE IF NOT EXISTS delivery(
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL, sample INTEGER NOT NULL, state TEXT NOT NULL,
 due REAL NOT NULL, updated REAL NOT NULL, done INTEGER DEFAULT 0, total INTEGER DEFAULT 0,
 attempts INTEGER DEFAULT 0, wire_limit INTEGER DEFAULT 0, fingerprint TEXT DEFAULT '', reason TEXT DEFAULT '',
 caption TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS mail_due ON delivery(state,due);
CREATE INDEX IF NOT EXISTS mail_recent ON delivery(updated DESC);
"""


@contextmanager
def connect():
    target = Path(config.DATA_DIR) / 'mail-delivery.sqlite'
    connection = sqlite3.connect(target, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def _receipt_path():
    return Path(config.DATA_DIR) / 'mail-accepted.json'


def defer_receipt(key, ordinal):
    """The sole worker cannot send another envelope until this receipt is committed."""
    receipt = (key, ordinal)
    try:
        atomic_write_text(_receipt_path(), json.dumps(receipt))
    except OSError:
        pass  # Keep the in-memory receipt even when the whole drive is unwritable.
    return receipt


def _reschedule(c, key):
    now = time.time()
    # Persist the envelope number, so a restart cannot grant another automatic resend.
    c.execute("""UPDATE delivery SET
        state=CASE WHEN resend_for=done+1 THEN 'failed' ELSE 'queued' END,
        reason=CASE WHEN resend_for=done+1 THEN '补发后仍未收到服务器回复，已停止重试。'
                    ELSE '发送连接中断，将自动补发一次。' END,
        resend_for=done+1,due=?,updated=?
        WHERE id=? AND state IN ('sending','uncertain')""", (now + RESEND_DELAY, now, key))


def reschedule(key):
    with connect() as c:
        _reschedule(c, key)


def initialize(receipt=None):
    path = _receipt_path()
    if receipt is None:
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
            if (isinstance(value, list) and len(value) == 2 and isinstance(value[0], str)
                    and type(value[1]) is int and 0 < value[1] < 2**31):
                receipt = value
        except (FileNotFoundError, ValueError, RecursionError):
            pass
    with connect() as c:
        c.executescript(_SCHEMA)
        c.execute('BEGIN IMMEDIATE')
        version = c.execute('PRAGMA user_version').fetchone()[0]
        if version == 0:
            c.execute("ALTER TABLE preferences ADD COLUMN recording_since TEXT NOT NULL DEFAULT ''")
            c.execute("ALTER TABLE delivery ADD COLUMN recording_body TEXT")
            # An existing download subscription can predate this feature by months.
            c.execute('UPDATE preferences SET recording_since=? WHERE id=1', (utc_now(),))
        if version < 2:
            c.execute('ALTER TABLE delivery ADD COLUMN resend_for INTEGER NOT NULL DEFAULT 0')
        if version < 3:
            c.execute('ALTER TABLE preferences ADD COLUMN login_enabled INTEGER NOT NULL DEFAULT 0')
            c.execute('ALTER TABLE delivery ADD COLUMN login_platform TEXT')
            c.execute('ALTER TABLE delivery ADD COLUMN login_active INTEGER NOT NULL DEFAULT 0')
            c.execute('CREATE UNIQUE INDEX mail_login_active ON delivery(login_platform) WHERE login_active=1')
            c.execute('PRAGMA user_version=3')
        if receipt:
            key, ordinal = receipt
            now = time.time()
            c.execute("""UPDATE delivery SET done=?,attempts=0,reason='',due=?,updated=?,
                state=CASE WHEN total=? THEN 'sent' ELSE 'queued' END
                WHERE id=? AND state='sending' AND done=? AND total>=?""",
                      (ordinal, now, now, ordinal, key, ordinal - 1, ordinal))
        for row in c.execute("SELECT id FROM delivery WHERE state IN ('sending','uncertain')").fetchall():
            _reschedule(c, row['id'])
        c.execute("UPDATE delivery SET state='queued' WHERE state='preparing'")
    if receipt:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass  # Replaying a committed ordinal is a no-op.


def seal(code):
    try:
        import win32crypt
        return win32crypt.CryptProtectData(code.encode(), 'Media Squirrel / QQ Mail', None, None, None, 1)
    except Exception:
        raise ValueError('Windows 未能安全保存授权码，请在运行本程序的用户账户下重试。') from None


def unseal(blob):
    try:
        import win32crypt
        return win32crypt.CryptUnprotectData(blob, None, None, None, 1)[1].decode()
    except Exception:
        raise ValueError('当前 Windows 用户无法读取授权码，请在设置中重新填写。') from None


def preferences(c):
    return c.execute('SELECT * FROM preferences WHERE id=1').fetchone()


def public():
    with connect() as c:
        p = preferences(c)
        recent = [dict(r) for r in c.execute('''SELECT id,sample,state,done,total,reason,updated,due,caption,login_platform,
            recording_body IS NOT NULL AS recording FROM delivery
            ORDER BY updated DESC LIMIT 8''')]
        active = c.execute("SELECT count(*) FROM delivery WHERE state IN ('queued','preparing','sending')").fetchone()[0]
    return dict(sender=p['sender'], recipient=p['recipient'], has_code=bool(p['sealed']), enabled=bool(p['enabled']),
                login_enabled=bool(p['login_enabled']), supported=os.name == 'nt', recent=recent, active=active)


def utc_now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def save(sender, recipient, code, enabled, login_enabled=None):
    sender, recipient = sender.strip().lower(), recipient.strip().lower()
    if not _ADDRESS.fullmatch(sender) or not _ADDRESS.fullmatch(recipient):
        raise ValueError('请填写完整的 QQ 邮箱或 Foxmail 邮箱地址。')
    if code and not re.fullmatch(r'[A-Za-z0-9]{8,64}', code):
        raise ValueError('请填写发件邮箱生成的 SMTP 授权码。')
    with connect() as c:
        c.execute('BEGIN IMMEDIATE')
        old = preferences(c)
        if c.execute("SELECT 1 FROM delivery WHERE state IN ('preparing','sending') LIMIT 1").fetchone():
            raise ValueError('正在发送一封邮件，请在投递结束后更改邮箱设置。')
        blob = seal(code) if code else old['sealed'] if sender == old['sender'] else None
        if not blob:
            raise ValueError('请为发件邮箱填写 SMTP 授权码。')
        changed = (old['sender'], old['recipient']) != (sender, recipient)
        if login_enabled is None:  # Older settings pages do not know about account mail.
            login_enabled = bool(old['login_enabled']) and not changed
        c.execute("""UPDATE delivery SET state='cancelled',reason='邮箱设置已更改'
            WHERE state IN ('queued','failed','uncertain')
            AND (? OR (sample=0 AND ((login_platform IS NULL AND ?) OR (login_platform IS NOT NULL AND ?))))""",
                  (changed, not enabled, not login_enabled))
        since = utc_now() if enabled and (not old['enabled'] or changed) else old['since']
        c.execute('UPDATE preferences SET sender=?,recipient=?,sealed=?,enabled=?,since=?,login_enabled=? WHERE id=1',
                  (sender, recipient, blob, int(enabled), since, int(login_enabled)))
    return public()


def add(c, key, task_id, sample):
    now = time.time()
    c.execute("""INSERT OR IGNORE INTO delivery(id,task_id,sample,state,due,updated)
                 VALUES (?,?,?,'queued',?,?)""", (key, task_id, int(sample), now, now))


def capture(task):
    if not mail_media.eligible(task):
        return
    with connect() as c:
        c.execute('BEGIN IMMEDIATE')
        p = preferences(c)
        if p['enabled'] and (task.get('finished_at') or '') >= p['since']:
            add(c, task['id'], task['id'], False)


def recover():
    with connect() as c:
        p = preferences(c)
        if not p['enabled']:
            return
        since = p['since']
    # Read the task index once on startup, in batches; never walk media directories.
    with db.connect(existing=True) as source:
        rows = source.execute(f'SELECT id FROM tasks t WHERE {mail_media.ELIGIBLE_SQL} AND finished_at>=?', (since,))
        while batch := rows.fetchmany(100):
            with connect() as c:
                c.execute('BEGIN IMMEDIATE')
                current = preferences(c)
                if not current['enabled'] or current['since'] != since:
                    return
                for row in batch:
                    add(c, row['id'], row['id'], False)
    capture_recordings()


def capture_recordings(identity=None):
    """Queue one newly published source, or recover eligible completions missed in a crash."""
    with connect() as c:
        p = preferences(c)
        if not p['enabled']:
            return
        since = max(p['since'], p['recording_since'])
    sql, args = mail_recording.ARCHIVED, (since,)
    if identity is not None:
        sql += ' AND r.id=?'
        args += (identity,)
    with db.connect(existing=True) as source:
        rows = source.execute(sql, args)
        while batch := rows.fetchmany(100):
            with connect() as c:
                c.execute('BEGIN IMMEDIATE')
                current = preferences(c)
                if (not current['enabled'] or current['since'] != p['since'] or
                        current['sender'] != p['sender'] or current['recipient'] != p['recipient']):
                    return
                now = time.time()
                for row in batch:
                    key = 'live-' + row['id']
                    caption, body = mail_recording.receipt(row)
                    c.execute("""INSERT OR IGNORE INTO delivery
                        (id,task_id,sample,state,due,updated,total,caption,recording_body)
                        VALUES (?,?,0,'queued',?,?,1,?,?)""", (key, key, now, now, caption, body))


def queue_test(task_id):
    with connect() as c:
        c.execute('BEGIN IMMEDIATE')
        p = preferences(c)
        if not p['sealed']:
            raise ValueError('请先保存发件邮箱、收件邮箱和授权码。')
        digest = hashlib.sha256('\0'.join((p['sender'], p['recipient'], task_id)).encode()).hexdigest()[:32]
        key = 'sample-' + digest
        add(c, key, task_id, True)
        c.execute("UPDATE delivery SET state='queued',due=?,reason='' WHERE id=? AND state='cancelled'", (time.time(), key))
        return key


def _login_alerts(c, accounts, recovered, enabled):
    """One durable alert per outage. Only a confirmed login can arm the next one."""
    now = time.time()
    active = {row[0] for row in c.execute('SELECT login_platform FROM delivery WHERE login_active=1')}
    expired = []
    for platform, name in LOGIN_PLATFORMS.items():
        status = accounts.get(platform)
        if platform in active and (status == 'signed_in' or platform in recovered):
            c.execute("""UPDATE delivery SET login_active=0,
                state=CASE WHEN state IN ('queued','failed') THEN 'cancelled' ELSE state END,
                reason=CASE WHEN state IN ('queued','failed') THEN '登录已恢复' ELSE reason END
                WHERE login_active=1 AND login_platform=?""", (platform,))
            active.remove(platform)
        if not enabled or status != 'expired':
            continue
        expired.append(platform)
        if platform not in active:
            key = 'login-' + uuid.uuid4().hex
            c.execute("""INSERT INTO delivery
                (id,task_id,sample,state,due,updated,total,caption,login_platform,login_active)
                VALUES (?,?,0,'queued',?,?,1,?,?,1)""",
                      (key, key, now, now, f'{name}登录已失效', platform))
    return expired


def claim(accounts=None, recovered=()):
    with connect() as c:
        c.execute('BEGIN IMMEDIATE')
        p = preferences(c)
        expired = _login_alerts(c, accounts or {}, recovered, p['login_enabled'])
        # On restart, wait for a fresh verdict before retrying an old login alert.
        eligible = "state='queued' AND login_platform IS NULL"
        if expired:
            slots = ','.join('?' for _ in expired)
            eligible = f"state='queued' AND (login_platform IS NULL OR (login_active=1 AND login_platform IN ({slots})))"
        row = c.execute(f"""SELECT * FROM delivery WHERE {eligible} AND due<=?
                        ORDER BY sample DESC,login_active DESC,due LIMIT 1""", (*expired, time.time())).fetchone()
        if not row:
            due = c.execute(f"SELECT min(due) FROM delivery WHERE {eligible}", expired).fetchone()[0]
            return None, max(0, due - time.time()) if due is not None else None
        c.execute("UPDATE delivery SET state='preparing', updated=? WHERE id=?", (time.time(), row['id']))
        return dict(row), dict(p)


def update(key, **values):
    # Keys are exclusively internal call-site constants.
    values['updated'] = time.time()
    with connect() as c:
        c.execute('UPDATE delivery SET ' + ','.join(f'{k}=?' for k in values) + ' WHERE id=?', (*values.values(), key))


def retry(key):
    with connect() as c:
        c.execute('BEGIN IMMEDIATE')
        row = c.execute('SELECT state,sample,login_platform,login_active FROM delivery WHERE id=?', (key,)).fetchone()
        if not row or row['state'] != 'failed':
            raise ValueError('这次投递当前不可重试。')
        p = preferences(c)
        if row['login_platform']:
            if not p['login_enabled'] or not row['login_active']:
                raise ValueError('该登录提醒已结束或关闭。')
        elif not row['sample'] and not p['enabled']:
            raise ValueError('这次投递当前不可重试。')
        c.execute("UPDATE delivery SET state='queued',due=?,updated=?,attempts=0,reason='' WHERE id=?",
                  (time.time(), time.time(), key))
