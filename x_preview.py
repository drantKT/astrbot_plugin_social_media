"""Capture a single public X post in an ephemeral browser. Never use a QQ user's profile."""
import asyncio
import base64
import re
from html import escape

from .network import host_for


def image_src(url):
    if isinstance(url, str) and url.startswith("https://") and host_for(url) == "pbs.twimg.com":
        return escape(url, quote=True)
    return ""


def preview_html(post, handle, body, note, local_cover=None):
    user = post.get("user") or {}
    name = str(user.get("name") or handle)[:80]
    avatar = image_src(user.get("profile_image_url_https") or user.get("avatar_url"))
    media = (post.get("mediaDetails") or [])[:4]
    cover = image_src(media[0].get("media_url_https")) if media else ""
    if local_cover:
        cover = "data:image/jpeg;base64," + base64.b64encode(local_cover).decode("ascii")
    badge = "▶" if media and media[0].get("type") != "photo" else ""
    count = f" · {len(media)} 个媒体" if media else ""
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
    <style>
    *{{box-sizing:border-box}}body{{margin:0;background:#fff;color:#0f1419;
    font:16px/1.46 'Segoe UI','Microsoft YaHei',sans-serif}}
    article{{width:560px;padding:22px 24px 18px;overflow-wrap:anywhere}}
    header{{display:flex;align-items:center;gap:12px;line-height:1.3}}
    .avatar{{position:relative;flex:none;width:49px;height:49px;border-radius:50%;
    background:#e4f2fc;color:#147bc0;font:bold 23px/49px Arial;text-align:center;overflow:hidden}}
    .avatar img{{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}}
    img:not([src]){{display:none}}strong{{font-size:19px}}small,footer{{color:#536471;font-size:15px}}
    svg{{margin-left:auto;flex:none;width:25px}}section{{margin:17px 0;white-space:pre-wrap;font-size:21px}}
    figure{{position:relative;margin:16px 0;border-radius:16px;overflow:hidden;background:#f0f3f5}}
    figure img{{width:100%;max-height:325px;display:block;object-fit:contain}}
    b{{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);color:white;
    background:#0f1419bd;border:2px solid white;border-radius:50%;width:54px;line-height:50px;
    text-align:center;padding-left:3px;font-size:22px}}
    footer{{border-top:1px solid #e0e5e8;margin-top:15px;padding-top:12px}}
    </style><article><header><div class="avatar">{escape(name[:1])}
    <img src="{avatar}"></div><div><strong>{escape(name)}</strong><br><small>@{escape(handle)}</small></div>
    <svg viewBox="0 0 24 24"><path d="M2 2h6l14 20h-6zM21 2L3 22" fill="none" stroke="#101418" stroke-width="1.9"/></svg>
    </header><section>{escape(body)}</section>
    <figure><img src="{cover}">{'<b>▶</b>' if badge else ''}</figure>
    <small>{escape(note)}</small><footer>帖子预览{count}　·　x.com/{escape(handle)}/status/{escape(post['id_str'])}</footer>
    </article></html>"""


async def _route(route):
    req = route.request
    host = host_for(req.url)
    allowed = {"x.com", "api.x.com", "platform.twitter.com", "cdn.syndication.twimg.com",
               "syndication.twitter.com", "abs.twimg.com", "pbs.twimg.com", "ton.twimg.com"}
    if (req.url.startswith("https://") and host in allowed and req.resource_type != "media"
            and req.method in ("GET", "OPTIONS", "POST")):
        await route.continue_()
    else:
        await route.abort()


async def capture(box, target):
    rect = await box.bounding_box()
    if not rect or not 240 <= rect["width"] <= 660 or not 65 <= rect["height"] <= 3600:
        raise ValueError("unexpected post dimensions")
    raw = await box.screenshot(type="png", animations="disabled", timeout=2400)
    if not 2500 <= len(raw) <= 8 * 1024 * 1024:
        raise ValueError("invalid post capture")
    target.write_bytes(raw)


async def checked_article(page, post_id, handle, body):
    # Require the status permalink on the post itself, not a reply or quoted card.
    article = page.locator('article').filter(has=page.locator(
        f'a[href$="/status/{post_id}"], a[href*="/status/{post_id}?"]')).first
    await article.wait_for(timeout=4200)
    valid = await article.evaluate("""(el, [id, handle, body]) => {
        const links = Array.from(el.querySelectorAll('a[href]'));
        const status = links.find(a => a.querySelector('time')) ||
            links.find(a => /\\/status\\/\\d+$/.test(a.pathname));
        if (!status || !status.pathname.endsWith('/status/'+id)) return false;
        if (handle !== 'i' && !status.pathname.toLowerCase().startsWith('/'+handle.toLowerCase()+'/')) return false;
        const norm = s => s.replace(/https?:\\/\\/\\S+|\\s+/g,'');
        const visible = norm(el.innerText);
        const expected = norm(body);
        return visible.length > 3 && (expected ? visible.includes(expected) :
            !!el.querySelector('img[src*="/media/"],video,[data-testid="videoPlayer"],img[src*="thumb"]'));
    }""", [post_id, handle, body])
    if not valid:
        raise ValueError("unverified post")
    return article


async def capture_article(article, target, note):
    if note:
        await article.evaluate("""(el,text)=>{
            const notice=document.createElement('div');
            notice.textContent=text;
            notice.style.cssText='padding:12px;color:#536471;background:white;font:15px sans-serif';
            el.append(notice);
        }""", note)
    await article.evaluate("""async el => {
        await Promise.race([Promise.allSettled(Array.from(el.querySelectorAll('img'), i=>i.decode())),
                            new Promise(r=>setTimeout(r,900))])
    }""")
    if await article.locator('img[src*="/media/"],img[src*="thumb"]').evaluate_all(
            "imgs => imgs.some(i => !i.naturalWidth)"):
        return False
    await article.scroll_into_view_if_needed(timeout=900)
    if not await article.evaluate("""el=>{
        const r=el.getBoundingClientRect();
        for(const y of [0.2,0.5,0.8]){
            const cy=r.top+y*r.height;
            if(cy>=0 && cy<innerHeight && !el.contains(document.elementFromPoint(r.left+r.width/2,cy)))return false;
        }
        return true;
    }"""):
        return False
    await capture(article, target)
    return True


# X's metadata API provides JSON. Save the hydrated article with its computed
# styles, including CSS-in-JS rules which page.content() would otherwise lose.
_SNAPSHOT = """el=>{
    const copy=el.cloneNode(true);
    const src=[el,...el.querySelectorAll('*')], dst=[copy,...copy.querySelectorAll('*')];
    if(src.length>1800)return null;
    const props=['display','flex-direction','flex-wrap','flex-grow','flex-shrink','flex-basis',
      'align-items','align-self','justify-content','gap','box-sizing','width','max-width',
      'min-width','height','margin','padding','border','border-radius','background-color',
      'position','inset','color','font','line-height','letter-spacing','text-align','direction',
      'white-space','overflow-wrap','word-break','overflow','object-fit','fill','stroke','opacity'];
    for(let i=0;i<src.length;i++){
        const a=src[i], b=dst[i], style=getComputedStyle(a);
        for(const attr of [...b.attributes]){
            if(!['href','src','data-testid','d','viewbox','xmlns'].includes(attr.name.toLowerCase()))
                b.removeAttribute(attr.name);
        }
        for(const prop of props)b.style.setProperty(prop,style.getPropertyValue(prop));
        if(a.tagName==='IMG')b.src=a.currentSrc||a.src;
    }
    copy.querySelectorAll('script,style,iframe,link,object,embed,form,meta,base').forEach(n=>n.remove());
    copy.style.cssText+=';position:relative;inset:auto;margin:0;height:auto;width:560px;max-width:560px';
    const out=copy.outerHTML;
    return out.length<=3000000 ? out : null;
}"""


async def replay_article(context, snapshot, post_id, handle, body, target, note):
    page = await context.new_page()
    try:
        async def static_only(route):
            req = route.request
            if req.resource_type == "image" and image_src(req.url) and req.method == "GET":
                return await route.continue_()
            await route.abort()
        await page.route("**/*", static_only)
        await page.set_content("""<!doctype html><meta charset="utf-8">
            <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src https://pbs.twimg.com">
            <base href="https://x.com/"><body style="margin:0;background:white">""" + snapshot,
            wait_until="domcontentloaded")
        article = await checked_article(page, post_id, handle, body)
        return await capture_article(article, target, note)
    finally:
        await page.close()


async def render(browser, post, handle, body, note, target, *, online=True, local_cover=None):
    context = await browser.new_context(viewport={"width": 580, "height": 1100}, device_scale_factor=2,
                                        locale="zh-CN", color_scheme="light", service_workers="block")
    try:
        await context.route("**/*", _route)
        post_id = post["id_str"]
        if not re.fullmatch(r"[0-9]{1,20}", post_id) or not re.fullmatch(r"[A-Za-z0-9_]{1,15}", handle):
            raise ValueError("invalid status")
        if online:
            urls = [f"https://x.com/{handle}/status/{post_id}",
                    f"https://platform.twitter.com/embed/Tweet.html?id={post_id}&lang=zh-cn&theme=light&dnt=true"]
            snapshots = {}

            async def attempt(url):
                try:
                    async with asyncio.timeout(7):
                        page = await context.new_page()
                        response = await page.goto(url, wait_until="commit", timeout=5000)
                        if not response or not response.ok:
                            return False
                        article = await checked_article(page, post_id, handle, body)
                        if await page.locator('[role="dialog"]:visible').count():
                            return False
                        try:
                            snapshot = await article.evaluate(_SNAPSHOT)
                            if snapshot:
                                snapshots[url] = snapshot
                        except Exception:
                            pass
                        return await capture_article(article, target, note)
                except Exception:
                    return False

            tasks = [asyncio.create_task(attempt(url)) for url in urls]
            try:
                for result in asyncio.as_completed(tasks):
                    if await result:
                        return "官方原帖"
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            for url in urls:
                if url not in snapshots:
                    continue
                try:
                    async with asyncio.timeout(3):
                        if await replay_article(context, snapshots[url], post_id, handle, body, target, note):
                            return "原帖HTML回放"
                except Exception:
                    continue
        page = await context.new_page()
        await page.set_content(preview_html(post, handle, body, note, local_cover), wait_until="domcontentloaded")
        await page.evaluate("""async () => {
            await Promise.race([Promise.allSettled([...document.images].map(i=>i.decode())),
                                new Promise(r=>setTimeout(r,2000))]);
            for(const i of [...document.images]) if(!i.naturalWidth) (i.closest('figure')||i).remove()
        }""")
        await capture(page.locator("article"), target)
        return "本地预览"
    finally:
        await context.close()


async def screenshot(post, handle, body, note, target, proxy, local_cover=None):
    from playwright.async_api import async_playwright
    async with async_playwright() as engine:
        browser = await engine.chromium.launch(channel="msedge", headless=True, chromium_sandbox=True,
            timeout=8000, proxy={"server":proxy} if proxy else None)
        try:
            return await render(browser, post, handle, body, note, target, local_cover=local_cover)
        finally:
            await browser.close()
