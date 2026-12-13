"""Persistent subscription discovery and scan history.

The application database owns schema versioning. Importing this module never
opens a database; ``db.migrate`` applies SCHEMA with the other application tables.
"""
import datetime as dt
import json
import math
import uuid

from . import db, subscription_filters
from .redaction import redact_text
from .weibo_policy import REASONS as WEIBO_SKIP_REASONS


SCHEMA = """
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    blogger_id TEXT NOT NULL,
    nickname TEXT DEFAULT '',
    homepage TEXT DEFAULT '',
    enabled INTEGER DEFAULT 1,
    interval_minutes INTEGER DEFAULT 30,
    last_scan_at TEXT DEFAULT '',
    last_status TEXT DEFAULT '',
    last_error TEXT DEFAULT '',
    UNIQUE(platform, blogger_id)
);
CREATE TABLE IF NOT EXISTS seen_items (
    platform TEXT NOT NULL,
    blogger_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    created_at TEXT DEFAULT '',
    PRIMARY KEY(platform, blogger_id, item_id)
);
CREATE TABLE IF NOT EXISTS subscription_state (
    platform TEXT NOT NULL,
    blogger_id TEXT NOT NULL,
    baseline_completed_at TEXT NOT NULL,
    PRIMARY KEY(platform, blogger_id)
);
CREATE TABLE IF NOT EXISTS subscription_items (
    platform TEXT NOT NULL,
    blogger_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    params_json TEXT NOT NULL DEFAULT '{}',
    script_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    discovered_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    task_id TEXT,
    claim_token TEXT,
    last_error TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(platform, blogger_id, item_id)
);
CREATE INDEX IF NOT EXISTS idx_subscription_items_task
    ON subscription_items(task_id);
CREATE INDEX IF NOT EXISTS idx_subscription_items_content
    ON subscription_items(platform, item_id, status);
CREATE TABLE IF NOT EXISTS subscription_scans (
    id TEXT PRIMARY KEY,
    sub_id INTEGER NOT NULL,
    platform TEXT NOT NULL,
    blogger_id TEXT NOT NULL,
    trigger TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    items_count INTEGER NOT NULL DEFAULT 0,
    new_count INTEGER NOT NULL DEFAULT 0,
    baseline INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    snapshot_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_subscription_scans_sub_started
    ON subscription_scans(sub_id, started_at DESC, id DESC);
INSERT OR IGNORE INTO subscription_state(platform, blogger_id, baseline_completed_at)
    SELECT platform, blogger_id, COALESCE(NULLIF(MAX(created_at), ''), datetime('now'))
    FROM seen_items GROUP BY platform, blogger_id;
INSERT OR IGNORE INTO subscription_items(
    platform, blogger_id, item_id, status, discovered_at, updated_at)
    SELECT platform, blogger_id, item_id, 'legacy_seen',
        COALESCE(NULLIF(created_at, ''), datetime('now')),
        COALESCE(NULLIF(created_at, ''), datetime('now'))
    FROM seen_items;
"""

