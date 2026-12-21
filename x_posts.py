"""Read public posts without login cookies. Only public IDs go to the fallback."""
import asyncio
import html
import json
import re
import time
from urllib.parse import urlsplit
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib import request

import aiohttp
from astrbot.api.event import MessageChain
from astrbot.api.message_components import Image, Plain, Video
from .x_preview import screenshot

from .network import METADATA_TIMEOUT, MediaError, PublicMedia, host_for, x_post_id
from .platforms import Media, VideoSource


def local_proxy():
    # AstrBot sets no_proxy even without an explicit proxy. On Windows this
    # makes getproxies() skip the system proxy stored in Internet Settings.
    proxy = request.getproxies().get("https")
    registry = getattr(request, "getproxies_registry", None)
    if not proxy and registry:
        proxy = registry().get("https")
    if proxy and re.fullmatch(r"http://127\.0\.0\.1:\d{1,5}/?", proxy):
        return proxy
    return None


@dataclass
class XChain(MessageChain):
    alternate: VideoSource | None = None
    remaining: int = 0
    caption: str = ""


class XClient(PublicMedia):
    selected = None

    async def download(self, url, target, limit, kind, referer):
        size = await super().download(url, target, limit, kind, referer)
        if kind == "video":
            self.selected = url
        return size

    @asynccontextmanager
    async def response(self, url, referer="", *, timeout=METADATA_TIMEOUT, douyin_playback=False):
        if not url.startswith("https://") or host_for(url) not in {
            "cdn.syndication.twimg.com", "pbs.twimg.com", "video.twimg.com", "api.fxtwitter.com",
            "api.vxtwitter.com"
        }:
            raise MediaError("X 媒体地址无效")
        async with self.session.get(url, proxy=self.proxy, timeout=timeout, allow_redirects=False) as res:
            res.raise_for_status()
            if res.status != 200:
                raise MediaError("X 未返回完整内容")
            yield res


# These statuses indicate this public reader could not serve the request.
# Only switch metadata readers; never relax the media host or post ID checks.
READER_ERRORS = {401, 403, 404, 408, 429, 500, 502, 503, 504}


class MissingPost(MediaError):
    status = 404


async def fallback_post(client, post_id, handle="i"):
    base = "https://api.fxtwitter.com/"
    path = f"status/{post_id}"
    author = f"{handle}/" if handle.lower() != "i" and re.fullmatch(r"[A-Za-z0-9_]{1,15}", handle) else ""
    sources = (("FxTwitter", base + path),
               ("VxTwitter", "https://api.vxtwitter.com/" + (author or "i/") + path),
               ("FxTwitter", base + author + path))
    for attempt, (source, endpoint) in enumerate(sources):
        try:
            async with asyncio.timeout(9 if not attempt else 6):
                _, raw = await client.read(endpoint, limit=1024 * 1024)
            data = json.loads(raw)
            if data.get("code") == 404:
                raise MissingPost("公开来源暂时没有这条帖子")
            if source == "VxTwitter":
                if str(data.get("tweetID")) != post_id:
                    raise MediaError("公开来源返回了不匹配的帖子")
                items = [{"type": "photo" if m.get("type") == "image" else m.get("type"),
                          "url": m.get("url"), "thumbnail_url": m.get("thumbnail_url")}
                         for m in (data.get("media_extended") or [])[:4]]
                data = {"code": 200, "tweet": {"id": post_id, "text": data.get("text") or "",
                        "author": {"name": data.get("user_name") or "",
                                   "screen_name": data.get("user_screen_name") or handle,
                                   "avatar_url": data.get("user_profile_image_url")},
                        "media": {"all": items}}}
            break
        except (TimeoutError, aiohttp.ClientConnectionError, aiohttp.ClientResponseError, MissingPost,
                json.JSONDecodeError) as exc:
            status = getattr(exc, "status", None)
            if (attempt == 2 or (status is not None and status not in READER_ERRORS)
                    or (attempt == 1 and first_status in (401, 403, 429))):
                raise
            if attempt == 0:
                first_status = status
            if client.diagnostic:
                client.diagnostic("info", "X 来源暂不可读（HTTP=%s），重试 %d/2，来源=%s",
                                  status or "-", attempt + 1, sources[attempt+1][0])
            if attempt:
                await asyncio.sleep(1)
    tweet = data.get("tweet") or {}
    if data.get("code") != 200 or str(tweet.get("id")) != post_id:
        raise MediaError("备用来源没有返回对应的公开帖子")
    author = tweet.get("author") or {}
    attachments = []
    for item in ((tweet.get("media") or {}).get("all") or [])[:4]:
        kind = item.get("type")
        url = item.get("url") or ""
        if kind == "photo":
            attachments.append({"type": "photo", "media_url_https": url})
        elif kind in {"video", "gif", "animated_gif"}:
            variants = []
            for fmt in [*(item.get("formats") or []), {"url": url}]:
                src = fmt.get("url") or ""
                if (isinstance(src, str) and src.startswith("https://")
                        and host_for(src) == "video.twimg.com" and src.split("?")[0].endswith(".mp4")
                        and not any(v["url"] == src for v in variants)):
                    variants.append({"url": src, "content_type": "video/mp4",
                                     "bitrate": int(fmt.get("bitrate") or 0)})
            attachments.append({"type": "video", "video_info": {"variants": variants},
                                "media_url_https": item.get("thumbnail_url")})
    if not attachments and not tweet.get("text"):
        raise MediaError("备用来源没有返回正文或媒体")
    return {"id_str": post_id, "user": author, "text": tweet.get("text") or "",
            "mediaDetails": attachments, "_source": source}


