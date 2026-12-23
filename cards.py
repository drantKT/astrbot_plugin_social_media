import html
import json
import re
from dataclasses import dataclass
from itertools import islice
from urllib.parse import parse_qsl, unquote, urlsplit

from .network import BILI_SHORT, host_for, share_platform, x_post_id


SHARE_URL = re.compile(r"""https?://[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~:@;(),\[\]-]+""")
MAX_STRING = 16_384
MAX_DEPTH = 10
ROUTE_KEYS = {"bvid", "aid", "avid", "awemeid", "itemid", "modalid", "id", "dynamicid", "opusid"}
STRUCTURE_KEYS = ROUTE_KEYS | {
    "app", "appid", "appname", "meta", "detail1", "path", "pagepath",
    "url", "jumpurl", "pcjumpurl", "webpageurl", "qqdocurl", "shareurl", "link", "sourceurl",
}
KNOWN_APPS = {"com.tencent.miniapp_01", "com.tencent.structmsg", "com.tencent.multimsg", "com.tencent.tuwen.lua"}
BRANDS = {"哔哩哔哩": "bilibili", "bilibili": "bilibili", "抖音": "douyin", "douyin": "douyin", "小红书": "xiaohongshu"}


@dataclass
class Card:
    links: list[str]
    platforms: set[str]
    keys: set[str]
    app: str


def key_name(value):
    return value.lower().replace("_", "").replace("-", "")


def decoded(value):
    for _ in range(2):
        next_value = html.unescape(unquote(value))
        if next_value == value:
            break
        value = next_value
    return value


def card_fields(node):
    pending = [("", node, 0)]
    for _ in range(512):
        if not pending:
            break
        key, value, depth = pending.pop()
        if depth > MAX_DEPTH:
            continue
        if isinstance(value, dict):
            pending.extend((key_name(k), child, depth + 1) for k, child in islice(value.items(), 96) if isinstance(k, str))
        elif isinstance(value, list):
            pending.extend((key, child, depth + 1) for child in value[:96])
        elif isinstance(value, str) and len(value) <= MAX_STRING:
            yield key, value
            candidate = value.strip()
            if not candidate.startswith(("{", "[")):
                candidate = decoded(candidate)
            if candidate.startswith(("{", "[")):
                try:
                    pending.append((key, json.loads(candidate), depth + 1))
                except (ValueError, RecursionError):
                    continue
        elif isinstance(value, int) and not isinstance(value, bool):
            yield key, str(value)


def text_links(value):
    value = re.sub(r"[,;](?=https?://)", " ", value[:MAX_STRING])
    for match in SHARE_URL.finditer(value):
        url = match[0].rstrip(".,;!?)]}")
        if post_id := x_post_id(url):
            yield f"https://x.com/i/status/{post_id}"
        elif share_platform(url):
            yield url


def parsed_params(query):
    try:
        return [(key_name(key), value) for key, value in parse_qsl(query, max_num_fields=32)]
    except ValueError:
        return []


def x_lookup_link(canonical, texts):
    """Keep the stable ID for deduplication, recover only a validated author for lookup."""
    pid = x_post_id(canonical)
    if not pid:
        return canonical
    for text in texts:
        for match in SHARE_URL.finditer(text[:MAX_STRING]):
            link = match[0].rstrip(".,;!?)]}")
            if x_post_id(link) == pid:
                handle = urlsplit(link).path.split("/")[1]
                if handle.lower() != "i" and re.fullmatch(r"[A-Za-z0-9_]{1,15}", handle):
                    return f"https://x.com/{handle}/status/{pid}"
    return canonical


def is_media_link(link):
    if share_platform(link) == "xiaohongshu":
        return True
    if x_post_id(link):
        return True
    parts = urlsplit(link)
    path = parts.path.rstrip("/")
    if parts.hostname in (*BILI_SHORT, "v.douyin.com"):
        return bool(path)
    if parts.hostname == "t.bilibili.com":
        return bool(re.fullmatch(r"/[0-9]+", path))
    return bool(re.search(r"/(?:video|note|slides|opus|dynamic)/[A-Za-z0-9]+$", path))