RETRYABLE = {"discovered", "failed", "interrupted", "pending_filter"}
ACTIVE = {"dispatching", "queued", "running"}


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def record_discoveries(sub, items, complete_keys=(), *, filter_counts=None):
    """Commit a whole successful baseline atomically, including an empty one.

Legacy seen records and explicit baseline entries remain suppressed. File
deletion never changes a previously downloaded item back into new content.
Only a verified complete manifest can establish a local download as complete.
"""
    timestamp = now()
    platform, blogger = sub["platform"], sub["blogger_id"]
    candidates = []
    complete_keys = set(complete_keys)
    unique = {str(item["item_id"]): item for item in items}
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rule = _current_rule(conn, platform, blogger)
        if rule is None:
            return False, []
        counts = {'filtered': 0, 'pending_filter': 0}
        first = conn.execute(
            "SELECT 1 FROM subscription_state WHERE platform=? AND blogger_id=?",
            (platform, blogger),
        ).fetchone() is None
        for item_id, item in unique.items():
            identity = (platform, blogger, item_id)
            complete = f"{platform}:{item_id}" in complete_keys
            initial = "downloaded" if complete else ("baseline" if first else "discovered")
            conn.execute(
                "INSERT OR IGNORE INTO subscription_items "
                "(platform,blogger_id,item_id,status,discovered_at,updated_at) VALUES (?,?,?,?,?,?)",
                (*identity, initial, timestamp, timestamp),
            )
            # Retain extracted topics outside task logs. Already-filtered
            # decisions stay final; loosening a rule never backfills old posts.
            metadata = subscription_filters.content_metadata(item)
            values = (str(item.get("title") or ""), _json(item.get("params") or {}),
                      item.get("script_id") or platform, _json(metadata))
            conn.execute(
                "UPDATE subscription_items SET title=?,params_json=?,script_id=?,content_json=? WHERE "
                "platform=? AND blogger_id=? AND item_id=? "
                "AND (title IS NOT ? OR params_json IS NOT ? OR script_id IS NOT ? OR content_json IS NOT ?)",
                (*values, *identity, *values),
            )
            if complete:
                # An active attempt remains owned by its task until settlement.
                conn.execute(
                    "UPDATE subscription_items SET status='downloaded',updated_at=?,last_error='' "
                    "WHERE platform=? AND blogger_id=? AND item_id=? "
                    "AND status NOT IN ('dispatching','queued','running')",
                    (timestamp, *identity),
                )
            elif platform == 'weibo' and item.get('weibo_skip') in WEIBO_SKIP_REASONS:
                updated = conn.execute(
                    "UPDATE subscription_items SET status='skipped',last_error=?,updated_at=? "
                    "WHERE platform=? AND blogger_id=? AND item_id=? "
                    "AND status IN ('discovered','pending_filter','failed','interrupted')",
                    (WEIBO_SKIP_REASONS[item['weibo_skip']], timestamp, *identity))
                if updated.rowcount:
                    counts['skipped'] = counts.get('skipped', 0) + 1
            conn.execute(
                "INSERT OR IGNORE INTO seen_items(platform,blogger_id,item_id,created_at) VALUES (?,?,?,?)",
                (*identity, timestamp),
            )
        conn.execute(
            "INSERT OR IGNORE INTO subscription_state(platform,blogger_id,baseline_completed_at) "
            "VALUES (?,?,?)", (platform, blogger, timestamp),
        )
        if not first:
            pending = conn.execute(
                "SELECT * FROM subscription_items WHERE platform=? AND blogger_id=? "
                "AND status IN ('discovered','failed','interrupted','pending_filter') ORDER BY discovered_at,item_id",
                (platform, blogger),
            ).fetchall()
            for row in pending:
                item_id = row["item_id"]
                if f"{platform}:{item_id}" in complete_keys:
                    conn.execute(
                        "UPDATE subscription_items SET status='downloaded',updated_at=?,last_error='' "
                        "WHERE platform=? AND blogger_id=? AND item_id=?",
                        (timestamp, platform, blogger, item_id),
                    )
                    continue
                decision = subscription_filters.evaluate(rule, json.loads(row['content_json']))
                _save_decision(conn, identity=(platform, blogger, item_id), decision=decision, timestamp=timestamp)
                if decision['result'] != 'matched':
                    counts[decision['result']] += 1
                    continue
                # A failed download remains retryable even after leaving the
                # platform's current first page. Its saved URL is the source.
                item = unique.get(item_id) or {
                    "item_id": item_id, "script_id": row["script_id"],
                    "params": json.loads(row["params_json"]), "title": row["title"],
                }
                candidate = {**item, "item_id": item_id, "platform": platform,
                             "blogger_id": blogger, "sub_id": sub["id"]}
                candidates.append({key: value for key, value in candidate.items()
                                   if key not in {'content_text', 'content_complete', 'hashtags', '_detail_id'}})
        if filter_counts is not None:
            filter_counts.update(counts)
    return first, candidates


def _current_rule(conn, platform, blogger):
    row = conn.execute('SELECT download_filter_json FROM subscriptions WHERE platform=? AND blogger_id=?',
                       (platform, blogger)).fetchone()
    # A removed subscription must not dispatch an in-flight scan's candidates.
    return json.loads(row['download_filter_json']) if row else None


def _save_decision(conn, identity, decision, timestamp):
    state = decision['result']
    conn.execute('UPDATE subscription_items SET filter_decision_json=?,updated_at=?,status=CASE '
                 "WHEN ?='matched' AND status='pending_filter' THEN 'discovered' "
                 "WHEN ?='matched' THEN status ELSE ? END WHERE platform=? AND blogger_id=? AND item_id=?",
                 (_json({**decision, 'at': timestamp}), timestamp, state, state, state, *identity))


