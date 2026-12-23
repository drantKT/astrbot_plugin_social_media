import html
import json
import re
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit, urlunsplit

import aiohttp

from .network import is_note_music

from .network import BILI_SHORT, MediaError, PublicMedia, host_for, is_douyin_play, share_platform, validate_url


@dataclass(frozen=True)
class VideoSource:
    video: str
    audio: str = ""


@dataclass(frozen=True)
class Media:
    title: str
    author: str
    referer: str
    videos: tuple[VideoSource, ...] = ()
    images: tuple[str, ...] = ()
    image_backups: tuple[tuple[str, ...], ...] = ()
    image_videos: tuple[tuple[str, ...], ...] = ()
    douyin_video_id: str = ""
    motion_flags: tuple[bool, ...] = ()
    note_id: str = ""
    music: tuple[str, ...] = ()
    xhs_page: str = field(default="", repr=False, compare=False)
    xhs_html: bytes = field(default=b"", repr=False, compare=False)
    xhs_text: tuple[str, str] | None = None
    compression_source: VideoSource | None = None


def url_values(item):
    if not isinstance(item, dict):
        return []
    values = item.get("url_list") or item.get("urlList") or []
    return [url for url in values if isinstance(url, str) and url] if isinstance(values, list) else []


def _number(value):
    if not isinstance(value, (int, str)):
        return 0
    text = str(value)
    return int(text) if text.isascii() and text.isdigit() and len(text) <= 12 else 0


def _resolution(info):
    w, h = _number(info.get("width")), _number(info.get("height"))
    if w and h:
        return min(w, h)
    label = info.get("ratio") or info.get("gear_name") or info.get("gearName")
    match = re.search(r"(?<!\d)(\d{3,4})p", str(label), re.I)
    return int(match[1]) if match else 0


def _quality_urls(groups, limit=None):
    # Try one mirror per rendition before spending all retries on the same file.
    primary, mirrors = [], []
    for _, urls in sorted(groups, key=lambda pair: pair[0], reverse=True):
        urls = list(dict.fromkeys(as_https(u) for u in urls if u))
        if urls:
            primary.append(urls[0])
            mirrors.extend(urls[1:])
    primary = list(dict.fromkeys(primary))
    if limit and len(primary) > limit:
        return primary[:limit - 1] + [primary[-1]]
    return list(dict.fromkeys(primary + mirrors))[:limit]


def photo_sources(photo):
    # URLs in one list may be alternate encodings, not just CDN mirrors.
    groups = {}
    def add(obj, priority):
        if not isinstance(obj, dict):
            return
        size = _resolution(obj) or (_resolution(photo) if priority == 3 else 0)
        for url in url_values(obj):
            if not url:
                continue
            path = url.split("?", 1)[0]
            original = "~tplv-dy-aweme-images:origin" in path or "~noop." in path
            quality = re.search(r"[:~]q(\d{1,3})(?:[.~:]|$)", path)
            score = (size, 3 if original else priority, int(quality[1]) if quality else 0)
            groups.setdefault(score, []).append(url)

    add(photo, 1)
    for priority, names in ((3, ("origin_image", "originImage", "original_image", "originalImage")),
                            (2, ("download_image", "downloadImage")),
                            (1, ("display_image", "displayImage"))):
        for name in names:
            add(photo.get(name), priority)
    return _quality_urls(groups.items(), 6)


def video_sources(video):
    variants = video.get("bit_rate") or video.get("bitRate") or []
    entries = [video]
    if isinstance(variants, list):
        entries.extend(v for v in variants if isinstance(v, dict))
    groups = {}
    for entry in entries:
        rate = _number(entry.get("bit_rate") or entry.get("bitRate"))
        for key in ("play_addr_h264", "playAddrH264", "play_addr", "playAddr"):
            addr = entry.get(key)
            urls = url_values(addr)
            if not urls:
                continue
            for url in urls:
                url = as_https(url)
                ratio = re.search(r"[?&]ratio=(\d{3,4})p(?:&|$)", url)
                resolution = int(ratio[1]) if ratio else (_resolution(addr) or _resolution(entry))
                quality = (resolution, rate, _number(addr.get("data_size") or addr.get("dataSize")))
                if is_douyin_play(url):
                    preferred = urlsplit(url)._replace(path="/aweme/v1/play/").geturl()
                    # The public share page often requests 720p for a 1080p work.
                    # Change only that playback parameter, retaining the original as fallback.
                    if ratio and _resolution(video) >= 1080 and int(ratio[1]) < 1080:
                        hd = re.sub(r"([?&]ratio=)\d{3,4}p(?=&|$)", r"\g<1>1080p", preferred, count=1)
                        groups.setdefault((1080, 0, 0, 2), []).append(hd)
                    groups.setdefault(quality + (2,), []).append(preferred)
                    groups.setdefault(quality + (0,), []).append(url)
                else:
                    groups.setdefault(quality + (1,), []).append(url)
    return _quality_urls(groups.items(), 5)


