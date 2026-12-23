"""One background worker for attachments, recording receipts and login alerts."""
import asyncio
from contextlib import closing
from email import policy
from email.message import EmailMessage
from email.utils import formatdate
import hashlib
import smtplib
import sqlite3
import ssl
import threading
import time

from fastapi import HTTPException

from . import config, mail_media, mail_store, mail_weibo

_wake = None
_worker = None
_enabled = False
_closing = threading.Event()
_pending_recordings = set()
_accounts = {}
_recovered_logins = set()
_recover = asyncio.Event()
_working = False


def busy():
    return _working or bool(_pending_recordings)


def _envelope(subject, job, sender, recipient, ordinal):
    message = EmailMessage(policy=policy.SMTP)
    message['Subject'] = subject
    message['From'], message['To'] = sender, recipient
    message['Date'] = formatdate(localtime=True)
    identity = hashlib.sha256(f"{job['id']}:{ordinal}".encode()).hexdigest()
    message['Message-ID'] = f'<{identity}@mediasquirrel.local>'
    return message


def build_message(work, attachments, volumes, job, sender, recipient, ordinal, total, *,
                  copies=False, include_payload=True):
    prefix = '测试作品' if job['sample'] else '下载完成'
    batch = f'（{ordinal}/{total}）' if total > 1 else ''
    message = _envelope(f'{prefix}{batch} · {work.author} · {work.title}', job, sender, recipient, ordinal)
    lines = [f'{work.author} · {work.platform}', '', work.text[:4000] or work.title]
    if len(work.text) > 4000:
        lines.append('完整正文见附件「作品正文.txt」。')
    if copies:
        lines += ['', '标有「邮件版」的附件已缩小，其他附件均为原件。完整原件保存在媒体库。']
    if total > 1:
        lines += ['', f'这条作品分为 {total} 封，这是第 {ordinal} 封。带有“分段”的 MP4 可按编号独立播放。']
    if volumes:
        lines += ['', '以下原文件超过单个附件容量，按编号发送完整字节。收齐后依次合并同名的 .001、.002 等分件，即可还原原文件。',
                  *sorted(volumes)]
    # The mail contains post text and media, not the archive's metadata/paths/logs.
    message.set_content('\n'.join(lines)[:30000])
    for part in attachments:
        main, sub = part.mime.split('/', 1)
        message.add_attachment(part.read() if include_payload else b'', maintype=main, subtype=sub, filename=part.name)
    return message


def open_smtp(p):
    client = smtplib.SMTP_SSL('smtp.qq.com', 465, timeout=35, local_hostname='mediasquirrel.local',
                              context=ssl.create_default_context())
    try:
        client.ehlo()
        client.login(p['sender'], mail_store.unseal(p['sealed']))
        return client
    except BaseException:
        client.close()
        raise


def failure(job, reason, *, retryable=False):
    attempts = job['attempts'] + 1
    retry = retryable and attempts < 6
    mail_store.update(job['id'], state='queued' if retry else 'failed',
                      reason=reason, attempts=attempts, due=time.time() + min(3600, 60 * 2 ** min(attempts - 1, 6)))


def _weibo_message(work, scratch, limit, job, sender, recipient):
    def message(parts, copies, include_payload):
        return build_message(work, parts, (), job, sender, recipient, 1, 1,
                             copies=copies, include_payload=include_payload)

    def wire_size(parts, copies):
        headers_and_body = message(parts, copies, False).as_bytes()
        return len(headers_and_body) + sum(mail_weibo.payload_size(p.size) for p in parts)

    originals = list(mail_media.originals(work, scratch))
    parts, copies = mail_weibo.fit_attachments(originals, limit, scratch, wire_size, _closing)
    return message(parts, copies, True)


def _messages(job, preferences, work, limit, single_weibo):
    sender, recipient = preferences['sender'], preferences['recipient']
    if job.get('login_platform'):
        name = mail_store.LOGIN_PLATFORMS[job['login_platform']]
        message = _envelope(f'Media Squirrel · {name}登录已失效', job, sender, recipient, 1)
        message.set_content(f'Media Squirrel 保存的{name}登录已失效，可能影响订阅扫描和下载。\n\n'
                            f'请在运行程序的电脑上打开「设置 → 平台账号」，重新登录{name}。\n'
                            '本次失效只提醒一次。恢复登录后，下一次失效会再次提醒。')
        yield 1, 1, message
        return
    if job.get('recording_body') is not None:
        message = _envelope('录播完成 · ' + job['caption'], job, sender, recipient, 1)
        message.set_content(job['recording_body'])
        yield 1, 1, message
        return
    with mail_media.workspace() as scratch:
        if single_weibo:
            mail_store.update(job['id'], total=1, wire_limit=limit)
            yield 1, 1, _weibo_message(work, scratch, limit, job, sender, recipient)
            return
        groups, fingerprint, volumes = mail_media.batches(work, limit, scratch)
        if job['done'] and (fingerprint != job['fingerprint'] or job['total'] != len(groups)):
            raise ValueError('已发送部分附件后，作品或分件发生了变化。请核对已收到的附件。')
        mail_store.update(job['id'], total=len(groups), wire_limit=limit, fingerprint=fingerprint)
        for ordinal in range(job['done'] + 1, len(groups) + 1):
            if _closing.is_set():
                mail_store.update(job['id'], state='queued', due=time.time())
                return
            yield ordinal, len(groups), build_message(work, groups[ordinal - 1], volumes, job, sender,
                                                      recipient, ordinal, len(groups))


