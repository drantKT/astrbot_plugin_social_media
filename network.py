import asyncio
import ipaddress
import re
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver
from aiohttp.resolver import ThreadedResolver


BILI_SHORT = ("b23.tv", "bili2233.cn")
BILI_SHARED = ("www.bilibili.com", "m.bilibili.com", "bilibili.com", "t.bilibili.com", *BILI_SHORT)
DOUYIN_SHARED = ("www.douyin.com", "douyin.com", "v.douyin.com", "m.douyin.com", "www.iesdouyin.com", "iesdouyin.com")
API_HOSTS = ("api.bilibili.com",)
XHS_PAGES = ("www.xiaohongshu.com", "xiaohongshu.com", "m.xiaohongshu.com")
XHS_SHORT = ("xhslink.com", "www.xhslink.com", "xhslink.cn", "www.xhslink.cn")
SMALL_MEDIA_BYTES = 20 * 1024 * 1024
METADATA_TIMEOUT = aiohttp.ClientTimeout(total=20, connect=8, sock_read=8)
DOUYIN_SMALL_VIDEO_TIMEOUT = aiohttp.ClientTimeout(total=45, connect=8, sock_read=12)
DOUYIN_GUEST_HOME = "https://www.iesdouyin.com/"
DOUYIN_GUEST_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) "
    "AppleWebKit/605.1.15 Version/18.0 Mobile/15E148 Safari/604.1"
)
CDN_DOMAINS = (
    "bilivideo.com", "bilivideo.cn", "hdslb.com", "douyinvod.com",
    "douyinpic.com", "byteimg.com", "amemv.com", "douyincdn.com",
)


class MediaError(Exception):
    """A fixed, user-facing description without upstream response data."""


class IncompleteVideo(MediaError):
    pass


def transient(exc):
    if isinstance(exc, aiohttp.ClientResponseError):
        return exc.status in {408, 500, 502, 503, 504}
    if isinstance(exc, (aiohttp.ClientSSLError, aiohttp.ServerFingerprintMismatch)):
        return False
    return isinstance(exc, (TimeoutError, aiohttp.ClientConnectionError,
                            aiohttp.ClientPayloadError, IncompleteVideo))


class TooLarge(MediaError):
    def __init__(self):
        super().__init__("媒体超过群内发送大小上限")


def host_for(url: str, *, https_port: int = 443) -> str:
    try:
        parts = urlsplit(url)
        if (
            parts.scheme in {"http", "https"}
            and parts.username is None
            and parts.password is None
            and (parts.port is None or parts.port == (https_port if parts.scheme == "https" else 80))
            and "\\" not in url
            and not any(ord(char) <= 32 or ord(char) == 127 for char in url)
        ):
            return (parts.hostname or "").lower()
    except ValueError:
        pass
    return ""


def x_post_id(url: str) -> str:
    if host_for(url) not in {"x.com", "www.x.com", "mobile.x.com",
                             "twitter.com", "www.twitter.com", "mobile.twitter.com"}:
        return ""
    match = re.fullmatch(r"/(?:[a-zA-Z0-9_]{1,15}|i/web)/status(?:es)?/([0-9]{1,20})(?:/(?:photo|video)/[1-4])?/?",
                         urlsplit(url).path)
    return match[1] if match else ""


def xhs_note_id(url):
    if host_for(url) not in XHS_PAGES:
        return ""
    m = re.fullmatch(r"/(?:explore|discovery/item|user/profile/[0-9a-f]{24})/([0-9a-f]{24})/?",
                     urlsplit(url).path, re.I)
    return m[1].lower() if m else ""


def xhs_asset(url):
    return isinstance(url, str) and url.startswith("https://") and host_for(url).endswith(".xhscdn.com")


def share_platform(url: str) -> str | None:
    host = host_for(url)
    if xhs_note_id(url) or (host in XHS_SHORT and re.fullmatch(
            r"/(?:(?:o|a|m)/)?[a-zA-Z0-9_-]{5,48}/?", urlsplit(url).path)):
        return "xiaohongshu"
    if host in BILI_SHARED:
        return "bilibili"
    if host in DOUYIN_SHARED:
        return "douyin"
    if x_post_id(url):
        return "x"
    return None


def is_douyin_play(url: str) -> bool:
    if host_for(url) != "aweme.snssdk.com":
        return False
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.path in {"/aweme/v1/playwm/", "/aweme/v1/play/"}