def live_sources(photo):
    """Collect playback alternatives without treating cover URLs as video."""
    found = []
    def collect(value, depth=0, size=0, rate=0):
        if depth > 7:
            return
        if isinstance(value, str) and value.startswith(("https://", "//")):
            url = as_https(value)
            found.append(((size, rate, is_douyin_play(url)), [url]))
        elif isinstance(value, list):
            for entry in value[:8]:
                collect(entry, depth + 1, size, rate)
        elif isinstance(value, dict):
            size = _resolution(value) or size
            rate = _number(value.get("bit_rate") or value.get("bitRate")) or rate
            collect(url_values(value), depth + 1, size, rate)
            for name in ("play_addr", "playAddr", "play_url", "playUrl", "url", "video",
                         "video_info", "videoInfo", "bit_rate", "bitRate", "play_addr_h264", "playAddrH264"):
                if name in value:
                    collect(value[name], depth + 1, size, rate)
    for name in ("video", "video_info", "videoInfo", "live_photo", "livePhoto", "live_url",
                 "liveUrl", "video_url", "videoUrl", "live_photo_video", "livePhotoVideo"):
        collect(photo.get(name))
    return tuple(_quality_urls(found)[:4])


def as_https(url):
    return "https:" + url if url.startswith("//") else url


def music_sources(tracks):
    urls = list(dict.fromkeys(u for u in tracks if isinstance(u, str)
                and (is_note_music(u) or re.match(r"^https://lf[0-9]+-music[-a-z0-9]*\.douyinstatic\.com/", u))))[:2]
    for url in tuple(urls):
        # Only unsigned public MP3 objects on the two observed sibling hosts.
        match = re.fullmatch(r"https://lf(9|26)-music-east\.douyinstatic\.com(/obj/ies-music-hj/[0-9]+\.mp3)", url)
        if match:
            other = "26" if match[1] == "9" else "9"
            alternate = f"https://lf{other}-music-east.douyinstatic.com{match[2]}"
            if alternate not in urls:
                urls.append(alternate)
    return tuple(urls)


def bili_image_preview(url):
    parts = urlsplit(as_https(url))
    if parts.path.lower().endswith((".gif", ".webp", ".apng", ".png")):
        return as_https(url)
    if (parts.hostname or "").endswith(".hdslb.com") and "@" not in parts.path and not parts.query:
        return urlunsplit(("https", parts.netloc, parts.path + "@1280w.jpg", "", ""))
    return as_https(url)


async def bili_api(client, path, query):
    _, body = await client.read(f"https://api.bilibili.com/{path}?{query}", referer="https://www.bilibili.com/")
    data = json.loads(body)
    if data.get("code") != 0:
        raise MediaError("B站暂时没有开放此作品的媒体")
    return data["data"]


def stream_url(item):
    primary = item.get("baseUrl") or item.get("base_url")
    backups = item.get("backupUrl") or item.get("backup_url") or []
    for url in (primary, *backups):
        if not isinstance(url, str):
            continue
        try:
            validate_url(url)
        except MediaError:
            continue
        return url
    return ""


