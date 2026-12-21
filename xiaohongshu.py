"""Public Xiaohongshu note pages. Never evaluate page scripts or use recommended notes."""
from dataclasses import replace
import json
import re

from .network import MediaError, xhs_asset, xhs_note_id
from .platforms import Media, VideoSource

HOME = "https://www.xiaohongshu.com/"
_STATE = re.compile(r"window\.__INITIAL_STATE__\s*=\s*")
_JS_TOKEN = re.compile(r'"(?:[^"\\]++|\\.)*+"|(?<!\w)undefined(?!\w)')


def _dict(obj):
    return obj if isinstance(obj, dict) else {}


def _list(obj):
    return obj if isinstance(obj, list) else []


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _extract(page, note_id):
    for match in list(_STATE.finditer(page))[:4]:
        raw = page[match.end():].partition("</script>")[0]
        raw = _JS_TOKEN.sub(lambda m: "null" if m[0] == "undefined" else m[0], raw)
        try:
            state = _dict(json.JSONDecoder().raw_decode(raw)[0])
        except (ValueError, RecursionError):
            continue
        mobile = _dict(_dict(state.get("noteData")).get("data")).get("noteData")
        details = _dict(_dict(state.get("note")).get("noteDetailMap"))
        desktop = _dict(details.get(note_id)).get("note")
        for note in (mobile, desktop):
            if _text(_dict(note).get("noteId")).lower() == note_id:
                return note
    raise MediaError("小红书未返回这篇笔记的公开内容，请打开原链接查看")


def _assets(values):
    found = {}
    for url in values:
        if not isinstance(url, str):
            continue
        if url.startswith("//"):
            url = "https:" + url
        elif url.startswith("http://"):
            url = "https://" + url[7:]
        if xhs_asset(url):
            found[url] = None
    return tuple(found)[:8]


def _videos(stream):
    urls = []
    for codec in ("h264", "h265"):
        for entry in _list(_dict(stream).get(codec))[:8]:
            item = _dict(entry)
            if _text(item.get("format")).lower() not in ("", "mp4"):
                continue
            urls.extend([item.get("masterUrl"), *_list(item.get("backupUrls"))[:3]])
    return _assets(urls)


def parse_note(note, note_id):
    title, desc = _text(note.get("title")), _text(note.get("desc"))
    desc = re.sub(r"#([^#\n]{1,50})\[话题\]#", r"#\1", desc)
    preview = (title, desc if desc != title else "")
    caption = "\n".join(dict.fromkeys(filter(None, [title, desc]))) or "小红书笔记"
    user = _dict(note.get("user"))
    author = _text(user.get("nickname")) or _text(user.get("nickName"))
    video = _dict(note.get("video"))
    streams = _videos(_dict(video.get("media")).get("stream") or video.get("stream"))
    if streams:
        return Media(caption, author, HOME, videos=tuple(VideoSource(v) for v in streams), xhs_text=preview)
    if note.get("type") == "video":
        raise MediaError("小红书没有提供可播放的视频，请打开原笔记查看")
    photos, backups, clips, flags = [], [], [], []
    for item in _list(note.get("imageList"))[:100]:
        image = _dict(item)
        info = _list(image.get("infoList"))
        urls = _assets([image.get("urlDefault"), image.get("url"),
                        *(_dict(entry).get("url") for entry in info[:8]), image.get("urlPre")])
        motion = _videos(image.get("stream"))
        if not urls and not motion:
            continue
        photos.append(urls[0] if urls else "")
        backups.append(urls[1:])
        clips.append(motion)
        flags.append(image.get("livePhoto") is True or bool(motion))
    if not photos:
        raise MediaError("这篇小红书笔记没有可公开读取的图片或视频")
    return Media(caption, author, HOME, images=tuple(photos), image_backups=tuple(backups),
                 image_videos=tuple(clips), motion_flags=tuple(flags), xhs_text=preview)


async def resolve_note(client, url):
    expected = xhs_note_id(url)
    final, page = await client.read("https://" + url.split("://", 1)[1])
    note_id = xhs_note_id(final)
    if not note_id or expected and expected != note_id:
        raise MediaError("小红书分享链接未指向原笔记")
    media = parse_note(_extract(page.decode("utf-8", "replace"), note_id), note_id)
    return replace(media, xhs_page=final, xhs_html=page)
