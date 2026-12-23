"""Login windows require an explicit POST; status is local and credential-free."""
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
from app.main import app
from app import weibo_homepage


class WeiboLoginApiTests(unittest.TestCase):
    def setUp(self):
        # No context manager: avoid the production database/scheduler lifespan.
        self.client = TestClient(app, base_url="http://127.0.0.1:8642")
        self.addCleanup(self.client.close)

    def test_status_does_not_open_window_and_post_is_explicit(self):
        with patch("app.weibo_auth.auth_status", return_value={"logged_in": False, "cookie_count": 0}), \
                patch("app.weibo_auth.login_async", new_callable=AsyncMock, return_value={"ok": True, "logged_in": True}) as login:
            response = self.client.get("/api/subs/weibo-auth")
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.json()["logged_in"])
            login.assert_not_awaited()
            response = self.client.post("/api/subs/login-weibo", json={})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json()["ok"])
            login.assert_awaited_once()

    def test_cross_origin_cannot_open_login_window(self):
        with patch("app.weibo_auth.login_async", new_callable=AsyncMock) as login:
            response = self.client.post("/api/subs/login-weibo", json={}, headers={"Origin": "https://unrelated.invalid"})
            self.assertEqual(response.status_code, 403)
            login.assert_not_awaited()

    def test_login_failure_is_actionable_and_redacted(self):
        with patch("app.weibo_auth.login_async", new_callable=AsyncMock, side_effect=RuntimeError("微博操作超时 token=fixture-secret")):
            response = self.client.post("/api/subs/login-weibo", json={})
            self.assertEqual(response.status_code, 502)
            self.assertIn("微博操作超时", response.json()["detail"])
            self.assertNotIn("fixture-secret", response.text)

    def test_profile_opens_only_saved_weibo_subscriptions_on_local_post(self):
        path = '/api/subs/23/open-weibo'
        with patch('app.watcher.get_sub') as get, patch.object(weibo_homepage.windows, 'open') as show:
            self.client.get(path)
            self.assertEqual(self.client.post(path, headers={'Origin': 'https://unrelated.invalid'}).status_code, 403)
            for missing in (None, {'platform': 'douyin'}):
                get.return_value = missing
                self.assertEqual(self.client.post(path).status_code, 404)
            show.assert_not_awaited()
            get.return_value = {'platform': 'weibo', 'blogger_id': '123', 'homepage': 'https://unrelated.invalid'}
            with patch('app.account_status.snapshot', return_value={'items': {'weibo': {'status': 'expired'}}}):
                self.assertEqual(self.client.post(path).status_code, 409)
                show.assert_not_awaited()
            result = self.client.post(path, json={'url': 'https://unrelated.invalid'})
            self.assertEqual(result.json(), {'ok': True})
            show.assert_awaited_once_with('123')
            show.side_effect = RuntimeError('browser log with private data')
            result = self.client.post(path)
            self.assertEqual(result.status_code, 502)
            self.assertNotIn('private data', result.text)

    def test_profile_uses_only_the_platform_origin_with_a_saved_session(self):
        cookie = {'name': 'SUB', 'domain': '.weibo.cn', 'value': 'test'}
        with patch('app.weibo_auth.load_cookies', return_value=[]) as load:
            with self.assertRaises(weibo_homepage.ProfileUnavailable):
                weibo_homepage._profile('123')
            load.return_value = [cookie]
            self.assertEqual(weibo_homepage._profile('123')[0], 'https://m.weibo.cn/u/123')
            load.return_value.append({**cookie, 'domain': '.weibo.com'})
            url, options = weibo_homepage._profile('123')
            self.assertEqual(url, 'https://weibo.com/u/123')
            self.assertEqual(options['storage_state']['cookies'], load.return_value)
            for value in ('123/redirect', 'https://unrelated.invalid', '1?link', ''):
                with self.assertRaises(weibo_homepage.ProfileUnavailable):
                    weibo_homepage._profile(value)


class WeiboProfileWindowTests(unittest.IsolatedAsyncioTestCase):
    async def test_delayed_cleanup_keeps_other_windows_and_releases_driver_after_last_tab(self):
        windows = weibo_homepage.ProfileWindows()
        browser, driver = MagicMock(), MagicMock()
        browser.close, driver.stop = AsyncMock(), AsyncMock()
        windows._browser, windows._driver = browser, driver
        page = MagicMock()
        context = page.context
        context.browser = browser
        browser.contexts = [context]
        context.close = AsyncMock(side_effect=browser.contexts.clear)
        context.pages = [MagicMock()]
        await windows._page_closed(page)
        context.close.assert_not_called()
        self.assertTrue(windows.busy())
        context.pages = []
        await windows._page_closed(page)
        await windows._disconnected(browser)
        await windows.stop()
        browser.close.assert_awaited_once()
        driver.stop.assert_awaited_once()
        self.assertFalse(windows.busy())

    async def test_navigation_failure_closes_temporary_browser_and_can_retry(self):
        windows = weibo_homepage.ProfileWindows()
        with patch('playwright.async_api.async_playwright') as start, \
                patch.object(weibo_homepage, '_profile', return_value=('https://weibo.com/u/123', {})):
            driver = MagicMock(stop=AsyncMock())
            start.return_value.start = AsyncMock(return_value=driver)
            browser = MagicMock(contexts=[], close=AsyncMock())
            driver.chromium.launch = AsyncMock(return_value=browser)
            context = MagicMock(close=AsyncMock())
            browser.new_context = AsyncMock(return_value=context)
            page = MagicMock(goto=AsyncMock(side_effect=TimeoutError))
            context.new_page = AsyncMock(return_value=page)
            with self.assertRaises(TimeoutError):
                await windows.open('123')
            context.close.assert_awaited_once()
            browser.close.assert_awaited_once()
            driver.stop.assert_awaited_once()
            self.assertFalse(windows.busy())