def dash_sources(dash, direct=None, direct_quality=0):
    audio = next((url for item in dash.get("audio", []) if (url := stream_url(item))), "")
    # The requested quality can differ from the actual MP4 returned by Bilibili.
    # Prefer a muxed file at equal quality, then the higher bitrate AVC stream.
    ranked = [(direct_quality, True, 0, direct)] if direct else []
    if audio:
        for item in dash.get("video", []):
            if item.get("codecs", "").startswith("avc1") and (url := stream_url(item)):
                ranked.append((int(item.get("id") or 0), False, int(item.get("bandwidth") or 0),
                               VideoSource(url, audio)))
    ranked.sort(key=lambda row: row[:3], reverse=True)
    return [row[3] for row in ranked]


def compact_dash_source(dash):
    # HEVC is only an input to FFmpeg. QQ still receives H.264 with AAC.
    def smallest(tracks, codecs):
        candidates = sorted(tracks, key=lambda item: item.get("bandwidth") or float("inf"))
        return next((url for item in candidates if item.get("codecs", "").startswith(codecs)
                     and (url := stream_url(item))), "")

    video = smallest(dash.get("video") or [], ("hev1", "hvc1"))
    audio = smallest(dash.get("audio") or [], "mp4a")
    return VideoSource(video, audio) if video and audio else None


async def bilibili(client: PublicMedia, url: str) -> Media:
    parts = urlsplit(url)
    path = parts.path
    video_id = re.search(r"/video/(BV[0-9A-Za-z]{10}|av[0-9]+)(?:/|$)", path)
    if video_id:
        identifier = video_id[1]
        query = f"bvid={identifier}" if identifier.startswith("BV") else f"aid={identifier[2:]}"
        info = await bili_api(client, "x/web-interface/view", query)
        page_match = re.search(r"(?:^|&)p=(\d+)(?:&|$)", parts.query)
        pages = info.get("pages") or []
        page_index = int(page_match[1]) - 1 if page_match else 0
        if page_index < 0 or (page_match and page_index >= len(pages)):
            raise MediaError("B站视频分P不存在")
        cid = int(pages[page_index]["cid"] if pages else info["cid"])
        quality_query = f"{query}&cid={cid}&platform=html5&high_quality=1"
        mp4 = None
        quality = 0
        dash = {}
        try:
            direct = await bili_api(client, "x/player/playurl", f"{quality_query}&qn=80&fnval=1")
            files = direct.get("durl") or []
            if len(files) == 1 and str(direct.get("format", "")).startswith("mp4") and files[0].get("url"):
                mp4 = VideoSource(files[0]["url"])
                quality = int(direct.get("quality") or 0)
        except (MediaError, aiohttp.ClientError, TimeoutError):
            pass
        try:
            adaptive = await bili_api(client, "x/player/playurl", f"{query}&cid={cid}&qn=80&fnval=16&fourk=0")
            dash = adaptive.get("dash") or {}
        except (MediaError, aiohttp.ClientError, TimeoutError):
            if not mp4:
                raise
        videos = dash_sources(dash, mp4, quality)
        if not videos:
            raise MediaError("B站没有返回可发送的视频流")
        return Media(info.get("title", ""), (info.get("owner") or {}).get("name", ""), "https://www.bilibili.com/", tuple(videos[:5]),
                     compression_source=compact_dash_source(dash))

    dynamic = re.fullmatch(r"/(?:(?:opus|dynamic)/)?(\d+)/?", path)
    if dynamic and (path.startswith(("/opus/", "/dynamic/")) or parts.hostname == "t.bilibili.com"):
        payload = await bili_api(client, "x/polymer/web-dynamic/v1/detail", f"id={dynamic[1]}&timezone_offset=-480&platform=web&features=itemOpusStyle,opusBigCover")
        modules = payload["item"]["modules"]
        content = modules.get("module_dynamic") or {}
        major = content.get("major") or {}
        opus = major.get("opus") or {}
        draw = major.get("draw") or {}
        pics = [(bili_image_preview(url), live_sources(image))
                for image in (opus.get("pics") or draw.get("items") or [])
                if isinstance(image, dict) and isinstance(url := image.get("url") or image.get("src"), str)]
        images = tuple(url for url, _ in pics)
        summary = (opus.get("summary") or content.get("desc") or {}).get("text", "")
        title = "\n".join(part for part in (opus.get("title"), summary) if isinstance(part, str) and part)
        if images or title:
            return Media(title, (modules.get("module_author") or {}).get("name", ""), "https://www.bilibili.com/",
                         images=images, image_videos=tuple(streams for _, streams in pics))
    raise MediaError("这个B站链接没有可解析的视频或图文")