@asynccontextmanager
async def x_client(plugin, budget):
    proxy = local_proxy()
    connector = None if proxy else aiohttp.TCPConnector(resolver=plugin.resolver, use_dns_cache=False)
    async with aiohttp.ClientSession(connector=connector, cookie_jar=aiohttp.DummyCookieJar(),
                                     trust_env=False) as session:
        client = XClient(session, budget, plugin.large_download_seconds)
        client.proxy = proxy
        yield client


async def alternate_clip(plugin, chain, url):
    if not isinstance(chain, XChain) or not chain.alternate or chain.remaining <= 0:
        return None
    folder = Path(chain.chain[-1].path).parent / "alternate"
    folder.mkdir()
    async with x_client(plugin, chain.remaining) as client:
        return await plugin.get_video(client, Media("", "", url, videos=(chain.alternate,)), folder)


async def compose_x(plugin, url, work, diagnostic=None):
    post_id = x_post_id(url)
    async with x_client(plugin, plugin.video_limit) as client:
        client.diagnostic = diagnostic
        try:
            _, raw = await client.read(
                f"https://cdn.syndication.twimg.com/tweet-result?id={post_id}&lang=en&token=1")
            post = json.loads(raw)
        except (TimeoutError, aiohttp.ClientConnectionError, aiohttp.ClientResponseError, ValueError) as exc:
            if (isinstance(exc, aiohttp.ClientResponseError) and exc.status not in READER_ERRORS
                    or not getattr(plugin, "x_public_fallback", True)):
                raise
            if diagnostic:
                diagnostic("info", "X 嵌入接口不可用（%s，HTTP=%s）",
                           type(exc).__name__, getattr(exc, "status", "-"))
            post = {}
        if (isinstance(post, dict) and (not post or post.get("__typename") == "TweetTombstone"
                or (not post.get("id_str") and post.get("error")))
                and getattr(plugin, "x_public_fallback", True)):
            if client.diagnostic:
                client.diagnostic("info", "X 嵌入接口无正文，尝试备用公开来源")
            try:
                cache = getattr(plugin, "_x_recent_posts", {})
                cache = {k:v for k,v in cache.items() if time.monotonic() - v[0] < 180}
                plugin._x_recent_posts = cache
                if post_id in cache:
                    post = cache[post_id][1]
                else:
                    handle = urlsplit(url).path.split("/")[1]
                    post = await fallback_post(client, post_id, handle)
                    if len(cache) >= 12:
                        cache.pop(next(iter(cache)))
                    cache[post_id] = (time.monotonic(), post)
            except (ValueError, TypeError, AttributeError, MediaError, aiohttp.ClientError, TimeoutError) as exc:
                if client.diagnostic:
                    client.diagnostic("info", "X 备用读取失败（%s，HTTP=%s）",
                                      type(exc).__name__, getattr(exc, "status", "-"))
                if getattr(exc, "status", None) == 404:
                    raise MediaError("这条帖子暂时没有可读的公开内容，点原帖看看吧") from None
                if isinstance(exc, (TimeoutError, aiohttp.ClientConnectionError)):
                    raise MediaError("这次没连上帖子服务，稍后再试试吧") from None
                raise MediaError("暂时没读到这条帖子的内容，点原帖看看吧") from None
        elif (not isinstance(post, dict) or post.get("__typename") != "Tweet"
                or post.get("id_str") != post_id):
            raise MediaError("暂时读不到这条 X 帖子，请打开原帖查看")
        chain = await build_post(plugin, client, post, work)
        if diagnostic:
            diagnostic("info", "X 解析完成（来源=%s，媒体=%d/%d）",
                       post.get("_source", "X"),
                       len(chain.chain) - 1, len(post.get("mediaDetails") or []))
        return chain