def list_items(sub_id, *, limit=20, offset=0):
    """Small public projection: never return saved download parameters or full text."""
    limit, offset = min(100, max(1, int(limit))), max(0, int(offset))
    with db.connect() as conn:
        rows = conn.execute('SELECT i.item_id,i.title,i.status,i.discovered_at,i.updated_at,i.task_id,'
                            'i.last_error,i.filter_decision_json FROM subscription_items i JOIN subscriptions s '
                            'ON s.platform=i.platform AND s.blogger_id=i.blogger_id WHERE s.id=? '
                            'ORDER BY i.discovered_at DESC,i.item_id DESC LIMIT ? OFFSET ?',
                            (sub_id, limit, offset)).fetchall()
    return [{**{key: row[key] for key in row.keys() if key != 'filter_decision_json'},
             'filter_decision': json.loads(row['filter_decision_json'])} for row in rows]


def needs_filter_text(sub, item_ids):
    """Only unseen/retryable records may need extra platform detail requests."""
    needed = set(item_ids)
    with db.connect(existing=True) as conn:
        for identity in item_ids:
            row = conn.execute('SELECT status FROM subscription_items WHERE platform=? AND blogger_id=? AND item_id=?',
                               (sub['platform'], sub['blogger_id'], identity)).fetchone()
            if row and row['status'] not in RETRYABLE:
                needed.discard(identity)
    return needed


def pending_filter_items(sub, limit=10):
    """Resume incomplete-text checks even after a post leaves the list window."""
    with db.connect(existing=True) as conn:
        rows = conn.execute("SELECT item_id,title,params_json,script_id,content_json FROM subscription_items "
                            "WHERE platform=? AND blogger_id=? AND status='pending_filter' "
                            "ORDER BY updated_at,item_id LIMIT ?", (sub['platform'], sub['blogger_id'], limit)).fetchall()
    return [{'item_id': row['item_id'], 'title': row['title'], 'params': json.loads(row['params_json']),
             'script_id': row['script_id'], 'content_text': '', 'content_complete': False,
             '_detail_id': json.loads(row['content_json']).get('detail_id') or row['item_id'],
             'hashtags': json.loads(row['content_json']).get('tags') or []} for row in rows]


def claim_item(platform, blogger_id, item_id):
    """Reserve dispatch before creating a task; concurrent scans cannot duplicate it."""
    token = uuid.uuid4().hex
    identity = (platform, blogger_id, str(item_id))
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rule = _current_rule(conn, platform, blogger_id)
        if rule is None:
            return None
        row = conn.execute('SELECT status,content_json FROM subscription_items WHERE platform=? AND blogger_id=? AND item_id=?',
                           identity).fetchone()
        if not row or row['status'] not in RETRYABLE:
            return None
        decision = subscription_filters.evaluate(rule, json.loads(row['content_json']))
        _save_decision(conn, identity, decision, now())
        if decision['result'] != 'matched':
            return None
        active = conn.execute(
            "SELECT 1 FROM subscription_items WHERE platform=? AND item_id=? "
            "AND status IN ('dispatching','queued','running','downloaded') LIMIT 1",
            (platform, str(item_id)),
        ).fetchone()
        if active:
            return None
        cursor = conn.execute(
            "UPDATE subscription_items SET status='dispatching',claim_token=?,task_id=NULL,"
            "updated_at=?,last_error='' WHERE platform=? AND blogger_id=? AND item_id=? "
            "AND status IN ('discovered','failed','interrupted')",
            (token, now(), *identity),
        )
    return token if cursor.rowcount else None


def mark_enqueued(platform, blogger_id, item_id, task_id, claim_token):
    with db.connect() as conn:
        cursor = conn.execute(
            "UPDATE subscription_items SET status='queued',task_id=?,updated_at=? "
            "WHERE platform=? AND blogger_id=? AND item_id=? AND claim_token=? "
            "AND status='dispatching'",
            (task_id, now(), platform, blogger_id, str(item_id), claim_token),
        )
    return bool(cursor.rowcount)


def mark_dispatch_failed(platform, blogger_id, item_id, error, claim_token):
    with db.connect() as conn:
        conn.execute(
            "UPDATE subscription_items SET status='failed',updated_at=?,last_error=?,claim_token=NULL "
            "WHERE platform=? AND blogger_id=? AND item_id=? AND claim_token=? AND status='dispatching'",
            (now(), redact_text(str(error)), platform, blogger_id, str(item_id), claim_token),
        )