def is_douyin_video_cdn(url: str) -> bool:
    host = host_for(url)
    return (host == "douyinvod.com" or host.endswith(".douyinvod.com")) and urlsplit(url).scheme == "https"


def is_douyin_delegated_node(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme != "https" or parts.username is not None or parts.password is not None:
        return False
    port = parts.port or 443
    if not (port == 443 or 1024 <= port <= 65535):
        return False
    host = host_for(url, https_port=port)
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal", ".arpa")):
        return False
    try:
        addr = ipaddress.ip_address(host)
        if addr.ipv4_mapped if isinstance(addr, ipaddress.IPv6Address) else False:
            addr = addr.ipv4_mapped
        return addr.is_global and not addr.is_multicast
    except ValueError:
        return "." in host


def is_note_music(url):
    return bool(re.fullmatch(r"https://sf[0-9]+-cdn-tos\.douyinstatic\.com/obj/ies-music/[0-9]+\.mp3", url))


def validate_url(url: str) -> None:
    host = host_for(url)
    if not (
        share_platform(url) in {"bilibili", "douyin", "xiaohongshu"}
        or xhs_asset(url)
        or is_note_music(url)
        or (url.startswith("https://") and re.fullmatch(r"lf[0-9]+-music[-a-z0-9]*\.douyinstatic\.com", host or ""))
        or host in API_HOSTS
        or is_douyin_play(url)
        or any(host == domain or host.endswith("." + domain) for domain in CDN_DOMAINS)
    ):
        raise MediaError("分享跳转到了不支持的地址")


class PublicResolver(AbstractResolver):
    def __init__(self):
        self.resolver = ThreadedResolver()

    async def resolve(self, host, port=0, family=0):
        records = await self.resolver.resolve(host, port, family)
        for record in records:
            address = ipaddress.ip_address(record["host"].split("%")[0])
            if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
                address = address.ipv4_mapped
            if not address.is_global or address.is_multicast:
                raise MediaError("媒体域名返回了不可访问的网络地址")
        return records

    async def close(self):
        await self.resolver.close()


class PublicMedia:
    def __init__(self, session: aiohttp.ClientSession, download_budget=50 * 1024 * 1024, large_download_seconds=150):
        self.session = session
        self.download_budget = download_budget
        self.retry_used = False
        self.diagnostic = None
        self.large_download_timeout = aiohttp.ClientTimeout(
            total=large_download_seconds, connect=8, sock_read=12,
        )

    @asynccontextmanager
    async def response(self, url: str, referer: str = "", *, timeout=METADATA_TIMEOUT, douyin_playback=False):
        headers = {"Referer": referer} if referer else {}
        xhs = share_platform(url) == "xiaohongshu"
        expected = xhs_note_id(url)
        if xhs:
            headers["User-Agent"] = DOUYIN_GUEST_UA
        if douyin_playback:
            headers["Range"] = "bytes=0-"
        previous_scheme = None
        play_redirect = False
        delegated = False
        for _ in range(6):
            if not delegated:
                validate_url(url)
            scheme = urlsplit(url).scheme
            if play_redirect and not delegated and not is_douyin_video_cdn(url):
                raise MediaError("抖音播放地址没有跳转到支持的媒体服务器")
            if previous_scheme == "https" and scheme != "https":
                raise MediaError("分享跳转到了不安全的连接")
            async with self.session.get(url, allow_redirects=False, headers=headers, timeout=timeout) as response:
                if response.status in {301, 302, 303, 307, 308}:
                    location = response.headers.get("Location")
                    if not location:
                        raise MediaError("平台返回了无效的跳转地址")
                    if delegated:
                        raise MediaError("抖音媒体分发节点返回了额外跳转")
                    previous_scheme = scheme
                    play_redirect |= is_douyin_play(url)
                    target_url = urljoin(str(response.url), location)
                    if xhs:
                        if share_platform(target_url) != "xiaohongshu":
                            raise MediaError("小红书未公开这篇笔记，可能需要登录或链接已失效")
                        note = xhs_note_id(target_url)
                        if expected and expected != note:
                            raise MediaError("小红书分享跳转到了其他笔记")
                        expected = expected or note
                    delegated = (
                        douyin_playback and play_redirect
                        and is_douyin_video_cdn(url) and is_douyin_delegated_node(target_url)
                    )
                    url = target_url
                    continue
                if response.status in {401, 403, 412, 429, 451}:
                    raise MediaError("平台暂时限制访问，可能需要在客户端打开")
                response.raise_for_status()
                yield response
                return
        raise MediaError("分享链接跳转次数过多")

    async def read(self, url, limit=4 * 1024 * 1024, referer=""):
        async with self.response(url, referer) as response:
            body = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                body.extend(chunk)
                if len(body) > limit:
                    raise TooLarge()
            return str(response.url), bytes(body)

    async def final_url(self, url):
        async with self.response(url) as response:
            return str(response.url)

    async def download(self, url, target: Path, limit: int, kind: str, referer: str) -> int:
        started = asyncio.get_running_loop().time()
        try:
            return await self.download_once(url, target, limit, kind, referer)
        except (TimeoutError, aiohttp.ClientError, IncompleteVideo) as exc:
            if (kind != "video" or not is_douyin_play(url) or self.download_budget <= 0
                    or self.retry_used or not transient(exc)):
                raise
            self.retry_used = True
            target.unlink(missing_ok=True)
            if self.diagnostic:
                self.diagnostic("info", "抖音播放重试 1/1（%s，HTTP=%s，耗时=%.2fs）",
                                type(exc).__name__, getattr(exc, "status", "-"),
                                asyncio.get_running_loop().time() - started)
            await asyncio.sleep(0.6)
            return await self.download_once(url, target, limit, kind, referer)

    async def download_once(self, url, target: Path, limit: int, kind: str, referer: str) -> int:
        limit = min(limit, self.download_budget)
        if limit <= 0:
            raise TooLarge()
        douyin_playback = kind == "video" and is_douyin_play(url)
        small_timeout = DOUYIN_SMALL_VIDEO_TIMEOUT if douyin_playback else METADATA_TIMEOUT
        timeout = (
            self.large_download_timeout
            if limit > SMALL_MEDIA_BYTES and kind in {"video", "audio"}
            else small_timeout
        )
        loop = asyncio.get_running_loop()
        started = loop.time()
        async with asyncio.timeout_at(started + timeout.total) as deadline, self.response(
            url, referer, timeout=timeout, douyin_playback=douyin_playback,
        ) as response:
            media_type = response.content_type
            mp4_audio = kind == "audio" and media_type in {"video/mp4", "application/mp4"}
            if not (media_type.startswith(kind + "/") or media_type == "application/octet-stream" or mp4_audio):
                raise MediaError("平台没有返回有效的媒体文件")
            if response.content_length is not None and response.content_length > limit:
                raise TooLarge()
            expected_size = response.content_length
            if douyin_playback and response.status == 206:
                coverage = re.fullmatch(r"bytes 0-([0-9]{1,12})/([0-9]{1,12})", response.headers.get("Content-Range", ""))
                if not coverage or int(coverage[1]) + 1 != int(coverage[2]):
                    raise IncompleteVideo("抖音只返回了部分视频")
                expected_size = int(coverage[2])
                if expected_size > limit:
                    raise TooLarge()
            if expected_size is not None and expected_size <= SMALL_MEDIA_BYTES:
                deadline.reschedule(started + min(timeout.total, small_timeout.total))
            size = 0
            with target.open("wb") as stream:
                async for chunk in response.content.iter_chunked(65536):
                    size += len(chunk)
                    self.download_budget -= len(chunk)
                    if size > limit:
                        raise TooLarge()
                    stream.write(chunk)
            if not size:
                raise MediaError("平台返回了空文件")
            if douyin_playback and expected_size is not None and size != expected_size:
                raise IncompleteVideo("抖音返回的视频大小不完整")
            return size


@asynccontextmanager
async def douyin_guest_client(resolver, download_budget, large_download_seconds):
    connector = aiohttp.TCPConnector(resolver=resolver, use_dns_cache=False, limit=6)
    async with aiohttp.ClientSession(
        connector=connector,
        trust_env=False,
        cookie_jar=aiohttp.CookieJar(),
        headers={"User-Agent": DOUYIN_GUEST_UA},
        timeout=METADATA_TIMEOUT,
    ) as session:
        client = PublicMedia(session, download_budget, large_download_seconds)
        async with client.response(DOUYIN_GUEST_HOME) as response:
            await response.content.read(32768)
        yield client
