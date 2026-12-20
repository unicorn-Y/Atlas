"""Optional browser-response adapter for an explicitly authorized JSON Feed.

Not a login scraper: a dedicated ephemeral persistent-context directory never
opens a personal profile. An operator-provided public feed is the only remote
request. No remote JavaScript, cookies, tokens or arbitrary URLs are accepted.
"""
import importlib.util
import os
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from .base import BaseRadarSource, QuietSkip, define_source, public_url
from .rss_generic import parse_feed


@define_source("playwright")
class BrowserFeed(BaseRadarSource):
    async def collect(self):
        if not self.src.enabled:
            raise QuietSkip("disabled")
        if importlib.util.find_spec("playwright") is None:
            raise QuietSkip("missing_optional_dep")
        endpoint = os.getenv("ATLAS_RADAR_OWNED_JSON_FEED", "").strip()
        if not endpoint:
            raise QuietSkip("unconfigured")
        public_url(endpoint)
        # Playwright never receives the operator's browser profile, signed-in
        # page, or actual network access: only our synthetic navigation and one
        # exact authorized response are fulfilled. All other requests abort.
        from playwright.async_api import async_playwright

        body = await self.get(endpoint)
        origin = "https://" + urlsplit(endpoint).netloc
        page_url = origin + "/.well-known/atlas-radar-shell"
        if endpoint == page_url:
            raise QuietSkip("unconfigured")
        async with async_playwright() as pw:
            if not os.path.isfile(pw.chromium.executable_path):
                raise QuietSkip("missing_optional_dep")
            with TemporaryDirectory(prefix="radar-browser-") as profile:
                ctx = await pw.chromium.launch_persistent_context(profile, headless=True,
                          service_workers="block",accept_downloads=False,chromium_sandbox=True)
                try:
                    async def route(r):
                        if r.request.method == "GET" and r.request.url == page_url:
                            await r.fulfill(content_type="text/html",body="<!doctype html><title>Radar</title>")
                        elif r.request.method == "GET" and r.request.url == endpoint:
                            await r.fulfill(content_type="application/feed+json",body=body)
                        else:
                            await r.abort()
                    await ctx.route("**/*", route)
                    page = await ctx.new_page()
                    await page.goto(page_url, timeout=10000)
                    async with page.expect_response(lambda r: r.url == endpoint and r.request.resource_type == "fetch",
                                                    timeout=5000) as event:
                        await page.evaluate("url => fetch(url, {credentials:'omit'}).then(r => r.ok)", endpoint)
                    response = await event.value
                    return parse_feed(self, await response.body(), endpoint)
                finally:
                    await ctx.close()