def record_task_result(task_id, status, error="", complete_verified=False):
    if status not in {"queued", "running", "success", "failed", "interrupted", "cancelled", "skipped"}:
        return False
    state = status
    if status == "success":
        state = "downloaded" if complete_verified else "failed"
        if not complete_verified:
            error = "下载进程已结束，但完整性清单未通过验证；等待重试"
    with db.connect() as conn:
        cursor = conn.execute(
            "UPDATE subscription_items SET status=?,updated_at=?,last_error=? WHERE task_id=?",
            (state, now(), redact_text(str(error or "")), task_id),
        )
    return bool(cursor.rowcount)


def downloaded_for_scan(sub, scan_id):
    """Count verified downloads from this scan, including its explicit retries.

    Discovery, baseline, filtered posts and a process exit code alone are not
    successful downloads. Older tasks without a scan link are not guessed.
    """
    with db.connect() as conn:
        return conn.execute(
            """SELECT COUNT(*) FROM subscription_items i JOIN tasks t ON t.id=i.task_id
               WHERE i.platform=? AND i.blogger_id=? AND i.status='downloaded'
               AND t.status='success'
               AND json_extract(t.metadata_json,'$.subscription.scan_id')=?""",
            (sub['platform'], sub['blogger_id'], scan_id),
        ).fetchone()[0]


def link_retry(parent_task_id, task_id):
    """An explicit retry can revive a cancelled item while preserving old tasks."""
    with db.connect() as conn:
        cursor = conn.execute(
            "UPDATE subscription_items SET status='queued',task_id=?,updated_at=?,last_error='' "
            "WHERE task_id=? AND status IN ('failed','interrupted','cancelled')",
            (task_id, now(), parent_task_id),
        )
    return bool(cursor.rowcount)


def begin_scan(sub, trigger):
    scan_id = uuid.uuid4().hex
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO subscription_scans(id,sub_id,platform,blogger_id,trigger,status,started_at) "
            "VALUES (?,?,?,?,?,'running',?)",
            (scan_id, sub["id"], sub["platform"], sub["blogger_id"], trigger, now()),
        )
    return scan_id


def save_scan_snapshot(scan_id, snapshot):
    with db.connect() as conn:
        conn.execute("UPDATE subscription_scans SET snapshot_json=? WHERE id=?",
                     (_json(snapshot), scan_id))


def finish_scan(scan_id, status, snapshot, *, items_count=0, new_count=0, baseline=False, error=""):
    with db.connect() as conn:
        conn.execute(
            "UPDATE subscription_scans SET status=?,finished_at=?,items_count=?,new_count=?,baseline=?,"
            "error=?,snapshot_json=? WHERE id=?",
            (status, now(), items_count, new_count, int(baseline), redact_text(str(error or "")),
             _json(snapshot), scan_id),
        )


def latest_snapshots():
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT s.sub_id,s.snapshot_json FROM subscriptions b JOIN subscription_scans s ON s.rowid="
            "(SELECT rowid FROM subscription_scans WHERE sub_id=b.id ORDER BY started_at DESC,rowid DESC LIMIT 1)"
        ).fetchall()
    result = {}
    for row in rows:
        try:
            snapshot = json.loads(row["snapshot_json"])
            if snapshot:
                result[row["sub_id"]] = snapshot
        except (ValueError, TypeError):
            continue
    return result


def public_coverage(snapshot_json):
    """Read a small whitelisted projection, never return an arbitrary snapshot."""
    if not isinstance(snapshot_json, str) or len(snapshot_json) > 16384:
        return {}
    try:
        snapshot = json.loads(snapshot_json)
    except (ValueError, TypeError):
        return {}
    coverage = snapshot.get('coverage') if isinstance(snapshot, dict) else None
    if not isinstance(coverage, dict):
        return {}
    result = {}
    if isinstance(coverage.get('complete'), bool):
        result['complete'] = coverage['complete']
    status = coverage.get('http_status')
    if type(status) is int and 400 <= status <= 599:
        result['http_status'] = status
    for key in ('reason', 'scope', 'oldest_at', 'cutoff_at'):
        if isinstance(coverage.get(key), str):
            result[key] = redact_text(coverage[key][:200])
    for key in ('pages', 'items', 'elapsed_seconds'):
        value = coverage.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
            result[key] = value
    return result