def douyin_item(page: str, item_id: str) -> dict | None:
    decoder = json.JSONDecoder()
    for match in re.finditer(r"(?:window\.)?_ROUTER_DATA\s*=\s*|<script[^>]+id=[\"'](?:RENDER_DATA|__NEXT_DATA__)[\"'][^>]*>\s*", page):
        value = page[match.end():]
        try:
            if value.startswith("%"):
                value = unquote(value.split("</script>", 1)[0])
            root, _ = decoder.raw_decode(value)
        except ValueError:
            continue
        following = [root]
        while following:
            node = following.pop()
            if isinstance(node, list):
                following.extend(node)
            elif isinstance(node, dict):
                identifier = node.get("aweme_id") or node.get("awemeId") or node.get("itemId")
                if str(identifier) == item_id and any(key in node for key in ("video", "images", "image_post_info", "imagePostInfo")):
                    return node
                following.extend(node.values())
    return None


async def douyin(client: PublicMedia, url: str, page: bytes | None) -> Media:
    match = re.search(r"/(video|note|slides)/(\d+)(?:/|$)", urlsplit(url).path)
    if not match:
        raise MediaError("这个抖音链接没有可解析的作品号")
    kind, item_id = match.groups()
    kind = "note" if kind == "slides" else kind
    item = douyin_item(page.decode("utf-8", "replace"), item_id) if page else None
    if item is None:
        _, share = await client.read(f"https://www.iesdouyin.com/share/{kind}/{item_id}/")
        item = douyin_item(share.decode("utf-8", "replace"), item_id)
    if item is None:
        raise MediaError("抖音公开分享页没有返回媒体，可能需要在客户端打开")

    referer = "https://www.douyin.com/"
    title = html.unescape(item.get("desc") or "")
    author = (item.get("author") or {}).get("nickname", "")
    gallery = item.get("image_post_info") or item.get("imagePostInfo") or {}
    photos = item.get("images") or gallery.get("images") or gallery.get("image_list") or gallery.get("imageList") or []
    images = []
    image_backups = []
    image_videos = []
    motion_flags = []
    for photo in photos:
        if not isinstance(photo, dict):
            continue
        candidates = photo_sources(photo)
        live_urls = live_sources(photo)
        if candidates or live_urls:
            first, *backups = dict.fromkeys(candidates) if candidates else ("",)
            images.append(first)
            image_backups.append(tuple(backups[:5]))
            image_videos.append(live_urls)
            motion_flags.append(any(photo.get(k) not in (None, False, "0", "false", "", {}, [])
                                    for k in ("live_photo", "livePhoto", "is_live_photo", "isLivePhoto")))
    if images:
        music = item.get("music") or {}
        track = music.get("play_url") or music.get("playUrl") or {}
        play = (item.get("video") or {}).get("play_addr") or {}
        tracks = url_values(track) + [play.get("uri")]
        return Media(
            title, author, referer,
            images=tuple(images),
            image_backups=tuple(image_backups),
            image_videos=tuple(image_videos),
            motion_flags=tuple(motion_flags),
            note_id=item_id,
            music=music_sources(tracks),
        )
    video = item.get("video") or {}
    streams = video_sources(video)
    if streams:
        return Media(
            title, author, referer,
            tuple(VideoSource(url) for url in streams),
            douyin_video_id=item_id,
        )
    raise MediaError("抖音没有返回可发送的视频或图集")


async def resolve_media(client: PublicMedia, url: str) -> Media:
    platform = share_platform(url)
    if platform == "xiaohongshu":
        from .xiaohongshu import resolve_note
        return await resolve_note(client, url)
    host = host_for(url)
    page = None
    if host in BILI_SHORT:
        url = await client.final_url(url)
    elif host == "v.douyin.com":
        url, page = await client.read(url)
    if share_platform(url) != platform:
        raise MediaError("短链接没有跳转到对应平台")
    if platform == "bilibili":
        return await bilibili(client, url)
    if platform == "douyin":
        return await douyin(client, url, page)
    raise MediaError("不支持这个分享链接")
