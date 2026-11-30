"""Synthetic images and response replay only; no accounts or platform traffic."""
import contextlib
from http.client import IncompleteRead
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image

import douyin_downloader as downloader
from app import archive, catalog, db, media_library
from app.douyin_content import (album_images, clean_play_url, content_id, image_source_urls,
                               is_album, video_source_urls)
from app.platform_errors import PlatformAccessError
from app.progress import parse_progress
from app.douyin_page import detail_from_scripts
from app.scanners.douyin import parse_page


def picture(kind='JPEG'):
    output = io.BytesIO()
    Image.new('RGB', (12, 9), 'green').save(output, format=kind)
    return output.getvalue()


class Response(io.BytesIO):
    def __init__(self, body, length=None):
        super().__init__(body)
        self.headers = {'Content-Length': str(len(body) if length is None else length)}


class DouyinAlbumTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.stack.enter_context(patch.dict(os.environ, {'MS_DOWNLOAD_RETRIES': '0', 'MS_PROGRESS': '1'}))
        self.output = self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(patch.object(downloader, '_ua', return_value='fixture'))

    def post(self, images=None):
        return {'aweme_id': '1234567', 'aweme_type': 68, 'author': {'nickname': 'Fixture'},
                'desc': '正文 😀 #旅行#', 'create_time': 1791518400,
                'images': images if images is not None else [
                    {'url_list': ['https://media.invalid/bad', 'https://media.invalid/photo.webp']},
                    {'url_list': ['https://media.invalid/next.jpg']}]}

    def test_album_order_real_extensions_fallback_manifest_and_progress(self):
        bodies = {'/bad': b'<html>blocked</html>', '/photo.webp': picture('JPEG'), '/next.jpg': picture('PNG')}
        visited = []
        def response(request, **kwargs):
            visited.append(request.full_url)
            return Response(bodies['/' + request.full_url.rsplit('/', 1)[-1]])
        with patch.object(downloader.urllib.request, 'urlopen', side_effect=response):
            folder = Path(downloader.save_content(self.post(), str(self.root)))
        self.assertEqual(visited, ['https://media.invalid/bad', 'https://media.invalid/photo.webp', 'https://media.invalid/next.jpg'])
        self.assertEqual(sorted(path.name for path in (folder / 'photo').iterdir()), ['img0001.jpg', 'img0002.png'])
        self.assertEqual(archive.entry_status(folder, verify_files=True), 'complete')
        marker = archive.read_manifest(folder)
        self.assertEqual(marker['source_url'], 'https://www.douyin.com/note/1234567')
        self.assertEqual({value['path'] for value in marker['files']}, {'context.md', 'photo/img0001.jpg', 'photo/img0002.png'})
        text = (folder / 'context.md').read_text(encoding='utf-8')
        self.assertIn('正文 😀 #旅行#', text)
        events = [json.loads(line.split('__MS_PROGRESS__', 1)[1]) for line in self.output.getvalue().splitlines() if line.startswith('__MS_PROGRESS__')]
        self.assertTrue(events)
        self.assertEqual(max(value['completed'] for value in events), 2)
        self.assertTrue(all(value['total'] == 2 for value in events))
        self.assertTrue(all(value['author'] == 'Fixture' for value in events))
        counts = [value['media']['photo']['completed'] for value in events]
        self.assertEqual(sorted(set(counts)), [0, 1, 2])
        self.assertEqual(counts, sorted(counts))
        with patch.object(downloader.urllib.request, 'urlopen', side_effect=AssertionError('completed archive fetched again')):
            self.assertEqual(downloader.save_content(self.post(), str(self.root)), str(folder))
        last = [event for line in self.output.getvalue().splitlines() if (event := parse_progress(line))][-1]
        self.assertTrue(last['reused'])
        self.assertNotIn('media', last)

    def test_failure_stays_partial_retry_same_identity_and_format_replacement(self):
        post = self.post([{'url_list': ['https://media.invalid/one']}, {'url_list': ['https://media.invalid/two']}])
        with patch.object(downloader.urllib.request, 'urlopen', side_effect=[Response(picture()), OSError('offline')]):
            with self.assertRaises(RuntimeError):
                downloader.save_content(post, str(self.root))
        folder = next((self.root / 'Fixture').iterdir())
        identity = archive.read_manifest(folder)['entry_id']
        self.assertEqual(archive.entry_status(folder), 'partial')
        self.assertTrue((folder / 'context.md').exists())
        self.assertEqual(len(list(folder.rglob('*.part'))), 0)
        with patch.object(downloader.urllib.request, 'urlopen', side_effect=[Response(picture('PNG')), Response(picture('WEBP'))]):
            result = downloader.save_content(post, str(self.root))
        self.assertEqual(Path(result), folder)
        self.assertEqual(archive.read_manifest(folder)['entry_id'], identity)
        self.assertEqual(sorted(path.name for path in (folder / 'photo').iterdir()), ['img0001.png', 'img0002.webp'])
        self.assertEqual(archive.entry_status(folder, verify_files=True), 'complete')

    def test_live_album_repairs_poster_only_entry_and_preserves_mixed_slide_order(self):
        import imageio_ffmpeg
        sample = self.root / 'sample.mp4'
        subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-v', 'error', '-f', 'lavfi', '-i',
                        'testsrc2=size=32x24:rate=8', '-t', '1', '-c:v', 'libx264', '-threads', '1',
                        str(sample)], check=True, timeout=20)
        single_frame = self.root / 'single-frame.mp4'
        subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-v', 'error', '-i', str(sample),
                        '-frames:v', '1', '-c', 'copy', str(single_frame)], check=True, timeout=20)
        still = {'url_list': ['https://media.invalid/poster']}
        post = self.post([still, still, still])
        with patch.object(downloader.urllib.request, 'urlopen', side_effect=lambda *a, **kw: Response(picture('WEBP'))):
            folder = Path(downloader.save_content(post, str(self.root)))
        previous = archive.read_manifest(folder)
        database = self.root / 'catalog.db'
        db.migrate(database)
        root = catalog.register_root(str(self.root), database=database)
        relative = folder.relative_to(self.root).as_posix()
        catalog.scan_entry(root['id'], relative, database=database)
        card = catalog.find_entry(root['id'], relative, database=database)

        # Streamed web data and the detail API use different shapes for a slide's own video.
        post['images'] = [dict(still, livePhotoType=1, video={'playAddr': [{'src':'https://media.invalid/bad'},
                          {'src':'https://media.invalid/motion'}]}), still,
                          dict(still, video={'play_addr': {'url_list':['https://media.invalid/motion']}})]
        post['video'] = {'play_addr': {'url_list':['https://media.invalid/album-audio']}}
        normalized = detail_from_scripts([json.dumps(post)], post['aweme_id'])
        bodies = {'poster':picture('WEBP'), 'bad':single_frame.read_bytes(), 'motion':sample.read_bytes()}
        start = self.output.tell()
        with patch.object(downloader.urllib.request, 'urlopen',
                          side_effect=lambda req, **kw: Response(bodies[req.full_url.rsplit('/',1)[1]])):
            self.assertEqual(downloader.save_content(normalized, str(self.root)), str(folder))
        progress = [event for line in self.output.getvalue()[start:].splitlines() if (event := parse_progress(line))]
        self.assertEqual(progress[-1]['media'], {'photo': {'completed': 1, 'total': 1},
                                                'live': {'completed': 2, 'total': 2}})
        first_motion = next(event for event in progress if '动态视频' in event['label'])
        self.assertEqual(first_motion['media']['live']['completed'], 0)
        order = ['live/live0001.mp4', 'photo/img0002.webp', 'live/live0003.mp4']
        marker = archive.read_manifest(folder)
        self.assertEqual((marker['entry_id'], marker['media_order']), (previous['entry_id'], order))
        self.assertEqual((folder / order[0]).read_bytes(), sample.read_bytes())
        self.assertEqual(archive.entry_status(folder, verify_files=True), 'complete')
        self.assertEqual({f['path'] for f in marker['files']},
                         set(order) | {'context.md','live/live0001.webp','live/live0003.webp'})
        catalog.scan_entry(root['id'], relative, database=database)
        detail = catalog.get_entry(card['id'], database=database)
        self.assertEqual([item['rel'] for item in detail['gallery']], order)
        self.assertEqual(detail['live_map'], {'live/live0001.webp':order[0], 'live/live0003.webp':order[2]})
        self.assertEqual((detail['photo_count'], detail['live_count']), (1, 2))
        with patch.object(media_library, '_pick_best_cover', return_value=('live/live0001.webp', None, 'live')):
            legacy = media_library._scan_entry(str(folder))
        self.assertEqual([item['rel'] for item in legacy['gallery']], order)
        with patch.object(downloader, '_transfer', side_effect=AssertionError('complete pair fetched again')):
            downloader.save_content(normalized, str(self.root))
            downloader.save_content(self.post([still, still, still]), str(self.root))
        self.assertEqual(archive.read_manifest(folder)['attempt'], marker['attempt'])

    def test_declared_live_without_a_working_clip_never_completes_as_a_still(self):
        still = {'url_list':['https://media.invalid/poster'], 'live_photo_type':1}
        with patch.object(downloader.urllib.request, 'urlopen') as fetch:
            with self.assertRaisesRegex(ValueError, '动态视频地址'):
                downloader.save_content(self.post([still]), str(self.root))
            fetch.assert_not_called()
        folder = next((self.root / 'Fixture').iterdir())
        self.assertEqual(archive.entry_status(folder), 'partial')
        still['video'] = {'play_addr': {'url_list':['https://media.invalid/error']}}
        with patch.object(downloader.urllib.request, 'urlopen', side_effect=[Response(picture()),Response(b'<html>error</html>')]):
            with self.assertRaisesRegex(RuntimeError, '未完成'):
                downloader.save_content(self.post([still]), str(self.root))
        self.assertEqual(archive.entry_status(folder), 'partial')
        self.assertFalse(list(folder.rglob('*.mp4')) or list(folder.rglob('*.part')))

    def test_daily_album_preserves_images_text_and_story_type(self):
        post = self.post([{'url_list': ['https://media.invalid/daily-image']}])
        post.update(is_25_story=1)
        post['author']['uid'] = '456'
        normalized = detail_from_scripts([json.dumps({'aweme_detail': post})], post['aweme_id'])
        self.assertTrue(normalized['is_story'])
        with patch.object(downloader.urllib.request, 'urlopen', return_value=Response(picture('PNG'))):
            folder = Path(downloader.save_content(normalized, str(self.root)))
        self.assertEqual(archive.entry_status(folder, verify_files=True), 'complete')
        marker = archive.read_manifest(folder)
        self.assertEqual(marker['source_url'], 'https://www.douyin.com/note/1234567')
        self.assertEqual({item['path'] for item in marker['files']}, {'context.md', 'photo/img0001.png'})
        context = (folder / 'context.md').read_text(encoding='utf-8')
        self.assertIn('- **内容类型**: 日常图集', context)
        self.assertIn('正文 😀 #旅行#', context)

    def test_missing_image_or_empty_list_is_not_silently_completed(self):
        for images in ([], [{'url_list': []}], [{'url_list': ['https://media.invalid/a']}, {}]):
            with self.subTest(images=images), patch.object(downloader.urllib.request, 'urlopen') as request:
                with self.assertRaises(ValueError):
                    downloader.save_content(self.post(images), str(self.root))
                request.assert_not_called()
                folder = next((self.root / 'Fixture').iterdir())
                self.assertEqual(archive.entry_status(folder), 'partial')

    def test_truncated_transfer_or_invalid_pixels_never_publish_image(self):
        for body, length in ((picture(), 10000), (picture()[:-20], None), (b'<html>no image</html>', None)):
            with patch.object(downloader.urllib.request, 'urlopen', return_value=Response(body, length)):
                with self.assertRaises(RuntimeError):
                    downloader.download_image(['https://media.invalid/one'], self.root / 'image')
            self.assertEqual(list(self.root.iterdir()), [])

    def test_interrupted_chunked_response_uses_next_candidate(self):
        with patch.object(downloader.urllib.request, 'urlopen', side_effect=[IncompleteRead(b'partial', 40), Response(picture('PNG'))]):
            result = downloader.download_image(['https://media.invalid/broken', 'https://media.invalid/good'], self.root / 'image')
        self.assertEqual(result.name, 'image.png')
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ['image.png'])

    def test_original_is_saved_before_watermarked_source_without_changing_pixels(self):
        clean = picture('PNG')
        post = self.post([{'url_list': ['https://media.invalid/clean'],
                           'download_url_list': ['https://media.invalid/watermarked']}])
        with patch.object(downloader.urllib.request, 'urlopen', return_value=Response(clean)) as request:
            folder = Path(downloader.save_content(post, str(self.root)))
        request.assert_called_once()
        self.assertEqual(request.call_args.args[0].full_url, 'https://media.invalid/clean')
        self.assertEqual((folder / 'photo/img0001.png').read_bytes(), clean)
        self.assertNotIn('可能含水印', self.output.getvalue())

    def test_invalid_clean_source_falls_back_with_warning_and_one_completed_file(self):
        post = self.post([{'url_list': ['https://media.invalid/clean'],
                           'download_url_list': ['https://media.invalid/watermarked']}])
        with patch.object(downloader.urllib.request, 'urlopen', side_effect=[Response(b'<html>expired</html>'), Response(picture())]):
            folder = Path(downloader.save_content(post, str(self.root)))
        self.assertEqual(archive.entry_status(folder, verify_files=True), 'complete')
        self.assertEqual(list(folder.rglob('*.part')), [])
        self.assertIn('可能含水印', self.output.getvalue())
        events = [json.loads(line.split('__MS_PROGRESS__', 1)[1]) for line in self.output.getvalue().splitlines() if line.startswith('__MS_PROGRESS__')]
        self.assertEqual(max(event['completed'] for event in events), 1)

    def test_video_error_page_does_not_replace_existing_file_or_complete_progress(self):
        destination = self.root / 'video.mp4'
        destination.write_bytes(b'previous archive')
        progress = MagicMock()
        with patch.object(downloader.urllib.request, 'urlopen', return_value=Response(b'<html>expired</html>')):
            with self.assertRaises(ValueError):
                downloader.download('https://media.invalid/play', str(destination), progress)
        self.assertEqual(destination.read_bytes(), b'previous archive')
        self.assertEqual(list(self.root.glob('*.part')), [])
        progress.finish_file.assert_not_called()

    def test_images_without_type_are_album_and_topic_scanner_keeps_note_url(self):
        post = self.post()
        post.pop('aweme_type')
        post.update(is_top=True, text_extra=[{'hashtag_name': '旅行'}])
        self.assertTrue(is_album(post))
        rows, more = parse_page({'status_code': 0, 'aweme_list': [post], 'has_more': 0})
        self.assertFalse(more)
        self.assertTrue(rows[0]['pinned'])
        self.assertTrue(rows[0]['content_complete'])
        self.assertIn('旅行', rows[0]['hashtags'])
        self.assertEqual(rows[0]['params']['input'], 'https://www.douyin.com/note/1234567')
        self.assertEqual(len(album_images(post)), 2)


