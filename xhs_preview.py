"""Capture public note text, falling back to offline typesetting."""
import asyncio
from dataclasses import dataclass

from astrbot.api.event import MessageChain
from astrbot.api.message_components import Image, Plain, Video


@dataclass
class NoteChain(MessageChain):
    preview_count: int = 0
    collapse: bool = False


_PAGE = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<style>
*{box-sizing:border-box}body{margin:0;background:#fff;color:#222;
 font:20px/32px 'Microsoft YaHei','Segoe UI Emoji',sans-serif}
article{width:540px;padding:25px 28px 26px}
header{display:flex;align-items:center;gap:12px;margin-bottom:17px;color:#393939}
header b{font-size:18px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
i{font:700 21px/42px 'Microsoft YaHei';background:#ffedf0;color:#d32145;
 flex:none;width:42px;border-radius:50%;text-align:center}
aside{margin-left:auto;flex:none;font-size:14px;color:#858585}
em{font:700 15px/28px 'Microsoft YaHei';border-radius:9px;background:#ff2442;
 color:white;padding:0 8px;flex:none;letter-spacing:-1px}
h1,section{white-space:pre-wrap;overflow-wrap:anywhere;line-break:strict}
h1{font-size:24px;line-height:34px;margin:0 0 11px;color:#171717}
h1:empty,section:empty{display:none}span{color:#224e7b}
</style><body></body></html>"""

_RENDER = r"""({author,title,body}) => {
 const make=(tag,parent,text='')=>{
   const el=document.createElement(tag);el.textContent=text;parent.append(el);return el;
 };
 const split=s=>Array.from(new Intl.Segmenter('zh',{granularity:'grapheme'}).segment(s),i=>i.segment);
 const units=split(body), pages=[];
 let pos=0, lines=0;
 do {
   const box=make('article',document.body), header=make('header',box);
   make('i',header,split(author)[0]||'笔');make('b',header,author||'笔记');
   pages.push(make('aside',header));make('em',header,'小红书');
   const h=make('h1',box,pages.length===1?title:'');
   const para=make('section',box);
   const fill=end=>{
     const text=units.slice(pos,end).join('');
     para.replaceChildren();
     for(const chunk of text.split(/(#[^#\s]{1,50})/gu)){
       if(chunk.startsWith('#')) make('span',para,chunk);
       else para.append(document.createTextNode(chunk));
     }
   };
   let lo=pos, hi=Math.min(units.length,pos+1200);
   while(lo<hi){
     const mid=Math.ceil((lo+hi)/2);fill(mid);
     if(box.offsetHeight<=1060) lo=mid;else hi=mid-1;
   }
   if(lo===pos && pos<units.length) throw Error('no space');
   if(lo<units.length){
     const br=units.lastIndexOf('\n',lo-1);
     if(br>pos+(lo-pos)*0.75) lo=br+1;
   }
   fill(lo);pos=lo;
   lines+=Math.ceil(h.offsetHeight/34)+Math.ceil(para.offsetHeight/32);
   if(pages.length>8) throw Error('oversize');
 } while(pos<units.length);
 if(pages.length>1) pages.forEach((p,i)=>p.textContent=(i+1)+' / '+pages.length);
 return [pages.length,lines];
}"""


async def render_note(author, title, body, work):
    from playwright.async_api import async_playwright
    if len(title) > 200 or len(body) > 6500:
        raise ValueError("oversize")
    async with async_playwright() as engine:
        browser = await engine.chromium.launch(channel="msedge", headless=True,
                                               chromium_sandbox=True, timeout=7000)
        try:
            page = await browser.new_page(offline=True, device_scale_factor=2,
                                          viewport={"width":540, "height":1100})
            await page.set_content(_PAGE)
            count, lines = await page.evaluate(_RENDER, dict(author=author[:60], title=title, body=body))
            paths = []
            for index in range(count):
                path = work / f"note-{index}.png"
                await page.locator("article").nth(index).screenshot(path=str(path), timeout=2500)
                paths.append(path)
            return paths, lines
        finally:
            await browser.close()


async def format_note(media, payload, work, diag):
    title, body = media.xhs_text
    parts = list(payload.chain)
    if parts and isinstance(parts[0], Plain):
        parts.pop(0)
    preview, lines = [], 0
    if title or body:
        try:
            paths = []
            if media.xhs_page:
                for replay, label, seconds in ((False, "在线原帖", 8), (True, "原始HTML", 6)):
                    if replay and not media.xhs_html:
                        continue
                    try:
                        async with asyncio.timeout(seconds):
                            paths, lines = await capture_original(media, work, replay=replay)
                        diag("info", "小红书已截取%s正文（%s 行）", label, lines)
                        break
                    except Exception as exc:
                        diag("info", "小红书%s截图不可用（%s）", label, type(exc).__name__)
            if not paths:
                async with asyncio.timeout(15):
                    paths, lines = await render_note(media.author, title, body, work)
                diag("info", "小红书使用本地排版（%s 行）", lines)
            preview = [Image.fromFileSystem(path) for path in paths]
        except Exception as exc:
            diag("info", "小红书文字截图失败，回退文字（%s）", type(exc).__name__)
            text = "\n".join(filter(None, (media.author, title, body)))
            lines = len(text.splitlines())
            preview = [Plain(text[i:i+900]) for i in range(0, min(len(text), 7200), 900)]
            if len(text)>7200:
                preview.append(Plain("其余正文请查看原笔记。"))
    elif media.author:
        preview = [Plain("作者 " + media.author[:60])]
    collapse = (len(title)+len(body)>120 or lines>5 or len(preview)>1
                or sum(isinstance(p, (Image, Video)) for p in parts)>2
                or any(isinstance(p, Plain) for p in parts))
    return NoteChain(chain=preview+parts, preview_count=len(preview), collapse=collapse)

# Read the real page without rewriting its content or hiding any overlays.
_ORIGINAL_REGION = r"""([title,body,author])=>{
 const norm=s=>s.replace(/[\s\u200b\ufe0f]/gu,'');
 const expected=[title,body].map(norm).filter(Boolean);
 const rows=[], walker=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);
 for(let t; (t=walker.nextNode());){
   const el=t.parentElement, text=norm(t.data);
   if(!text||!el||el.closest('script,style,noscript,textarea,input,button'))continue;
   const r=document.createRange();r.selectNodeContents(t);
   const boxes=Array.from(r.getClientRects()).filter(b=>b.width&&b.height);
   if(boxes.length&&getComputedStyle(el).visibility==='visible')rows.push({el,text,boxes});
   if(rows.length>800)return null;
 }
 const pick=[];
 let i=0;
 for(const target of expected){
   while(i<rows.length&&!target.startsWith(rows[i].text))i++;
   let found='';
   while(i<rows.length&&found.length<target.length){
     const row=rows[i++];found+=row.text;pick.push(row);
     if(!target.startsWith(found))return null;
   }
   if(found!==target)return null;
 }
 if(!pick.length)return null;
 const lines=new Set(pick.flatMap(r=>r.boxes.map(b=>Math.round(b.top))));
 const first=rows.indexOf(pick[0]), prev=rows[first-1];
 if(prev&&prev.text===norm(author)&&pick[0].boxes[0].top-prev.boxes[0].top<85)pick.unshift(prev);
 const boxes=pick.flatMap(r=>r.boxes);
 const top=Math.floor(Math.min(...boxes.map(b=>b.top)))-6;
 const bottom=Math.ceil(Math.max(...boxes.map(b=>b.bottom)))+6;
 if(top<0||bottom>innerHeight||bottom-top>1000)return null;
 for(const row of rows){
   if(!pick.includes(row)&&row.boxes.some(b=>b.bottom>top&&b.top<bottom&&b.left<innerWidth&&b.right>0))return null;
 }
 for(const {el,boxes} of pick){
   for(const b of boxes){
     if(b.left<0||b.right>innerWidth+1)return null;
     for(const f of [.05,.5,.95]){
       const hit=document.elementFromPoint(b.left+b.width*f,b.top+b.height/2);
       if(!hit||!(hit===el||el.contains(hit)||hit.contains(el)))return null;
     }
   }
 }
 return [{x:0,y:top+scrollY,width:innerWidth,height:bottom-top},lines.size];
}"""


async def capture_original(media, work, *, replay=False):
    from playwright.async_api import async_playwright
    from .network import DOUYIN_GUEST_UA, xhs_asset, xhs_note_id

    url = media.xhs_page
    note = xhs_note_id(url)
    if not note or not url.startswith("https://"):
        raise ValueError("invalid note")
    async with async_playwright() as engine:
        browser = await engine.chromium.launch(channel="msedge", headless=True,
                                               chromium_sandbox=True, timeout=4000)
        try:
            page = await browser.new_page(
                viewport={"width": 390, "height": 1550}, device_scale_factor=3,
                user_agent=DOUYIN_GUEST_UA, is_mobile=True, has_touch=True,
                service_workers="block", accept_downloads=False, locale="zh-CN")

            async def restrict(route):
                req = route.request
                if req.resource_type == "document":
                    allowed = req.frame == page.main_frame and xhs_note_id(req.url) == note
                else:
                    allowed = (req.resource_type in {"image","stylesheet","font","script"}
                               and xhs_asset(req.url))
                if replay and req.resource_type == "document":
                    # Serve the validated response in memory. Never navigate again.
                    if not allowed or req.redirected_from or req.method != "GET":
                        return await route.abort()
                    return await route.fulfill(
                        body=media.xhs_html, content_type="text/html; charset=utf-8",
                        headers={"Referrer-Policy": "no-referrer",
                                 "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline' https://*.xhscdn.com; img-src data: https://*.xhscdn.com; font-src data: https://*.xhscdn.com"})
                if allowed and req.method == "GET" and req.url.startswith("https://"):
                    await route.continue_()
                else:
                    await route.abort()

            await page.context.route("**/*", restrict)
            await page.context.route_web_socket("**/*", lambda ws: ws.close())
            response = await page.goto(url, wait_until="domcontentloaded", timeout=4800)
            if not response or not response.ok or xhs_note_id(page.url) != note:
                raise ValueError("unavailable")
            if replay:
                await page.wait_for_load_state("load", timeout=2500)
                if not await page.evaluate("""()=>document.styleSheets.length>0 &&
                     [...document.querySelectorAll('link[rel~=stylesheet]')].every(l=>l.sheet||l.disabled)"""):
                    raise ValueError("missing styles")
            await page.evaluate("document.fonts.ready.then(()=>true)")
            args = [*media.xhs_text, media.author]
            for delay in (350, 650):
                await page.wait_for_timeout(delay)
                region = await page.evaluate(_ORIGINAL_REGION, args)
                if region:
                    break
            if not region:
                raise ValueError("incomplete")
            clip, lines = region
            image = await page.screenshot(clip=clip, timeout=1500)
            if xhs_note_id(page.url) != note or region != await page.evaluate(_ORIGINAL_REGION, args):
                raise ValueError("unstable")
            path = work / ("note-html.png" if replay else "note-original.png")
            path.write_bytes(image)
            return [path], lines
        finally:
            await browser.close()
