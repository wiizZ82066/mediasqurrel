import asyncio
import os
import json
from email import policy
from email.parser import BytesParser
from pathlib import Path
import smtplib
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

from app import archive, catalog, config, db, mail_delivery as delivery, mail_media as media, mail_store as store, mail_weibo
from app.task_store import TaskStore


class MailDeliveryTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name).resolve()
        self.library = root / 'library'
        self.library.mkdir()
        paths = patch.multiple(config, DATA_DIR=str(root), CACHE_DIR=str(root), DB_PATH=str(root/'app.db'),
                               LIBRARY_ROOT=str(self.library), uses_prepared_database=lambda _: False)
        paths.start()
        self.addCleanup(paths.stop)
        db.migrate()
        store.initialize()
        protector = patch.object(store, 'seal', return_value=b'opaque blob')
        protector.start()
        self.addCleanup(protector.stop)
        self.save()
        self.task = self.create_work()
        self.client = MagicMock()
        self.client.esmtp_features = {'size': '20000000'}
        self.client.noop.return_value = (250, b'OK')
        self.client.sendmail.return_value = {}
        transport = patch.object(delivery, 'open_smtp', return_value=self.client)
        self.open_client = transport.start()
        self.addCleanup(transport.stop)
        closing = patch.object(delivery, '_closing', threading.Event())
        closing.start()
        self.addCleanup(closing.stop)

    def save(self, recipient='target@qq.com', enabled=True):
        return store.save('sender@qq.com', recipient, 'example1234', enabled)

    def create_work(self):
        post = archive.begin_entry(self.library, '作者', '25-01-01', 'weibo', 'Example42')
        folder = Path(post.folder)
        (folder/'photo').mkdir()
        (folder/'live').mkdir()
        (folder/'photo'/'01.jpg').write_bytes(b'photo')
        (folder/'live'/'01.mov').write_bytes(b'live')
        (folder/'context.md').write_text('- **作者**: 作者\n' + chr(96)*3 + '\n作品正文\n' + chr(96)*3, encoding='utf-8')
        (folder/'unrelated.jpg').write_bytes(b'private')
        (folder/'state.json').write_bytes(b'private')
        post.complete(['context.md', 'photo/01.jpg', 'live/01.mov'])
        task = dict(id='work1', status='success', script_id='weibo', script_name='微博', script_icon='',
                    created_at=store.utc_now(), finished_at=store.utc_now(), params={'out':str(self.library)},
                    metadata={}, progress={}, output_dir=str(folder), content_key='weibo:Example42')
        TaskStore().save(task)
        return task

    def test_replaced_folder_cannot_redirect_an_existing_manual_task_or_email(self):
        from app import library_service, task_files
        folder = Path(self.task['output_dir'])
        task = {**self.task, 'content_key': None}
        root = catalog.register_root(self.library)
        catalog.scan_root(root['id'])
        original = library_service.task_entry(task)
        marker = archive.read_manifest(folder)
        marker.update(item_id='Example43', entry_id='f0188068-051b-44ed-b913-834712469253')
        (folder / 'entry.json').write_text(json.dumps(marker), encoding='utf-8')
        catalog.scan_root(root['id'])
        replacement = catalog.locate_entry(folder)
        self.assertNotEqual(replacement['id'], original['id'])
        self.assertEqual(replacement['item_id'], 'Example43')
        self.assertIsNone(library_service.task_entry(task))
        with self.assertRaises(ValueError):
            media.resolve(task)
        with self.assertRaises(HTTPException):
            task_files.output_directory(task)

    def test_capture_lock_failure_wakes_worker_and_recovers_once(self):
        async def run():
            wake, recover = asyncio.Event(), asyncio.Event()
            with patch.multiple(delivery, _wake=wake, _recover=recover, _worker=object(), _enabled=True):
                with patch.object(store, 'capture', side_effect=sqlite3.OperationalError('busy')):
                    await delivery.completed(self.task)
                self.assertTrue(wake.is_set() and recover.is_set())
                store.recover()
                store.recover()
                self.assertEqual(len(store.public()['recent']), 1)
        asyncio.run(run())

    def test_mail_worker_recovers_from_initial_queue_lock_without_restart(self):
        async def run():
            initialize = store.initialize
            ready = asyncio.Event()
            loop = asyncio.get_running_loop()

            def initialize_once_unlocked(receipt):
                if startup.call_count == 1:
                    raise sqlite3.OperationalError('locked')
                initialize(receipt)
                loop.call_soon_threadsafe(ready.set)

            with patch.object(store, 'initialize', side_effect=initialize_once_unlocked) as startup:
                await delivery.start()
                try:
                    self.assertIsNotNone(delivery._worker)
                    delivery.notify()
                    await asyncio.wait_for(ready.wait(), 8)
                finally:
                    await delivery.stop()

        asyncio.run(run())

    def test_failed_receipt_write_unblocks_settings_without_resending(self):
        store.capture(self.task)

        async def run():
            loop = asyncio.get_running_loop()
            inspected = asyncio.Event()
            update, claim = store.update, store.claim

            def unavailable(key, **values):
                if values.get('state') == 'sent':
                    loop.call_soon_threadsafe(delivery.notify)
                    raise sqlite3.OperationalError('locked')
                update(key, **values)

            def next_job(*args):
                if self.client.sendmail.called:
                    loop.call_soon_threadsafe(inspected.set)
                return claim(*args)

            with patch.object(store, 'update', side_effect=unavailable), patch.object(store, 'claim', side_effect=next_job):
                await delivery.start()
                try:
                    await asyncio.wait_for(inspected.wait(), 8)
                finally:
                    await delivery.stop()

        asyncio.run(run())
        self.assertEqual(store.public()['recent'][0]['state'], 'sent')
        self.assertFalse(store._receipt_path().exists())
        self.assertIsNone(store.claim()[0])
        self.assertEqual(self.client.sendmail.call_count, 1)
        self.save()

    def deliver_next(self):
        job, pref = store.claim()
        self.assertIsNotNone(job)
        delivery.deliver(job, pref)
        return store.public()['recent'][0]

    def index_recording(self):
        entry = archive.begin_entry(self.library, '测试博主', '25-01-01', 'douyin', 'Recording1')
        folder = Path(entry.folder)
        (folder/'recording.mp4').write_bytes(b'fixture')
        (folder/'context.md').write_text('测试录播', encoding='utf-8')
        entry.complete(['context.md', 'recording.mp4'])
        root = catalog.register_root(self.library)
        catalog.scan_entry(root['id'], folder.relative_to(self.library).as_posix())
        return catalog.locate_entry(folder)['id']

    def create_recording(self, identity, entry_id, *, status='completed', finished_at=None, aggregate=0, collection=0):
        with db.connect() as c:
            c.execute("""INSERT INTO live_recordings
                (id,room_url,session_id,author,title,status,started_at,finished_at,entry_id,
                 duration_seconds,chat_messages,chat_status,is_aggregate,is_collection)
                VALUES (?,'','session','测试博主',?,?,'2025-01-01T17:00:00+00:00',?,?,3723.2,17,
                        'captured_with_gaps',?,?)""",
                (identity, '晚间直播 token=privateMock', status, finished_at or db.utc_now(), entry_id, aggregate, collection))

    def test_recording_worker_sends_one_text_receipt_on_publication_and_recovers_manual_stop(self):
        TaskStore().save({**self.task, 'finished_at': '2000-01-01T00:00:00Z'})
        entry = self.index_recording()
        self.create_recording('manual', entry, status='stopped')

        async def wait_for_sent(count):
            async def sent():
                while sum(row['state'] == 'sent' for row in store.public()['recent']) < count:
                    await asyncio.sleep(.02)
            await asyncio.wait_for(sent(), 8)

        async def run():
            await delivery.start()
            try:
                await wait_for_sent(1)
                self.create_recording('broadcast', entry)
                delivery.recording_saved('broadcast')
                delivery.recording_saved('broadcast')
                await wait_for_sent(2)
            finally:
                await delivery.stop()

        with (patch.object(delivery, '_closing', threading.Event()), patch.object(delivery, '_enabled', False),
              patch.object(media, 'workspace', side_effect=AssertionError('recordings have no attachments')),
              patch.object(media, 'task_by_id', side_effect=AssertionError('recordings use archived metadata'))):
            asyncio.run(run())
        store.recover()
        self.assertIsNone(store.claim()[0])
        self.assertEqual(self.client.sendmail.call_count, 2)
        for call, result in zip(self.client.sendmail.call_args_list, ['已手动停止', '已正常下播']):
            message = BytesParser(policy=policy.default).parsebytes(call.args[2])
            self.assertTrue(message['Subject'].startswith('录播完成 · 测试博主 · 晚间直播'))
            self.assertEqual(message['To'], 'target@qq.com')
            self.assertEqual(message.get_content_type(), 'text/plain')
            self.assertFalse(message.is_multipart())
            self.assertNotIn('privateMock', message['Subject'] + message.get_content())
            for value in (result, '2025-01-02 01:00:00', '1:02:03', '17 条（存在采集缺口）'):
                self.assertIn(value, message.get_content())
        self.assertTrue(all(row['recording'] and row['done'] == row['total'] == 1
                            for row in store.public()['recent']))

    def test_recording_eligibility_excludes_history_missing_media_and_synthetic_collections(self):
        entry = self.index_recording()
        self.create_recording('past', entry, finished_at='2001-01-01T00:00:00+00:00')
        self.create_recording('unindexed', None)
        for status in ('failed', 'interrupted', 'finalizing', 'recording'):
            self.create_recording(status, entry, status=status)
        self.create_recording('daily', entry, aggregate=1)
        self.create_recording('collection', entry, collection=1)
        store.capture_recordings()
        self.assertFalse(store.public()['recent'])
        self.create_recording('missing', entry)
        with db.connect() as c:
            c.execute("UPDATE media_entries SET availability='missing' WHERE id=?", (entry,))
        store.capture_recordings('missing')
        self.assertFalse(store.public()['recent'])

    def test_recording_upgrade_uses_its_own_cutoff_and_preserves_existing_mail(self):
        entry = self.index_recording()
        old_mail = Path(config.DATA_DIR)/'legacy'
        old_mail.mkdir()
        with patch.object(config, 'DATA_DIR', str(old_mail)):
            with store.connect() as c:
                c.executescript(store._SCHEMA)
                c.execute("""UPDATE preferences SET enabled=1,sender='sender@qq.com',recipient='target@qq.com',
                             sealed=?,since='2020-01-01T00:00:00.000Z'""", (b'opaque blob',))
                store.add(c, 'existing', 'existing', False)
            with patch.object(store, 'utc_now', return_value='2025-02-01T00:00:00.000Z'):
                store.initialize()
            store.initialize()
            self.create_recording('before', entry, finished_at='2025-01-31T23:59:59.999+00:00')
            self.create_recording('after', entry, finished_at='2025-02-01T00:00:00.000+00:00')
            store.capture_recordings()
            with store.connect() as c:
                self.assertEqual(store.preferences(c)['recording_since'], '2025-02-01T00:00:00.000Z')
                self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], 3)
            self.assertFalse(store.public()['login_enabled'])
            self.assertTrue(store.public()['has_code'])
            self.assertEqual({r['id'] for r in store.public()['recent']}, {'existing', 'live-after'})
            self.save('newtarget@qq.com')
            store.capture_recordings()
            self.assertIsNone(store.claim()[0])
            self.assertTrue(all(r['state'] == 'cancelled' for r in store.public()['recent']))

    def test_recording_resend_reuses_message_id_and_needs_no_media_disk(self):
        self.create_recording('retry', self.index_recording())
        store.capture_recordings('retry')
        with patch.object(db, 'connect', side_effect=OSError('removable media offline')):
            self.client.sendmail.side_effect = smtplib.SMTPServerDisconnected()
            result = self.deliver_next()
            self.assertEqual(result['state'], 'queued')
            store.initialize()
            self.assertIsNone(store.claim()[0])
            self.client.sendmail.side_effect = None
            with patch.object(store.time, 'time', return_value=result['due'] + 1):
                self.assertEqual(self.deliver_next()['state'], 'sent')
        ids = [BytesParser(policy=policy.default).parsebytes(call.args[2])['Message-ID']
               for call in self.client.sendmail.call_args_list]
        self.assertEqual(ids, [ids[0], ids[0]])

    def test_manual_and_subscription_completion_use_only_the_declared_files_and_recover_once(self):
        store.capture(self.task)
        store.capture({**self.task, 'metadata': {'subscription': {'sub_id': 7}}})
        store.recover()
        result = self.deliver_next()
        self.assertEqual((result['state'], result['done']), ('sent', 1))
        message = BytesParser(policy=policy.default).parsebytes(self.client.sendmail.call_args.args[2])
        self.assertEqual(message['To'], 'target@qq.com')
        self.assertIn('作品正文', message.get_body().get_content())
        self.assertEqual({p.get_filename():p.get_payload(decode=True) for p in message.iter_attachments()},
                         {'01.jpg':b'photo','01.mov':b'live'})
        store.initialize()
        store.recover()
        self.assertIsNone(store.claim()[0])

    def test_download_attachments_exclude_old_tasks_and_recordings_even_with_douyin_script_id(self):
        for name, values in [('old', {'finished_at':'2001-01-01T00:00:00Z'}), ('failed', {'status':'failed'}),
                             ('recording', {'metadata':{'live':{}},'script_id':'douyin'}),
                             ('diagnostic', {'metadata':{'diagnostic':True}})]:
            task = {**self.task, **values, 'id':name}
            TaskStore().save(task)
            store.capture(task)
        store.recover()
        with store.connect() as connection:
            self.assertEqual([r[0] for r in connection.execute('SELECT task_id FROM delivery')], ['work1'])

    def test_sample_is_explicit_and_repeat_clicks_do_not_send_again(self):
        self.save(enabled=False)
        store.capture(self.task)
        key = store.queue_test(self.task['id'])
        self.assertEqual(key, store.queue_test(self.task['id']))
        self.assertEqual(self.deliver_next()['state'], 'sent')
        self.assertEqual(key, store.queue_test(self.task['id']))
        self.assertIsNone(store.claim()[0])

    def test_login_mail_is_opt_in_per_outage_and_never_needs_media_or_a_settings_page(self):
        from app import account_status
        accounts = {'weibo': 'expired', 'douyin': 'expired'}
        self.assertIsNone(store.claim(accounts)[0])
        self.assertFalse(store.public()['recent'])
        store.save('sender@qq.com', 'target@qq.com', '', False, True)
        sessions = {key: account_status.LocalSession('test-version', True) for key in accounts}

        async def wait_for_sent(count):
            async with asyncio.timeout(8):
                while sum(row['state'] == 'sent' for row in store.public()['recent']) < count:
                    await asyncio.sleep(.02)

        async def run():
            await delivery.start()
            try:
                with patch.object(account_status, '_local', side_effect=sessions.__getitem__), \
                        patch.object(account_status.platform_worker, 'verify_account', return_value='expired'):
                    account_status.start()
                    try:
                        await wait_for_sent(2)
                        for _ in range(4):
                            self.assertEqual(account_status.snapshot()['items']['weibo']['status'], 'expired')
                        await account_status.stop()
                        await delivery.stop()
                        await delivery.start()
                        account_status.start()
                        async with asyncio.timeout(8):
                            while delivery._accounts != accounts or delivery.busy() or delivery._wake.is_set():
                                await asyncio.sleep(.02)
                        self.assertEqual(self.client.sendmail.call_count, 2)
                        # Even a brief recovery while SMTP is occupied rearms only Weibo.
                        account_status.changed('weibo')
                        sessions['weibo'] = account_status.LocalSession('new-version', True)
                        account_status.wake('weibo')
                        await wait_for_sent(3)
                    finally:
                        await account_status.stop()
            finally:
                await delivery.stop()

        with patch.object(media, 'task_by_id', side_effect=AssertionError), \
                patch.object(media, 'workspace', side_effect=AssertionError), \
                patch.object(db, 'connect', side_effect=OSError('media drive offline')):
            asyncio.run(run())
        rows = store.public()['recent']
        self.assertCountEqual([row['login_platform'] for row in rows], ['weibo', 'douyin', 'weibo'])
        self.assertEqual(self.client.sendmail.call_count, 3)
        for call in self.client.sendmail.call_args_list:
            message = BytesParser(policy=policy.default).parsebytes(call.args[2])
            self.assertEqual(message['To'], 'target@qq.com')
            self.assertRegex(message['Subject'], 'Media Squirrel · (微博|抖音)登录已失效')
            self.assertEqual(message.get_content_type(), 'text/plain')
            self.assertIn('设置 → 平台账号', message.get_content())
            self.assertNotIn('test-version', message.get_content())
            self.assertNotIn('example1234', message.get_content())

    def test_unknown_does_not_send_or_rearm_and_recovery_cancels_stale_retries(self):
        store.save('sender@qq.com', 'target@qq.com', '', True, True)
        for status in ('signed_out', 'pending', 'unknown', 'signed_in'):
            self.assertIsNone(store.claim({'weibo': status})[0])
        self.assertFalse(store.public()['recent'])
        expired = {'weibo': 'expired'}
        job, _ = store.claim(expired)
        store.update(job['id'], state='queued')
        store.initialize()
        self.assertEqual(store.claim(), (None, None))
        self.assertEqual(store.claim({'weibo': 'unknown'}), (None, None))
        self.assertEqual(store.claim(expired)[0]['id'], job['id'])
        store.update(job['id'], state='failed')
        store.claim({'weibo': 'signed_in'})
        self.assertEqual(store.public()['recent'][0]['state'], 'cancelled')
        with self.assertRaises(ValueError):
            store.retry(job['id'])
        self.assertNotEqual(store.claim(expired)[0]['id'], job['id'])

    def test_relogin_during_smtp_connection_drops_the_pending_reminder(self):
        store.save('sender@qq.com', 'target@qq.com', '', False, True)
        job, preferences = store.claim({'douyin': 'expired'})
        with patch.object(delivery, '_accounts', {'douyin': 'expired'}):
            def connect(_):
                delivery._accounts['douyin'] = 'signed_in'
                return self.client
            self.open_client.side_effect = connect
            delivery.deliver(job, preferences)
            self.assertIsNone(store.claim(delivery._accounts)[0])
        self.client.sendmail.assert_not_called()
        self.assertEqual(store.public()['recent'][0]['state'], 'cancelled')

    def test_login_and_attachment_preferences_are_independent_and_recipient_change_cancels_retries(self):
        store.save('sender@qq.com', 'target@qq.com', '', True, True)
        self.assertTrue(self.save()['login_enabled'])  # Older client does not reset the switch.
        store.capture(self.task)
        expired = {'weibo': 'expired'}
        job, _ = store.claim(expired)
        self.assertEqual(job['login_platform'], 'weibo')
        store.update(job['id'], state='queued')
        store.save('sender@qq.com', 'target@qq.com', '', True, False)
        self.assertEqual(store.claim(expired)[0]['id'], self.task['id'])
        store.update(self.task['id'], state='sent')
        store.save('sender@qq.com', 'target@qq.com', '', False, True)
        self.assertIsNone(store.claim(expired)[0])
        store.claim({'weibo': 'signed_in'})
        job, _ = store.claim(expired)
        store.update(job['id'], state='queued')
        store.save('sender@qq.com', 'new@qq.com', '', False, True)
        self.assertIsNone(store.claim(expired)[0])
        self.assertFalse(store.public()['active'])

    def test_changing_recipient_cannot_redirect_previously_queued_attachments(self):
        store.capture(self.task)
        self.save('another@qq.com')
        self.assertEqual(store.public()['recent'][0]['state'], 'cancelled')
        self.assertIsNone(store.claim()[0])
        with self.assertRaises(ValueError):
            store.save('new@qq.com', 'target@qq.com', '', True)
        self.assertNotIn('sealed', store.public())

    def test_worker_resends_after_a_lost_response_without_user_input(self):
        store.capture(self.task)
        self.client.sendmail.side_effect = [smtplib.SMTPServerDisconnected(), {}]

        async def run():
            with patch.object(store, 'RESEND_DELAY', .05):
                await delivery.start()
                try:
                    async with asyncio.timeout(8):
                        while (await asyncio.to_thread(store.public))['recent'][0]['state'] != 'sent':
                            await asyncio.sleep(.02)
                finally:
                    await delivery.stop()

        asyncio.run(run())
        self.assertEqual(self.client.sendmail.call_count, 2)

    def test_cleanup_failure_cannot_requeue_a_delivered_envelope(self):
        store.capture(self.task)
        original = delivery._messages

        def failing_cleanup(*args):
            yield from original(*args)
            raise OSError('temporary directory busy')

        with patch.object(delivery, '_messages', failing_cleanup):
            self.assertEqual(self.deliver_next()['state'], 'sent')
        store.initialize()
        self.assertIsNone(store.claim()[0])
        self.assertEqual(self.client.sendmail.call_count, 1)

    def test_lost_response_automatically_resends_only_once_even_across_restarts(self):
        self.client.sendmail.side_effect = smtplib.SMTPServerDisconnected()
        store.capture(self.task)
        result = self.deliver_next()
        self.assertEqual(result['state'], 'queued')
        self.assertEqual(result['due'] - result['updated'], store.RESEND_DELAY)
        store.initialize()
        self.assertIsNone(store.claim()[0])
        with self.assertRaises(ValueError):
            store.retry(result['id'])
        with patch.object(store.time, 'time', return_value=result['due'] + 1):
            self.assertEqual(self.deliver_next()['state'], 'failed')
        store.initialize()
        self.assertIsNone(store.claim()[0])
        self.assertEqual(self.client.sendmail.call_count, 2)
        store.retry(result['id'])
        self.client.sendmail.side_effect = None
        self.assertEqual(self.deliver_next()['state'], 'sent')

    def test_legacy_missing_reply_is_repaired_but_changing_recipient_cancels_the_resend(self):
        store.capture(self.task)
        store.update(self.task['id'], state='uncertain')
        store.initialize()
        row = store.public()['recent'][0]
        self.assertEqual(row['state'], 'queued')
        self.save('another@qq.com')
        with patch.object(store.time, 'time', return_value=row['due'] + 1):
            self.assertIsNone(store.claim()[0])

    def test_restart_replays_a_confirmed_receipt_before_claiming_any_more_work(self):
        store.capture(self.task)
        update = store.update

        def locked(key, **values):
            if values.get('state') == 'sent':
                raise sqlite3.OperationalError('busy')
            update(key, **values)

        with patch.object(store, 'update', side_effect=locked):
            self.deliver_next()
        self.assertTrue(store._receipt_path().exists())
        self.assertNotIn('@', store._receipt_path().read_text(encoding='utf-8'))
        store.initialize()
        store.initialize()
        row = store.public()['recent'][0]
        self.assertEqual((row['state'], row['done']), ('sent', 1))
        self.assertIsNone(store.claim()[0])
        self.assertEqual(self.client.sendmail.call_count, 1)
        self.assertFalse(store._receipt_path().exists())

    def test_buffered_receipt_works_even_when_the_disk_cannot_write_a_file(self):
        store.capture(self.task)
        key = self.task['id']
        store.update(key, state='sending', total=2)
        with patch.object(store, 'atomic_write_text', side_effect=OSError('full')):
            receipt = store.defer_receipt(key, 1)
        store.initialize(receipt)
        job, _ = store.claim()
        self.assertEqual((job['id'], job['done'], job['total']), (key, 1, 2))

    def test_partial_delivery_resumes_at_first_unaccepted_envelope(self):
        # A multipart delivery already planned by a previous version must resume unchanged.
        folder = Path(self.task['output_dir'])
        names = ['photo/01.jpg', 'live/01.mov']
        for name in names:
            (folder/name).write_bytes(b'x'*210000)
        archive.ArchiveEntry(folder, archive.read_manifest(folder), False).complete(['context.md', *names])
        self.client.esmtp_features['size'] = '650000'
        self.client.sendmail.side_effect = [{}, smtplib.SMTPDataError(552,b'size')]
        store.capture(self.task)
        store.update(self.task['id'], total=2, wire_limit=650000, attempts=5)
        result = self.deliver_next()
        self.assertEqual((result['state'], result['done'], result['total']), ('failed',1,2))
        with store.connect() as connection:
            # Once the first envelope succeeds its previous failures no longer count.
            self.assertEqual(connection.execute('SELECT attempts FROM delivery').fetchone()[0], 1)
        store.retry(result['id'])
        self.client.sendmail.side_effect = None
        self.assertEqual(self.deliver_next()['done'], 2)
        envelopes = [BytesParser(policy=policy.default).parsebytes(call.args[2]) for call in self.client.sendmail.call_args_list]
        self.assertNotEqual(envelopes[0]['Message-ID'], envelopes[1]['Message-ID'])
        self.assertEqual(envelopes[1]['Message-ID'], envelopes[2]['Message-ID'])

    def test_weibo_keeps_every_original_at_the_exact_negotiated_size_even_above_twenty_files(self):
        root = Path(self.task['output_dir'])
        payloads = {f'{n:02d}.jpg': os.urandom(6500) for n in range(1, 24)}
        paths = []
        for name, data in payloads.items():
            path = root / 'photo' / name
            path.write_bytes(data)
            paths.append(path)
        work = media.Work('作者', '微博', '原文长一些 😊' * 900, tuple(paths))
        store.capture(self.task)
        job, pref = store.claim()
        with media.workspace() as scratch:
            full = delivery.build_message(work, list(media.originals(work, scratch)), (), job,
                                          pref['sender'], pref['recipient'], 1, 1)
            limit = len(full.as_bytes())
        self.client.esmtp_features['size'] = str(limit)
        with patch.object(store, 'LIMIT', 100000), patch.object(media, 'resolve', return_value=work), \
                patch.object(mail_weibo, '_image_copy', side_effect=AssertionError):
            delivery.deliver(job, pref)
        self.client.sendmail.assert_called_once()
        data = self.client.sendmail.call_args.args[2]
        self.assertEqual(len(data), limit)
        msg = BytesParser(policy=policy.default).parsebytes(data)
        attached = {p.get_filename(): p.get_payload(decode=True) for p in msg.iter_attachments()}
        self.assertEqual(attached.pop('作品正文.txt').decode(), work.text)
        self.assertEqual(attached, payloads)

    def test_weibo_keeps_photos_first_and_reconnects_before_sending_a_single_complete_post(self):
        folder = Path(self.task['output_dir'])
        photo, movie = folder/'photo'/'01.jpg', folder/'live'/'01.mov'
        photo.write_bytes(os.urandom(12000))
        movie.write_bytes(os.urandom(150000))
        original_photo, original_movie = photo.read_bytes(), movie.read_bytes()
        work = media.Work('作者', '微博', '正文', (photo, movie))
        self.client.esmtp_features['size'] = '100000'
        self.client.noop.side_effect = smtplib.SMTPServerDisconnected()
        next_client = MagicMock(esmtp_features={'size':'100000'})
        next_client.sendmail.return_value = {}
        self.open_client.side_effect = [self.client, next_client]

        def copy_video(part, target, dest, stop):
            dest.write_bytes(b'playable-copy')
            return media.Attachment(dest, '01.mov（邮件版）.mp4', 0, dest.stat().st_size, 'video/mp4')

        with patch.object(media, 'resolve', return_value=work), patch.object(mail_weibo, '_video_copy', copy_video), \
                patch.object(mail_weibo, '_image_copy', side_effect=AssertionError):
            store.capture(self.task)
            receipt = self.deliver_next()
        self.assertEqual((receipt['state'],receipt['done'],receipt['total']), ('sent',1,1))
        self.client.sendmail.assert_not_called()
        next_client.sendmail.assert_called_once()
        msg = BytesParser(policy=policy.default).parsebytes(next_client.sendmail.call_args.args[2])
        self.assertIn('邮件版', msg.get_body().get_content())
        self.assertEqual([p.get_payload(decode=True) for p in msg.iter_attachments()], [original_photo,b'playable-copy'])
        self.assertEqual((photo.read_bytes(),movie.read_bytes()), (original_photo,original_movie))
        self.assertFalse(list((Path(config.CACHE_DIR)/'mail-attachments').glob('job-*')))

    def test_weibo_oversized_image_only_post_keeps_small_original_and_a_decodable_copy(self):
        from io import BytesIO
        from PIL import Image
        root = Path(self.task['output_dir'])
        big = root/'photo'/'big.png'
        Image.frombytes('RGB',(512,512),os.urandom(512*512*3)).save(big)
        before = big.read_bytes()
        small = root/'photo'/'01.jpg'
        work = media.Work('作者', '微博', '两张图', (big, small))
        self.client.esmtp_features['size'] = '80000'
        with patch.object(media, 'resolve', return_value=work):
            store.capture(self.task)
            self.assertEqual(self.deliver_next()['state'], 'sent')
        self.client.sendmail.assert_called_once()
        raw = self.client.sendmail.call_args.args[2]
        self.assertLessEqual(len(raw),80000)
        a,b = list(BytesParser(policy=policy.default).parsebytes(raw).iter_attachments())
        with Image.open(BytesIO(a.get_payload(decode=True))) as im:
            im.verify()
        self.assertEqual(b.get_payload(decode=True),small.read_bytes())
        self.assertEqual(big.read_bytes(),before)

    def test_weibo_never_sends_a_partial_post_when_a_copy_fails_or_shutdown_interrupts_it(self):
        folder = Path(self.task['output_dir'])
        path = folder/'live'/'01.mov'
        path.write_bytes(b'x'*30000)
        self.client.esmtp_features['size'] = '10000'
        work = media.Work('作者', '微博', '正文', (path,))
        store.capture(self.task)
        with patch.object(media, 'resolve', return_value=work), \
                patch.object(mail_weibo, '_video_copy', side_effect=mail_weibo.PreparationStopped):
            self.assertEqual(self.deliver_next()['state'], 'queued')
        with patch.object(media, 'resolve', return_value=work), \
                patch.object(mail_weibo, '_video_copy', side_effect=ValueError):
            failed = self.deliver_next()
        self.assertEqual((failed['state'], failed['done']), ('failed', 0))
        self.assertIn('一封邮件', failed['reason'])
        self.client.sendmail.assert_not_called()
        self.assertFalse(list((Path(config.CACHE_DIR)/'mail-attachments').glob('job-*')))

    def test_weibo_resizes_only_after_an_explicit_size_refusal_and_keeps_the_audio_and_duration(self):
        from app import live_merge, live_recorder
        root = Path(self.task['output_dir'])
        movie, photo = root/'live'/'01.mov', root/'photo'/'01.jpg'
        subprocess.run([live_recorder.ffmpeg_exe(), '-nostdin', '-hide_banner', '-loglevel', 'error', '-y',
                        '-f', 'lavfi', '-i', 'testsrc2=size=320x240:rate=25', '-f', 'lavfi', '-i', 'sine=frequency=440',
                        '-t', '1.2', '-c:v', 'mjpeg', '-threads', '1', '-q:v', '2', '-c:a', 'pcm_s16le', str(movie)],
                       capture_output=True, check=True, timeout=30, creationflags=live_recorder.CREATE_HIDDEN)
        work = media.Work('作者', '微博', '有声 Live', (photo, movie))
        self.client.sendmail.side_effect = [smtplib.SMTPDataError(552, b'5.3.4 message too large'), {}]
        with patch.object(media, 'resolve', return_value=work):
            store.capture(self.task)
            self.assertEqual(self.deliver_next()['state'], 'queued')
            store.update(self.task['id'], due=0)
            receipt = self.deliver_next()
        self.assertEqual((receipt['state'], receipt['total'], receipt['done']), ('sent', 1, 1), receipt['reason'])
        first, accepted = [BytesParser(policy=policy.default).parsebytes(call.args[2])
                           for call in self.client.sendmail.call_args_list]
        self.assertEqual(first['Message-ID'], accepted['Message-ID'])
        self.assertEqual(list(first.iter_attachments())[1].get_payload(decode=True), movie.read_bytes())
        image, video = list(accepted.iter_attachments())
        self.assertEqual(image.get_payload(decode=True), photo.read_bytes())
        self.assertEqual(video.get_content_type(), 'video/mp4')
        copy = root/'verify.mp4'
        copy.write_bytes(video.get_payload(decode=True))
        original_duration, _ = live_merge.probe(movie)
        duration, ((codec, _), audio) = live_merge.probe(copy)
        self.assertEqual(codec, 'h264')
        self.assertEqual(audio[0], 'aac')
        self.assertAlmostEqual(duration, original_duration, delta=.08)

    def test_unclean_shutdown_and_full_byte_coverage_for_oversize_files(self):
        store.capture(self.task)
        job, _ = store.claim()
        store.update(job['id'], state='sending')
        store.initialize()
        self.assertEqual(store.public()['recent'][0]['state'], 'queued')
        path = Path(config.CACHE_DIR)/'large.jpg'
        original = os.urandom(1000000)
        path.write_bytes(original)
        groups, _, volumes = media.batches(media.Work('a','微博','b',(path,)), 500000, path.parent)
        self.assertEqual(volumes, {'large.jpg'})
        self.assertEqual(b''.join(p.read() for group in groups for p in group), original)

    def test_invalid_or_incomplete_marker_is_never_mailed(self):
        folder = Path(self.task['output_dir'])
        (folder/'photo'/'01.jpg').write_bytes(b'changed')
        with self.assertRaises(ValueError):
            media.resolve(self.task)
        marker = archive.read_manifest(folder)
        marker['files'][0] = {'path':'../other.jpg','size':2}
        (folder/'entry.json').write_text(json.dumps(marker), encoding='utf-8')
        with self.assertRaises((ValueError, HTTPException)):
            media.resolve(self.task)

    def test_scratches_are_released_and_long_post_text_is_preserved(self):
        work = media.resolve(self.task)
        work = media.Work(work.author, work.platform, '较长正文' * 1800, work.paths)
        with media.workspace() as scratch:
            groups, _, volumes = media.batches(work, store.LIMIT, scratch)
            msg = delivery.build_message(work, groups[0], volumes, {'id':'long','sample':0},
                                         'sender@qq.com','target@qq.com',1,1)
            attachment = next(p for p in msg.iter_attachments() if p.get_filename()=='作品正文.txt')
            self.assertEqual(attachment.get_payload(decode=True).decode(), work.text)
        self.assertFalse(Path(scratch).exists())
        root = Path(config.CACHE_DIR)/'mail-attachments'
        stale = root/'job-old'
        stale.mkdir()
        (stale/'.mail-work').touch()
        other = root/'job-unrelated'
        other.mkdir()
        media.release_interrupted()
        self.assertFalse(stale.exists())
        self.assertTrue(other.exists())