def inspect_card(node):
    fields = list(card_fields(node))
    keys = {key for key, _ in fields if key in STRUCTURE_KEYS}
    app = next((value for key, value in fields if key == "app" and value in KNOWN_APPS), "unknown")
    direct = {}
    platforms = set()
    routes = []
    ids = {}
    for key, raw in fields:
        value = decoded(raw).strip()
        if key == "appid" and value == "1109937557":
            platforms.add("bilibili")
        if key in {"title", "appname", "tag", "source", "sourcename"} and value.lower() in BRANDS:
            platforms.add(BRANDS[value.lower()])
        if key in ROUTE_KEYS:
            ids.setdefault(key, value)
        if key in {"title", "desc", "summary", "prompt"}:
            continue
        for link in (list(text_links(raw)) or list(text_links(value))):
            platform = share_platform(link)
            platforms.add(platform)
            if is_media_link(link):
                direct.setdefault(platform, link)
        wrapper = raw if host_for(raw) == "m.q.qq.com" else value
        if host_for(wrapper) == "m.q.qq.com":
            for param, part in parsed_params(urlsplit(wrapper).query):
                if param == "appid" and part == "1109937557":
                    platforms.add("bilibili")
                if param in {"path", "pagepath"}:
                    routes.append(decoded(part))
                elif param in ROUTE_KEYS:
                    ids.setdefault(param, part)
                elif param in STRUCTURE_KEYS:
                    for link in text_links(decoded(part)):
                        platform = share_platform(link)
                        platforms.add(platform)
                        if is_media_link(link):
                            direct.setdefault(platform, link)
        elif value.lstrip("/").startswith("pages/"):
            routes.append(value.lstrip("/"))

    for route in routes:
        path, _, query = route.partition("?")
        route_ids = dict(parsed_params(query))
        if re.fullmatch(r"pages/(?:video|bangumi)/[^?#]+", path):
            if re.fullmatch(r"BV[0-9A-Za-z]{10}", route_ids.get("bvid", "")):
                platforms.add("bilibili")
            for key in ("bvid", "aid", "avid"):
                if key in route_ids:
                    ids.setdefault(key, route_ids[key])
        elif re.fullmatch(r"pages/(?:opus|dynamic)/[^?#]+", path):
            if opus_id := route_ids.get("id") or ids.get("id"):
                ids.setdefault("opusid", opus_id)
        elif re.fullmatch(r"pages/(?:note|slides)/[^?#]+", path):
            for key in ("awemeid", "itemid", "modalid"):
                if key in route_ids:
                    ids.setdefault(key, route_ids[key])
            ids.setdefault("noteroute", "1")

    if "bilibili" in platforms and "bilibili" not in direct:
        bvid = ids.get("bvid", "")
        aid = ids.get("aid") or ids.get("avid") or ""
        opus = ids.get("opusid") or ids.get("dynamicid") or ""
        if re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid):
            direct["bilibili"] = f"https://www.bilibili.com/video/{bvid}"
        elif re.fullmatch(r"(?:av)?[1-9][0-9]{0,18}", aid):
            direct["bilibili"] = f"https://www.bilibili.com/video/av{aid.removeprefix('av')}"
        elif re.fullmatch(r"[1-9][0-9]{0,19}", opus):
            direct["bilibili"] = f"https://www.bilibili.com/opus/{opus}"
    if "douyin" in platforms and "douyin" not in direct:
        item = ids.get("awemeid") or ids.get("itemid") or ids.get("modalid") or ""
        if re.fullmatch(r"[1-9][0-9]{14,19}", item):
            kind = "note" if "noteroute" in ids else "video"
            direct["douyin"] = f"https://www.douyin.com/{kind}/{item}"
    return Card(list(direct.values()), platforms, keys, app)