async def build_post(plugin, client, post, work):
    user = post.get("user") or {}
    handle = user.get("screen_name", "")
    if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", handle):
        handle = "i"
    link = f"https://x.com/{handle}/status/{post['id_str']}"
    author = f"{user.get('name', '')} (@{handle})" if handle != "i" else "X"
    body = post.get("text") or ""
    attachments = post.get("mediaDetails") or []
    parts = []
    first_media = None
    alternate = None
    for index, item in enumerate(attachments[:4]):
        if item.get("url"):
            body = body.replace(item["url"], "")
        kind = item.get("type")
        part = None
        if kind == "photo":
            photo = item.get("media_url_https") or ""
            if host_for(photo) == "pbs.twimg.com":
                part = await plugin.get_gallery_picture(client, (photo,), work / f"x-{index}", link)
                if isinstance(part, tuple):
                    part = Video.fromFileSystem(part[0])
        elif kind in {"video", "animated_gif"}:
            variants = (item.get("video_info") or {}).get("variants") or []
            sources = tuple(VideoSource(v["url"]) for v in sorted(
                variants, key=lambda v: v.get("bitrate") or 0, reverse=True)
                if v.get("content_type") == "video/mp4" and host_for(v.get("url") or "") == "video.twimg.com")
            if sources:
                folder = work / f"clip-{index}"
                folder.mkdir()
                try:
                    part = await plugin.get_video(client, Media("", "", link, videos=sources), folder)
                    if len(attachments) == 1 and client.selected:
                        unique = list(dict.fromkeys(sources))
                        for current, following in zip(unique, unique[1:]):
                            if current.video == client.selected:
                                alternate = following
                                break
                except MediaError:
                    pass
        if client.diagnostic:
            client.diagnostic("info", "X 原媒体 index=%d type=%s output=%s", index + 1,
                              kind if kind in ("photo", "video", "animated_gif") else "unknown",
                              f"media-{len(parts)+1}" if part is not None else "missing")
        if part is not None:
            if index == 0:
                first_media = part
            parts.append(part)
    note = "部分媒体未能加载，请打开原帖查看。" if len(parts) < len(attachments) else ""
    caption = "\n".join(filter(None, (author, html.unescape(body).strip(), note, link)))
    first = Plain(caption)
    target = work / "x-post.png"
    try:
        async with asyncio.timeout(26):
            cover = await plugin.x_cover(first_media, work) if first_media else None
            source = await screenshot(post, handle, html.unescape(body).strip(), note, target, client.proxy, cover)
        first = Image.fromFileSystem(target)
        if client.diagnostic:
            client.diagnostic("info", "X 首条图片：%s", source)
    except Exception as exc:
        if client.diagnostic:
            client.diagnostic("info", "X 截图失败，保留文字（%s）", type(exc).__name__)
    return XChain([first, *parts], alternate=alternate, remaining=client.download_budget, caption=caption)
