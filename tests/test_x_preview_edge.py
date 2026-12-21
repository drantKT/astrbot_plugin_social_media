"""Offline browser integration checks. No real X or QQ requests."""
import os

import pytest

from astrbot_plugin_social_media import x_preview


@pytest.mark.asyncio
@pytest.mark.skipif(os.environ.get("RUN_EDGE_TESTS") != "1", reason="requires local Edge")
async def test_x_preview_stages(tmp_path, monkeypatch):
    from playwright.async_api import async_playwright
    async def fixture(route):
        if route.request.resource_type != "document":
            await route.abort()
            return
        await route.fulfill(content_type="text/html; charset=utf-8", body=f"""
            <article style="width:500px;padding:15px;background:white;font:22px sans-serif">
              <a href="https://x.com/demo/status/{status}"><time>Today</time></a>
              <p>Sample post text</p>
            </article>{overlay}""")
    monkeypatch.setattr(x_preview, "_route", fixture)
    async with async_playwright() as engine:
        browser = await engine.chromium.launch(channel="msedge",chromium_sandbox=True)
        try:
            for index,(status,overlay,expected) in enumerate([
                ("123","","官方原帖"),
                ("123",'<div style="position:fixed;inset:0;background:white"></div>',"原帖HTML回放"),
                ("456","","本地预览"),
                ("123",'<div role="dialog">Login</div>',"本地预览"),
            ]):
                target = tmp_path / f"preview-{index}.png"
                result = await x_preview.render(browser, {"id_str":"123"}, "demo",
                                                "Sample post text", "", target)
                assert result == expected
                assert target.read_bytes().startswith(b"\x89PNG")
        finally:
            await browser.close()
