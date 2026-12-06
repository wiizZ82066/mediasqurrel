"""Durable live-monitor settings and append-only recording attempts."""
import uuid
import json

from . import db, live_scheduling

# The scheduler may reuse its deadline snapshot until a committed edit changes it.
schedule_revision = 0
record_revision = 0

SCHEMA = """
CREATE TABLE live_monitors (
    sub_id INTEGER PRIMARY KEY REFERENCES subscriptions(id) ON DELETE CASCADE,
    room_url TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0,
    interval_seconds INTEGER NOT NULL DEFAULT 60,
    status TEXT NOT NULL DEFAULT 'disabled',
    checked_at TEXT NOT NULL DEFAULT '',
    next_check_at TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    failures INTEGER NOT NULL DEFAULT 0,
    completed_session TEXT NOT NULL DEFAULT ''
);
CREATE TABLE live_recordings (
    id TEXT PRIMARY KEY,
    sub_id INTEGER,
    room_url TEXT NOT NULL,
    session_id TEXT NOT NULL,
    previous_id TEXT,
    author TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    output_rel TEXT NOT NULL DEFAULT '',
    entry_id TEXT,
    bytes INTEGER NOT NULL DEFAULT 0,
    duration_seconds REAL NOT NULL DEFAULT 0,
    chat_status TEXT NOT NULL DEFAULT 'pending',
    chat_messages INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX live_records_sub ON live_recordings(sub_id,started_at DESC,id DESC);
CREATE UNIQUE INDEX live_one_active_sub ON live_recordings(sub_id)
    WHERE status IN ('recording','finalizing');
"""


def monitor(sub_id):
    with db.connect() as connection:
        row = connection.execute('SELECT * FROM live_monitors WHERE sub_id=?', (sub_id,)).fetchone()
    return _monitor(row) if row else None


def _monitor(row):
    item = dict(row)
    item['plan'] = json.loads(item.pop('plan_json')) or None
    return item


def monitors():
    with db.connect() as connection:
        return [_monitor(row) for row in connection.execute('SELECT * FROM live_monitors ORDER BY sub_id')]


def configure(sub_id, room_url, enabled, interval_seconds, *, source='room', interval_enabled=True, plan=None, quality='best'):
    global schedule_revision
    with db.connect() as connection:
        connection.execute('''INSERT INTO live_monitors(sub_id,room_url,enabled,interval_seconds,status)
            VALUES (?,?,?,?,?) ON CONFLICT(sub_id) DO UPDATE SET room_url=excluded.room_url,
            enabled=excluded.enabled,interval_seconds=excluded.interval_seconds,status=excluded.status,
            next_check_at='',failures=0,error='',completed_session=CASE
                WHEN room_url=excluded.room_url THEN completed_session ELSE '' END''',
            (sub_id, room_url, int(enabled), interval_seconds, 'waiting' if enabled else 'disabled'))
        timing = live_scheduling.cursors(dict(interval_seconds=interval_seconds, interval_enabled=interval_enabled, plan=plan), initial=True)
        connection.execute('''UPDATE live_monitors SET source=?,quality=?,interval_enabled=?,plan_json=?,
            next_interval_at=?,next_plan_at=?,next_check_at=? WHERE sub_id=?''',
            (source,quality,int(interval_enabled),json.dumps(plan or {}),timing['next_interval_at'],timing['next_plan_at'],timing['next_check_at'],sub_id))
    schedule_revision += 1
    return monitor(sub_id)


def update_monitor(sub_id, **changes):
    global schedule_revision
    allowed = {'status', 'checked_at', 'next_check_at', 'next_interval_at', 'next_plan_at', 'error', 'failures', 'enabled', 'completed_session'}
    if not changes or not changes.keys() <= allowed:
        raise ValueError('Invalid monitor update')
    with db.connect() as connection:
        connection.execute('UPDATE live_monitors SET ' + ','.join(f'{key}=?' for key in changes) + ' WHERE sub_id=?',
                           (*changes.values(), sub_id))
    if 'next_check_at' in changes or 'enabled' in changes:
        schedule_revision += 1


def recordings(sub_id, *, limit=20, offset=0):
    with db.connect() as connection:
        return [dict(row) for row in connection.execute('''SELECT * FROM live_recordings
            WHERE sub_id=? AND merged_into IS NULL ORDER BY started_at DESC,id DESC LIMIT ? OFFSET ?''',
            (sub_id, min(100, max(1, limit)), max(0, offset)))]


def get_record(identity):
    with db.connect() as connection:
        row = connection.execute('SELECT * FROM live_recordings WHERE id=?', (identity,)).fetchone()
    return dict(row) if row else None


def latest_for_monitors():
    with db.connect() as connection:
        rows = connection.execute('''SELECT r.* FROM live_monitors m JOIN live_recordings r ON r.id=(
            SELECT id FROM live_recordings WHERE sub_id=m.sub_id AND is_aggregate=0 ORDER BY started_at DESC,id DESC LIMIT 1)''')
        return {row['sub_id']: dict(row) for row in rows}


def create_record(sub, room, info, *, monitor=None):
    identity = uuid.uuid4().hex
    started_at = db.utc_now()
    with db.connect() as connection:
        previous = connection.execute('''SELECT id FROM live_recordings WHERE sub_id=? AND session_id=? AND is_aggregate=0
            ORDER BY started_at DESC,id DESC LIMIT 1''', (sub['id'], info['session_id'])).fetchone()
        connection.execute('''INSERT INTO live_recordings
            (id,sub_id,room_url,session_id,previous_id,author,title,status,started_at,quality,broadcast_started_at)
            VALUES (?,?,?,?,?,?,?,'recording',?,?,?)''',
            (identity, sub['id'], room, info['session_id'], previous['id'] if previous else None,
             sub['nickname'] or info.get('nickname') or '抖音直播', info['title'][:500], started_at, info.get('quality',''),
             info.get('broadcast_started_at','')))
        if monitor is not None:
            timing = live_scheduling.cursors(monitor, now=started_at, active=True)
            changed = connection.execute("""UPDATE live_monitors SET status='recording',error='',checked_at=?,
                next_interval_at=?,next_plan_at=?,next_check_at=? WHERE sub_id=? AND enabled=1""",
                (started_at, timing['next_interval_at'], timing['next_plan_at'], timing['next_check_at'], sub['id']))
            if not changed.rowcount:
                raise ValueError('自动录播已关闭')
        return dict(connection.execute('SELECT * FROM live_recordings WHERE id=?', (identity,)).fetchone())


def update_record(identity, **changes):
    global record_revision
    allowed = {'status', 'finished_at', 'output_rel', 'entry_id', 'bytes', 'duration_seconds', 'reason', 'error', 'chat_status', 'chat_messages'}
    if not changes or not changes.keys() <= allowed:
        raise ValueError('Invalid recording update')
    with db.connect() as connection:
        connection.execute('UPDATE live_recordings SET ' + ','.join(f'{key}=?' for key in changes) + ' WHERE id=?',
                           (*changes.values(), identity))
    if changes.get('status') in ('completed', 'stopped', 'interrupted') or 'entry_id' in changes:
        record_revision += 1


def unfinished():
    with db.connect() as connection:
        return [dict(row) for row in connection.execute("SELECT * FROM live_recordings WHERE status IN ('recording','finalizing')")]
