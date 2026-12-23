"""User-opened Weibo profiles use temporary windows, never the default browser profile."""
import asyncio
from contextlib import suppress

from . import weibo_auth
from .weibo_client import DESKTOP_UA, MOBILE_UA, checked_uid, check_access_status


class ProfileUnavailable(ValueError):
    pass


def _profile(uid):
    try:
        uid = checked_uid(uid)
    except ValueError:
        raise ProfileUnavailable('微博博主 ID 无效，请检查订阅。') from None
    cookies = weibo_auth.load_cookies()
    # A login saved on the mobile site need not include the desktop session.
    domains = {c['domain'].lower() for c in cookies if c['name'] == 'SUB'}
    options = dict(storage_state={'cookies': cookies, 'origins': []}, locale='zh-CN')
    if domains & {'weibo.com', '.weibo.com'}:
        return f'https://weibo.com/u/{uid}', dict(options, user_agent=DESKTOP_UA, no_viewport=True)
    if domains & {'m.weibo.cn', '.m.weibo.cn', '.weibo.cn'}:
        return f'https://m.weibo.cn/u/{uid}', dict(
            options, user_agent=MOBILE_UA, viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True)
    raise ProfileUnavailable('请先在设置中登录微博，或按住 Ctrl 点击，用当前浏览器打开。')


class ProfileWindows:
    """Share the browser process while windows are open, isolating every session."""

    def __init__(self):
        self._lock = asyncio.Lock()
        self._driver = self._browser = None

    def busy(self):
        return self._lock.locked() or self._browser is not None

    async def _close(self):
        browser, driver = self._browser, self._driver
        self._browser = self._driver = None
        if browser and browser.is_connected():
            with suppress(Exception):
                await browser.close()
        if driver:
            with suppress(Exception):
                await driver.stop()

    async def stop(self):
        async with self._lock:
            await self._close()

    async def _disconnected(self, browser):
        async with self._lock:
            if self._browser is browser:
                await self._close()

    async def _page_closed(self, page):
        async with self._lock:
            context = page.context
            if self._browser is not context.browser or context.pages:
                return
            with suppress(Exception):
                await context.close()
            if not self._browser.contexts:
                await self._close()

    def _watch(self, page):
        page.once('close', self._page_closed)

    async def open(self, uid):
        from playwright.async_api import async_playwright
        async with self._lock:
            url, options = _profile(uid)
            context = None
            try:
                if not self._browser or not self._browser.is_connected():
                    await self._close()
                    self._driver = await async_playwright().start()
                    self._browser = await self._driver.chromium.launch(headless=False, timeout=10000)
                    self._browser.once('disconnected', self._disconnected)
                context = await self._browser.new_context(**options)
                context.on('page', self._watch)
                page = await context.new_page()
                response = await page.goto(url, wait_until='commit', timeout=15000)
                if response:
                    check_access_status(response.status, '博主主页')
            except BaseException:
                if context:
                    with suppress(Exception):
                        await context.close()
                if not self._browser or not self._browser.contexts:
                    await self._close()
                raise


windows = ProfileWindows()