def _wire_limit(client, single_weibo):
    value = client.esmtp_features.get('size', '').strip()
    advertised = int(value) if value.isdecimal() else 0
    if not advertised:
        return mail_store.LIMIT
    return advertised if single_weibo else min(mail_store.LIMIT, advertised)


def deliver(job, preferences):
    key, client, handed_off = job['id'], None, False
    accepted = None
    wire_bytes = 0
    try:
        work = None
        if not job.get('login_platform') and job.get('recording_body') is None:
            task = mail_media.task_by_id(job['task_id'])
            if not task:
                failure(job, '当前数据库中没有这条可投递的下载记录，请确认媒体盘已连接。', retryable=True)
                return
            work = mail_media.resolve(task)
            mail_store.update(key, caption=f'{work.author} · {work.title}')
        # A legacy multipart retry must finish with the exact same boundaries, even
        # when the first envelope needed explicit confirmation from the recipient.
        single_weibo = bool(work and work.platform == mail_media.PLATFORMS['weibo']
                            and not job['done'] and job['total'] <= 1)
        client = open_smtp(preferences)
        limit = _wire_limit(client, single_weibo)
        if job['wire_limit']:
            if limit < job['wire_limit'] and job['done']:
                raise ValueError('邮箱容量规则已改变，请先核对已收到的分件。')
            limit = min(limit, job['wire_limit'])
        with closing(_messages(job, preferences, work, limit, single_weibo)) as messages:
            for ordinal, total, message in messages:
                if _closing.is_set():
                    mail_store.update(key, state='queued', due=time.time())
                    return
                data = message.as_bytes()
                del message
                wire_bytes = len(data)
                if wire_bytes > limit:
                    raise ValueError('邮件编码后超出邮箱容量，尚未投递这一封。')
                if single_weibo:
                    # Encoding a large post can outlive the idle SMTP connection.
                    try:
                        ready = client.noop()[0] == 250
                    except (OSError, smtplib.SMTPServerDisconnected):
                        ready = False
                    if not ready:
                        client.close()
                        client = open_smtp(preferences)
                        new_limit = _wire_limit(client, True)
                        if wire_bytes > new_limit:
                            mail_store.update(key, wire_limit=new_limit)
                            failure(job, '邮箱单封容量已改变，稍后将重新准备附件。', retryable=True)
                            return
                platform = job.get('login_platform')
                if platform and (_accounts.get(platform) != 'expired' or platform in _recovered_logins):
                    # A login can complete while connecting to SMTP. Reconcile before sending.
                    mail_store.update(key, state='queued', due=time.time())
                    return
                mail_store.update(key, state='sending', reason='')
                handed_off = True
                refused = client.sendmail(preferences['sender'], [preferences['recipient']], data)
                if refused:
                    raise smtplib.SMTPRecipientsRefused(refused)
                del data
                handed_off = False
                accepted = (key, ordinal)
                try:
                    mail_store.update(key, state='sent' if ordinal == total else 'preparing', done=ordinal, attempts=0, reason='')
                except (OSError, sqlite3.Error):
                    # SMTP accepted the message. Only retry the local receipt, never this envelope.
                    return mail_store.defer_receipt(key, ordinal)
                job['attempts'] = 0
                if ordinal < total:
                    accepted = None
    except mail_weibo.PreparationStopped:
        mail_store.update(key, state='queued', due=time.time())
    except smtplib.SMTPAuthenticationError:
        failure(job, 'QQ 邮箱未接受授权码，请检查发件地址和 SMTP 服务，保存新授权码后重试。')
    except smtplib.SMTPRecipientsRefused as error:
        transient = all(400 <= value[0] < 500 for value in error.recipients.values())
        failure(job, 'QQ 邮箱未接受收件地址，请检查地址与收件容量。', retryable=transient)
    except smtplib.SMTPResponseException as error:
        detail = error.smtp_error.lower() if isinstance(error.smtp_error, bytes) else b''
        size_rejected = error.smtp_code in (550, 552, 554) and any(
            phrase in detail for phrase in (b'5.3.4', b'message too large', b'message size exceeds'))
        if handed_off and single_weibo and size_rejected:
            # The server explicitly declined DATA (or its declared size). A smaller
            # retry is safe here, unlike a disconnect before the final SMTP reply.
            mail_store.update(key, wire_limit=min(mail_store.LIMIT, wire_bytes * 3 // 4))
            failure(job, '邮件超过 QQ 邮箱的实际容量，重试时会按更小的容量准备同一条微博。', retryable=True)
        else:
            failure(job, f'QQ 邮箱拒绝了本次投递（SMTP {error.smtp_code}）。请检查发件限制与邮箱容量。',
                    retryable=400 <= error.smtp_code < 500)
    except (OSError, sqlite3.Error):
        if accepted:
            # A scratch-file cleanup error after SMTP success must not requeue the mail.
            return accepted
        if handed_off:
            mail_store.reschedule(key)
        else:
            reason = '暂时无法连接 QQ 邮箱，稍后会重新尝试。' if job.get('login_platform') else '暂时无法读取作品或连接 QQ 邮箱，稍后会重新尝试。'
            failure(job, reason, retryable=True)
    except HTTPException:
        failure(job, '作品文件暂不可读取，请确认媒体盘和作品位置。', retryable=True)
    except ValueError as error:
        # Only our actionable, controlled messages may reach the status UI.
        reason = str(error)
        if len(reason) > 160 or not reason or reason[0].isascii():
            reason = '作品清单或邮箱配置无法使用，请检查后重试。'
        failure(job, reason)
    except Exception:
        if handed_off:
            mail_store.reschedule(key)
        else:
            failure(job, '邮件投递未完成，请稍后重试。')
    finally:
        if client:
            try:
                client.close()
            except OSError:
                pass  # Closing a dead connection cannot invalidate a server receipt.


def notify():
    if _wake is not None:
        _wake.set()


def account_checked(platform, status):
    """Called on the owner loop. No credentials or browser data enter the queue."""
    if _worker is None or platform not in mail_store.LOGIN_PLATFORMS or _accounts.get(platform) == status:
        return
    _accounts[platform] = status
    if status == 'signed_in':
        _recovered_logins.add(platform)
    notify()


async def completed(task):
    if _worker is not None and mail_media.eligible(task):
        try:
            await asyncio.to_thread(mail_store.capture, task)
        except (OSError, sqlite3.Error):
            # The successful download is durable. Recover by task ID, never retry SMTP here.
            _recover.set()
        notify()


def recording_saved(identity):
    if _worker is not None and _enabled:
        _pending_recordings.add(identity)
        notify()


async def _open_queue(receipt=None):
    global _enabled
    await asyncio.to_thread(mail_store.initialize, receipt)
    _enabled = (await asyncio.to_thread(mail_store.public))['enabled']
    _recover.set()


async def _capture_pending():
    try:
        if _recover.is_set() and _enabled:
            _recover.clear()
            await asyncio.to_thread(mail_store.recover)
        while _pending_recordings:
            await asyncio.to_thread(mail_store.capture_recordings, _pending_recordings.pop())
    except (OSError, sqlite3.Error):
        # Existing receipts still work while the removable media drive is offline.
        _recover.set()


async def loop(ready):
    global _working
    receipt = None
    while not _closing.is_set():
        if config.MAINTENANCE_ACTIVE:
            await asyncio.sleep(.5)
            continue
        _working = True
        _wake.clear()
        try:
            if not ready or receipt:
                await _open_queue(receipt)
                receipt = None
                ready = True
            await _capture_pending()
            # Preserve recoveries even if the next outage starts while a large mail is sending.
            recovered = _recovered_logins.copy()
            _recovered_logins.clear()
            try:
                job, value = await asyncio.to_thread(mail_store.claim, _accounts.copy(), recovered)
            except (OSError, sqlite3.Error):
                _recovered_logins.update(recovered)
                raise
            if job:
                receipt = await asyncio.to_thread(deliver, job, value)
                continue
            timeout = value
        except (OSError, sqlite3.Error):
            # Repair the last local receipt before claiming another message.
            ready = False
            timeout = 60
        finally:
            _working = False
        if _recover.is_set() and _enabled:
            timeout = 60 if timeout is None else min(timeout, 60)
        if not _closing.is_set():
            try:
                await asyncio.wait_for(_wake.wait(), timeout)
            except asyncio.TimeoutError:
                pass


async def start():
    global _wake, _worker, _enabled
    try:
        await _open_queue()
        ready = True
    except (OSError, sqlite3.Error):
        _enabled = False
        ready = False
    try:
        await asyncio.to_thread(mail_media.release_interrupted)
    except (OSError, ValueError):
        pass  # An unavailable cache must not stop downloads or recording.
    _closing.clear()
    _wake = asyncio.Event()
    _worker = asyncio.create_task(loop(ready))


async def stop():
    global _worker, _wake
    _closing.set()
    notify()
    if _worker:
        await _worker
    _pending_recordings.clear()
    _accounts.clear()
    _recovered_logins.clear()
    _worker, _wake = None, None


async def save(sender, recipient, code, enabled, login_enabled=None):
    global _enabled
    result = await asyncio.to_thread(mail_store.save, sender, recipient, code, enabled, login_enabled)
    _enabled = result['enabled']
    notify()
    return result