class DouyinLinkTests(unittest.TestCase):
    def test_playback_cleanup_preserves_signature_encoding_and_cdn_urls(self):
        source = 'https://www.douyin.com/aweme/v1/playwm/?video_id=abc&sign=a%2Fb%2Bc&watermark=1&logo_name=demo&ratio=720p'
        clean = 'https://www.douyin.com/aweme/v1/play/?video_id=abc&sign=a%2Fb%2Bc&watermark=0&ratio=720p'
        self.assertEqual(clean_play_url(source), clean)
        for url in ('https://media.invalid/aweme/v1/playwm/?logo_name=demo',
                    'https://douyin.com.evil.invalid/aweme/v1/playwm/',
                    'https://v26-web.douyinvod.com/video/playwm/?watermark=1&sign=a%2Fb'):
            self.assertEqual(clean_play_url(url), url)

    def test_larger_watermarked_download_stays_after_playback(self):
        video = {'play_addr': {'url_list': ['https://media.invalid/play'], 'data_size': 100},
                 'download_addr': {'url_list': ['https://media.invalid/download'], 'data_size': 999}}
        preferred, fallback = video_source_urls(video)
        self.assertEqual(preferred, ['https://media.invalid/play'])
        self.assertEqual(fallback, ['https://media.invalid/download'])

    def test_watermark_template_and_camel_case_fields_keep_all_slots_and_fallbacks(self):
        marked = 'https://p3.douyinpic.com/id~tplv-dy-water-v2:label.webp?signature=test'
        image = {'urlList': [marked, 'https://media.invalid/clean'],
                 'originImage': {'urlList': ['https://media.invalid/original']},
                 'downloadUrlList': ['https://media.invalid/download', marked]}
        preferred, fallback = image_source_urls(image)
        self.assertEqual(preferred, ['https://media.invalid/original', 'https://media.invalid/clean'])
        self.assertEqual(fallback, [marked, 'https://media.invalid/download'])
        self.assertEqual(album_images({'images': [image]}), [preferred + fallback])
        with self.assertRaises(ValueError):
            album_images({'images': [image, None]})

    def test_note_video_and_modal_links_are_canonical_without_network(self):
        self.assertEqual(downloader.extract_douyin_url(r'分享 https\://v.douyin.com/example/'), 'https://v.douyin.com/example/')
        for url, expected in (('https://www.douyin.com/note/123?x=1', 'note/123'),
                              ('https://www.douyin.com/slides/123', 'note/123'),
                              ('https://www.douyin.com/video/234', 'video/234'),
                              ('https://www.douyin.com/?modal_id=345', 'video/345'),
                              ('https://www.iesdouyin.com/share/video/456/', 'video/456')):
            with patch.object(downloader.requests, 'get', side_effect=AssertionError('unneeded network')):
                self.assertEqual(downloader.resolve_to_video_url('分享 ' + url), 'https://www.douyin.com/' + expected)
        for url in ('https://douyin.com.evil.invalid/note/123', 'https://evil.invalid/?douyin.com/video/123', 'file:///note/123'):
            self.assertIsNone(content_id(url))
            with self.assertRaises(ValueError):
                downloader.resolve_to_video_url(url)

    def test_short_redirect_retains_note_and_rejects_unrelated_location(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code = 302
        response.headers = {'Location': 'https://www.douyin.com/slides/123'}
        with patch.object(downloader.requests, 'get', return_value=response) as request, patch.object(downloader, '_ua', return_value='fixture'):
            self.assertEqual(downloader.resolve_to_video_url('https://v.douyin.com/abc/'), 'https://www.douyin.com/note/123')
            self.assertFalse(request.call_args.kwargs['allow_redirects'])
            response.headers = {'Location': 'http://127.0.0.1/note/123'}
            with self.assertRaises(ValueError):
                downloader.resolve_to_video_url('https://v.douyin.com/abc/')
            self.assertEqual(request.call_count, 2)


class DouyinFetchTests(unittest.TestCase):
    def test_detail_arriving_after_six_seconds_is_captured_in_same_session(self):
        clock = [0.0]
        detail = {'aweme_id': '123', 'video': {'play_addr': {'url_list': ['https://media.invalid/video']}}}
        class DelayedHunter:
            def attach(self, page):
                return self
            @property
            def results(self):
                return [] if clock[0] < 8 else [{'status': 200, 'body': json.dumps({'status_code': 0, 'aweme_detail': detail})}]
        browser, context = MagicMock(), MagicMock()
        page = context.new_page.return_value
        page.goto.return_value.status = 200
        page.locator.return_value.evaluate_all.return_value = []
        page.wait_for_timeout.side_effect = lambda ms: clock.__setitem__(0, clock[0] + ms / 1000)
        with patch.object(downloader, 'sync_playwright'), patch.object(downloader, 'launch_chrome', return_value=browser), \
                patch.object(downloader, 'stealth_context', return_value=context), patch.object(downloader, '_attach_dy_cookies'), \
                patch.object(downloader, 'XHRHunter', return_value=DelayedHunter()), \
                patch.object(downloader.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.dict(os.environ, {'MS_DOWNLOAD_TIMEOUT': '120'}):
            self.assertEqual(downloader._fetch_aweme_detail_once('https://www.douyin.com/video/123'), detail)
        self.assertGreaterEqual(clock[0], 8)
        self.assertLess(clock[0], 9)
        browser.close.assert_called_once()

    def test_streamed_note_detail_normalizes_images_without_account_fields(self):
        post = {'awemeId': '1234567', 'awemeType': 68, 'authorInfo': {'nickname': 'Fixture', 'secUid': 'fixture-author'},
                'desc': '图集 😀', 'createTime': 1791518400, 'authenticationToken': 'not-a-real-secret',
                'images': [{'urlList': ['https://media.invalid/preview'], 'downloadUrlList': ['https://media.invalid/original']}]}
        frame = ['$', '$L9', None, {'awemeId': '1234567', 'aweme': {'detail': post}, 'accountInfo': {'private': 'excluded'}}]
        script = 'self.__pace_f.push(' + json.dumps([1, '7:' + json.dumps(frame)]) + ')'
        detail = detail_from_scripts([script], '1234567')
        self.assertEqual(detail['images'][0]['url_list'], ['https://media.invalid/preview'])
        self.assertEqual(detail['images'][0]['download_url_list'], ['https://media.invalid/original'])
        self.assertEqual(detail['author']['sec_uid'], 'fixture-author')
        self.assertNotIn('authenticationToken', detail)
        self.assertNotIn('accountInfo', detail)
        self.assertIsNone(detail_from_scripts([script], '7654321'))
        self.assertIsNone(detail_from_scripts([script + '; runAnything()'], '1234567'))
        post['pcNeedLogin'] = True
        with self.assertRaises(PlatformAccessError) as raised:
            detail_from_scripts([json.dumps(post)], '1234567')
        self.assertEqual(raised.exception.reason, 'login_required')

    def test_page_parser_bounds_and_incomplete_image_slots(self):
        with self.assertRaises(PlatformAccessError):
            detail_from_scripts([' ' * (8 * 1024 * 1024 + 1)], '1234567')
        post = {'awemeId': '1234567', 'awemeType': 68, 'authorInfo': {'nickname': 'Fixture'},
                'desc': 'fixture', 'images': [{}, None]}
        detail = detail_from_scripts([json.dumps(post)], '1234567')
        self.assertEqual(len(detail['images']), 2)
        with self.assertRaises(ValueError):
            album_images(detail)

    def test_matching_response_returns_before_wait_and_closes_browser(self):
        detail = {'aweme_id': '123', 'images': [{'url_list': ['https://media.invalid/a']}]}
        hunter = MagicMock()
        hunter.attach.return_value = hunter
        hunter.results = [{'status': 200, 'body': json.dumps({'status_code': 0, 'aweme_detail': detail})}]
        browser, context = MagicMock(), MagicMock()
        page = context.new_page.return_value
        page.goto.return_value.status = 200
        with patch.object(downloader, 'sync_playwright'), patch.object(downloader, 'launch_chrome', return_value=browser), \
                patch.object(downloader, 'stealth_context', return_value=context), patch.object(downloader, '_attach_dy_cookies'), \
                patch.object(downloader, 'XHRHunter', return_value=hunter):
            self.assertEqual(downloader._fetch_aweme_detail_once('https://www.douyin.com/note/123'), detail)
        page.wait_for_timeout.assert_not_called()
        browser.close.assert_called_once()

    def test_access_failure_and_empty_response_are_never_retried(self):
        for reason in ('login_required', 'risk_control', 'rate_limited', 'invalid_response', 'platform_error'):
            with patch.dict(os.environ, {'MS_DOUYIN_DETAIL_CHANNEL': 'browser', 'MS_DOWNLOAD_RETRIES': '3'}), \
                    patch.object(downloader, '_fetch_aweme_detail_once', side_effect=PlatformAccessError('stopped', reason)) as fetch:
                with self.assertRaises(PlatformAccessError):
                    downloader.fetch_aweme_detail('https://www.douyin.com/video/123')
                fetch.assert_called_once()

    def test_adapter_fallback_only_for_local_unavailability(self):
        for reason, fallback in (('unavailable', True), ('unsupported', True), ('risk_control', False), ('timeout', False), ('invalid_response', False)):
            with patch.dict(os.environ, {'MS_DOUYIN_DETAIL_CHANNEL': 'catbus'}), \
                    patch('app.douyin_detail_adapter.fetch_detail', side_effect=PlatformAccessError('fixture', reason)), \
                    patch.object(downloader, '_fetch_aweme_detail_once', return_value={'aweme_id': '123'}) as browser, \
                    contextlib.redirect_stdout(io.StringIO()):
                if fallback:
                    self.assertEqual(downloader.fetch_aweme_detail('https://www.douyin.com/video/123')['aweme_id'], '123')
                    browser.assert_called_once()
                else:
                    with self.assertRaises(PlatformAccessError):
                        downloader.fetch_aweme_detail('https://www.douyin.com/video/123')
                    browser.assert_not_called()


if __name__ == '__main__':
    unittest.main()