def list_scans(sub_id=None, *, limit=50, offset=0):
    limit, offset = min(200, max(1, int(limit))), max(0, int(offset))
    clause = " WHERE sub_id=?" if sub_id is not None else ""
    values = (sub_id,) if sub_id is not None else ()
    # Page on the narrow sub/started index. Projecting snapshots before LIMIT
    # reads the entire history on a global request, including skipped pages.
    order = " ORDER BY started_at DESC,rowid DESC"
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id,sub_id,platform,blogger_id,trigger,status,started_at,finished_at,"
            "items_count,new_count,baseline,error,substr(snapshot_json,1,16385) AS snapshot_json "
            "FROM subscription_scans WHERE rowid IN (SELECT rowid FROM subscription_scans" + clause +
            order + " LIMIT ? OFFSET ?)" + order, (*values, limit, offset),
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item['coverage'] = public_coverage(item.pop('snapshot_json'))
        result.append(item)
    return result


def recover_scans():
    """A killed scan is interrupted, never silently converted into success."""
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM subscription_scans WHERE status='running'").fetchall()
        for row in rows:
            try:
                snapshot = json.loads(row["snapshot_json"])
            except (ValueError, TypeError):
                snapshot = {}
            snapshot.update(status="interrupted", revision=snapshot.get("revision", 0) + 1,
                            last_status="error", last_error="上次扫描因程序退出而中断")
            snapshot["progress"] = {**snapshot.get("progress", {}), "label": "扫描已中断，请重新扫描"}
            conn.execute(
                "UPDATE subscription_scans SET status='interrupted',finished_at=?,error=?,snapshot_json=? "
                "WHERE id=?", (now(), snapshot["last_error"], _json(snapshot), row["id"]),
            )
            # A newer scan imported from standby must retain its result.
            conn.execute("UPDATE subscriptions SET last_status='error',last_error=? WHERE id=? AND "
                         "?=(SELECT id FROM subscription_scans WHERE sub_id=? ORDER BY started_at DESC,rowid DESC LIMIT 1)",
                         (snapshot["last_error"], row["sub_id"], row["id"], row["sub_id"]))


def reconcile_tasks(tasks=None, complete_checker=None):
    """Repair task links after a restart, including a crash during dispatch."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM subscription_items WHERE status IN ('dispatching','queued','running')"
        ).fetchall()
    if not rows:
        return
    wanted_ids = {row["task_id"] for row in rows if row["task_id"]}
    by_id, by_claim = {}, {}
    if tasks is None:
        from . import task_manager
        from .task_store import TaskStore
        with db.connect() as conn:
            by_id = {r["id"]: TaskStore._decode(r) for r in conn.execute(
                "SELECT * FROM tasks WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(list(wanted_ids)),))}
        # Only a crash between dispatch and linking can require a claim-token search.
        tasks = task_manager.iter_subscription_tasks() if any(
            row["task_id"] not in by_id and row["claim_token"] for row in rows) else ()
    wanted_claims = {r["claim_token"] for r in rows if r["claim_token"] and r["task_id"] not in by_id}
    for task in tasks:
        if task["id"] in wanted_ids:
            by_id[task["id"]] = task
        metadata = task.get("metadata") or {}
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except ValueError:
                metadata = {}
        source = metadata.get("subscription") or {}
        if source.get("claim_token") in wanted_claims:
            by_claim[source["claim_token"]] = task
        if len(by_id) == len(wanted_ids) and len(by_claim) == len(wanted_claims):
            break
    for row in rows:
        task = by_id.get(row["task_id"]) or by_claim.get(row["claim_token"])
        if task:
            if row["status"] == "dispatching":
                mark_enqueued(row["platform"], row["blogger_id"], row["item_id"],
                              task["id"], row["claim_token"])
            complete = bool(complete_checker and task["status"] == "success" and complete_checker(task))
            reason = (task.get('progress') or {}).get('label') if task['status'] == 'skipped' else task.get('error')
            record_task_result(task["id"], task["status"], reason or "", complete)
        else:
            with db.connect() as conn:
                conn.execute(
                    "UPDATE subscription_items SET status='interrupted',updated_at=?,last_error=?,"
                    "claim_token=NULL WHERE platform=? AND blogger_id=? AND item_id=?",
                    (now(), "上次入队或下载中断，等待重新扫描", row["platform"], row["blogger_id"], row["item_id"]),
                )
