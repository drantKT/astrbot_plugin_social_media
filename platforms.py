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


def url_values(item):
    if not isinstance(item, dict):
        return []
    values = item.get("url_list") or item.get("urlList") or []
    return [url for url in values if isinstance(url, str) and url] if isinstance(values, list) else []


def live_sources(photo):
    """Collect playback alternatives without treating cover URLs as video."""
    found = []
    def collect(value, depth=0):
        if depth > 7:
            return
        if isinstance(value, str) and value.startswith(("https://", "//")):
            found.append(as_https(value))
        elif isinstance(value, list):
            for entry in value[:8]:
                collect(entry, depth + 1)
        elif isinstance(value, dict):
            collect(url_values(value), depth + 1)
            for name in ("play_addr", "playAddr", "play_url", "playUrl", "url", "video",
                         "video_info", "videoInfo", "bit_rate", "bitRate", "play_addr_h264"):
                if name in value:
                    collect(value[name], depth + 1)
    for name in ("video", "video_info", "videoInfo", "live_photo", "livePhoto", "live_url",
                 "liveUrl", "video_url", "videoUrl", "live_photo_video", "livePhotoVideo"):
        collect(photo.get(name))
    return tuple(sorted(dict.fromkeys(found), key=lambda u: not is_douyin_play(u))[:4])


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


def dash_sources(dash):
    audio = next((url for item in dash.get("audio", []) if (url := stream_url(item))), "")
    if not audio:
        return []
    videos = sorted(dash.get("video", []), key=lambda item: item.get("bandwidth", 0), reverse=True)
    return [
        VideoSource(url, audio) for item in videos
        if item.get("codecs", "").startswith("avc1") and (url := stream_url(item))
    ]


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
        videos = []
        try:
            direct = await bili_api(client, "x/player/playurl", f"{quality_query}&qn=32&fnval=1")
            files = direct.get("durl") or []
            if len(files) == 1 and str(direct.get("format", "")).startswith("mp4") and files[0].get("url"):
                videos.append(VideoSource(files[0]["url"]))
        except (MediaError, aiohttp.ClientError, TimeoutError):
            pass
        try:
            adaptive = await bili_api(client, "x/player/playurl", f"{query}&cid={cid}&qn=80&fnval=16&fourk=0")
            videos.extend(dash_sources(adaptive.get("dash") or {}))
        except (MediaError, aiohttp.ClientError, TimeoutError):
            if not videos:
                raise
        if not videos:
            raise MediaError("B站没有返回可发送的视频流")
        return Media(info.get("title", ""), (info.get("owner") or {}).get("name", ""), "https://www.bilibili.com/", tuple(videos[:5]))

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
        candidates = url_values(photo) or url_values(photo.get("display_image") or photo.get("displayImage"))
        live_urls = live_sources(photo)
        if candidates or live_urls:
            first, *backups = dict.fromkeys(candidates) if candidates else ("",)
            images.append(first)
            image_backups.append(tuple(backups[:2]))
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
    original = url_values(video.get("play_addr") or video.get("playAddr"))
    renditions = sorted(
        (entry for entry in (video.get("bit_rate") or []) if isinstance(entry, dict)),
        key=lambda entry: entry.get("bit_rate") if isinstance(entry.get("bit_rate"), int) else 0,
        reverse=True,
    )
    streams = [
        url for rendition in renditions
        for url in url_values(rendition.get("play_addr"))[:1]
    ]
    playback = next((url for url in original if is_douyin_play(url)), None)
    if playback:
        streams = [url for url in streams if is_douyin_play(url)]
        # Keep the same video ID and query. The share rendition remains a fallback.
        preferred = urlsplit(playback)._replace(path="/aweme/v1/play/").geturl()
        original = [preferred, playback, *original]
    if original or streams:
        return Media(
            title, author, referer,
            tuple(VideoSource(url) for url in dict.fromkeys(original + streams)),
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
