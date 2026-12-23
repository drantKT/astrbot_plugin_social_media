import asyncio
from . import media_jobs
import hashlib
from uuid import uuid4
from .x_diagnostics import describe, trace
from .network import x_post_id
import json
import logging
from logging.handlers import RotatingFileHandler
import re
import shutil
import sys
from urllib.parse import urlsplit
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path

import aiohttp
from aiocqhttp.exceptions import ActionFailed
from aiocqhttp.exceptions import Error as OneBotError
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import At, AtAll, Image, Json, Node, Nodes, Plain, Reply, Video
from astrbot.api.star import Context, Star, StarTools
from .routing import QUOTED_RETRY, Route, media_route, recent_media_request

from .cards import MAX_STRING, inspect_card, text_links, x_lookup_link
from .network import (
    METADATA_TIMEOUT, SMALL_MEDIA_BYTES, MediaError, PublicMedia, PublicResolver, TooLarge,
    douyin_guest_client, share_platform, transient, is_douyin_video_cdn, is_douyin_play,
)
from .platforms import resolve_media, music_sources
from .x_posts import compose_x, alternate_clip
from .share_intent import share_decision
from .xhs_preview import NoteChain, format_note


PLUGIN_NAME = "astrbot_plugin_social_media"
MIB = 1024 * 1024
EMPTY_REFERENCE = re.compile(r"^(?:请|帮我|麻烦)?(?:解析|下载|提取|保存|打开|看看|看下|瞅瞅)(?:一下)?(?:这?[个条张])?(?:链接|卡片|视频|图文|图集)?[。！!？?\s]*$")
TEMP_RETENTION = 15 * 60
RECENT_SHARE_TTL = 120
LIVE_GIF_LIMIT = 5 * MIB
SHORT_JOB_SECONDS = 80
SHORT_SEND_SECONDS = 35
GALLERY_IMAGE_LIMIT = 60
GALLERY_DOWNLOAD_BYTES = 32 * MIB
DOUYIN_GALLERY_CAP = 200 * MIB
PICTURE_LIMIT = 12 * MIB
LIVE_LIMIT = 16 * MIB
GALLERY_JOB_SECONDS = 180
GALLERY_FORWARD_MIN = 4
GALLERY_IMAGES_PER_NODE = 3
_DIAG_LOGGER = None


class RefreshVideo(MediaError):
    """All available sources failed with a recoverable error."""


def network_reason(exc):
    if isinstance(exc, TimeoutError):
        return "视频下载超时"
    if isinstance(exc, aiohttp.ClientResponseError):
        return f"视频服务器请求失败（HTTP {exc.status}）"
    if isinstance(exc, aiohttp.ClientSSLError):
        return "视频服务器安全连接失败"
    if isinstance(exc, aiohttp.ClientPayloadError):
        return "视频传输中断，文件不完整"
    if isinstance(exc, aiohttp.ClientConnectorDNSError):
        return "暂时无法解析视频服务器地址"
    return "视频服务器连接失败，请稍后再试"


def _get_diag_logger():
    global _DIAG_LOGGER
    if _DIAG_LOGGER is not None:
        return _DIAG_LOGGER
    diag = logging.getLogger(f"{PLUGIN_NAME}.diag")
    diag.setLevel(logging.INFO)
    diag.propagate = False
    if not diag.handlers:
        log_path = StarTools.get_data_dir(PLUGIN_NAME) / "social_media.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(log_path, maxBytes=1024 * 1024, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        diag.addHandler(handler)
    _DIAG_LOGGER = diag
    return diag


def _diag(level: str, message: str, *args) -> None:
    if trace.get():
        message = trace.get() + " " + message
    getattr(logger, level)(message, *args)
    try:
        getattr(_get_diag_logger(), level)(message, *args)
    except OSError:
        pass


def scan_share(messages, quoted=False):
    links = {}
    platform_card_missing = False
    for part in messages:
        if isinstance(part, Plain):
            links.update(dict.fromkeys(text_links(part.text)))
        elif isinstance(part, Json):
            card = inspect_card(part.data)
            links.update(dict.fromkeys(card.links))
            if not card.links:
                platform_card_missing |= bool(card.platforms)
                _diag(
                    "info",
                    "群聊媒体卡片未匹配（引用=%s，app=%s，平台=%s，结构键=%s）",
                    quoted, card.app, ",".join(sorted(card.platforms)), ",".join(sorted(card.keys)),
                )
    return list(links), platform_card_missing


def select_links(messages):
    direct, missing_card = scan_share(messages)
    if direct:
        return direct, False
    replies = [part for part in messages if isinstance(part, Reply)]
    quoted = {}
    for reply in replies:
        links, missing = scan_share(reply.chain or [], quoted=True)
        quoted.update(dict.fromkeys(links))
        missing_card |= missing
    text = "".join(part.text for part in messages if isinstance(part, Plain)).strip()
    missing = any(not reply.chain for reply in replies) and (
        not text or bool(EMPTY_REFERENCE.fullmatch(text) or QUOTED_RETRY.fullmatch(text)))
    return list(quoted), missing or missing_card


def x_forward_state(messages, group, bot, anchor, resource):
    """History includes local sends. It can veto a retry, never prove delivery."""
    covered = False
    uncertain = False
    matched = None
    for msg in messages:
        if not isinstance(msg, dict) or str(msg.get("group_id")) != group:
            return "unknown"
        if anchor and str(msg.get("message_id")) == anchor:
            covered = True
        sender = msg.get("user_id") or (msg.get("sender") or {}).get("user_id")
        if not sender:
            return "unknown"
        if str(sender) != bot:
            continue
        segments = msg.get("message")
        if not isinstance(segments, list):
            return "unknown"
        for part in segments:
            data = part.get("data") or {}
            if part.get("type") == "forward":
                rid = data.get("id")
            elif part.get("type") == "json":
                card = data.get("data")
                if isinstance(card, str):
                    card = json.loads(card)
                if card.get("app") != "com.tencent.multimsg":
                    continue
                rid = card.get("meta", {}).get("detail", {}).get("resid")
            else:
                continue
            if rid == resource:
                # NapCat maps message_seq to a local ID, real_seq to QQ's msgSeq.
                seq = str(msg.get("real_seq", "")).strip()
                if matched is not None or not seq.isdecimal() or not msg.get("message_id"):
                    return "unknown"
                matched = ("local_only" if seq == "0" else "sequenced",
                           str(msg["message_id"]), seq)
                continue
            # Other recent forwards can be opaque message IDs instead of resource IDs.
            if int(msg.get("time") or 0) >= time.time() - 180 or not msg.get("time"):
                uncertain = True
    if not covered:
        return "unknown"
    if matched:
        return matched
    return "unknown" if uncertain else "absent"


def log_x_failure(stage, exc):
    result = exc.result
    detail = str(result.get("wording") or result.get("message") or result.get("msg") or "")
    category = ("卡片发送" if "res_id" in detail else
                "超时" if re.search(r"timeout|超时", detail, re.I) else
                "上传" if re.search(r"upload|上传", detail, re.I) else "其他")
    match = re.search(r"res_id[：:]\s*([A-Za-z0-9+/_=-]{8,512})", detail)
    rid = hashlib.sha256(match[1].encode()).hexdigest()[:16] if match else "-"
    _diag("info", "X 合并转发失败（阶段=%s，类别=%s，返回码=%s，rid=%s）",
          stage, category, result.get("retcode", "-"), rid)


async def preview_notice(bot, group, self_id, chain, url):
    """One last merged notice only. Never report a preview as successful video delivery."""
    preview = chain.chain[0]
    content = [preview] if isinstance(preview, Image) else []
    label = "预览和链接" if content else "文字提示"
    content.append(Plain(f"媒体未确认送达，点这里查看原帖。\n{url}"))
    notice = Nodes(nodes=[Node(uin=self_id, name="群聊媒体解析", content=content)])
    try:
        async with asyncio.timeout(15):
            payload = await notice.to_dict()
            result = await bot.call_action("send_group_forward_msg", group_id=int(group),
                                           self_id=int(self_id), **payload)
        mid = str(result.get("message_id", "")) if isinstance(result, dict) else ""
        confirmed = bool(re.fullmatch(r"-?[1-9][0-9]*", mid))
        _diag("info", "X 合并兜底（类型=%s，有消息编号=%s，完整媒体未确认）", label, confirmed)
    except ActionFailed as exc:
        log_x_failure(label, exc)
    except (OneBotError, TimeoutError, OSError, ValueError, TypeError) as exc:
        _diag("info", "X 合并兜底未确认（类型=%s，异常=%s）", label, type(exc).__name__)


def compact_x_bundle(chain, url, self_id, clip=None):
    """Keep the post and media inside one forward without the rendered screenshot."""
    parts = list(chain.chain)
    if len(parts) < 2 or not isinstance(parts[0], Image):
        return None
    if not all(isinstance(item, (Image, Video)) for item in parts[1:]):
        return None
    caption = getattr(chain, "caption", "") or ""
    if not caption or len(caption) > 700:
        caption = (caption[:600] + "…\n" if caption else "") + url
    content = [Plain(caption)]
    groups = [content]
    for part in parts[1:]:
        if isinstance(part, Video):
            groups.append([clip if clip is not None and len(parts) == 2 else part])
            content = None
        else:
            if content is None:
                content = []
                groups.append(content)
            content.append(part)
    return Nodes(nodes=[Node(uin=self_id, name="群聊媒体解析", content=row) for row in groups])


def conflicting_seq(rows, state, self_id):
    return any(str(row.get("real_seq")) == state[2]
               and str(row.get("user_id") or (row.get("sender") or {}).get("user_id") or "")
               not in ("", self_id) for row in rows)


async def recover_x_forward(event, exc, bundle, url, plugin, chain):
    log_x_failure("首次", exc)
    result = exc.result
    reason = str(result.get("wording") or result.get("message") or result.get("msg") or "")
    match = re.search(r"发送转发消息[（(]\s*res_id[：:]\s*([A-Za-z0-9+/_=-]{8,512})[）)]?\s*失败", reason)
    bot = getattr(event, "bot", None)
    if not match or bot is None:
        _diag("info", "X 合并转发未取得资源编号（返回码=%s）", result.get("retcode"))
        return False
    resource = match[1]
    group, self_id = str(event.get_group_id()), str(event.get_self_id())
    anchor = str(getattr(getattr(event, "message_obj", None), "message_id", "") or "")
    previous = None
    try:
        for delay in (2, 6):
            await asyncio.sleep(delay)
            async with asyncio.timeout(5):
                history = await bot.call_action("get_group_msg_history", group_id=int(group),
                                                self_id=int(self_id), count=30, disable_get_url=True,
                                                parse_mult_msg=False)
            state = x_forward_state(history["messages"], group, self_id, anchor, resource)
            _diag("info", "X 合并转发回查（%s）", state[0] if isinstance(state, tuple) else state)
            # An explicit NapCat failure can leave a stable local row with a
            # positive msgSeq. A new or changing row may be a late delivery.
            if state == "unknown" or (previous is not None and previous != state):
                _diag("info", "X 回查记录不全或发生变化，停止补发")
                return False
            previous = state
        if isinstance(state, tuple) and state[0] == "sequenced":
            if not conflicting_seq(history["messages"], state, self_id):
                _diag("info", "X 转发有独立序列号，不冒险重复投递")
                return False
        try:
            async with asyncio.timeout(6):
                existing = await bot.call_action("get_forward_msg", self_id=int(self_id), id=resource)
        except ActionFailed as lookup:
            detail = str(lookup.result.get("wording") or lookup.result.get("message") or "")
            if "找不到相关的聊天记录" not in detail:
                log_x_failure("读取原转发", lookup)
                return False
            _diag("info", "X 原转发无法取回（返回码=%s）", lookup.result.get("retcode"))
        else:
            nodes = existing.get("messages") or []
            # Readability only proves upload. Do not retry if the group sequence is unique.
            if not (isinstance(state, tuple) and state[0] == "sequenced" and nodes
                    and len(chain.chain) > 1 and isinstance(chain.chain[0], Image)):
                return False
            _diag("info", "X 转发资源可读，复核群消息序号")
        clip = None
        if isinstance(chain.chain[-1], Video):
            try:
                async with asyncio.timeout(30):
                    clip = await alternate_clip(plugin, chain, url)
            except (TimeoutError, MediaError, OSError, aiohttp.ClientError) as download_error:
                _diag("info", "X 备用清晰度不可用（%s）", type(download_error).__name__)
        if clip is not None and trace.get():
            await describe(clip, Path(chain.chain[-1].path).parent, plugin, run_tool, _diag, "retry-video")
        compact = compact_x_bundle(chain, url, self_id, clip)
        if compact is not None:
            bundle = compact
        elif clip is not None:
            bundle = Nodes(nodes=[Node(uin=self_id, name="群聊媒体解析", content=[part])
                                  for part in (chain.chain[0], clip)])
        payload = await bundle.to_dict()
        # A delayed upload can succeed while preparing a different rendition.
        # Re-check the exact same resource just before posting another full card.
        if compact is not None or clip is not None:
            await asyncio.sleep(3)
            async with asyncio.timeout(5):
                latest = await bot.call_action("get_group_msg_history", group_id=int(group),
                                               self_id=int(self_id), count=30, disable_get_url=True,
                                               parse_mult_msg=False)
            rows = latest["messages"]
            if (x_forward_state(rows, group, self_id, anchor, resource) != state
                    or (isinstance(state, tuple) and state[0] == "sequenced"
                        and not conflicting_seq(rows, state, self_id))):
                _diag("info", "X 补发前记录变化，停止重发")
                return False
        _diag("info", "X 合并补发 1/1（文字首条=%s，备用视频=%s）", compact is not None, clip is not None)
        try:
            receipt = await bot.call_action("send_group_forward_msg", group_id=int(group),
                                            self_id=int(self_id), **payload)
        except ActionFailed as retry_error:
            log_x_failure("重新上传", retry_error)
            if len(payload["messages"]) > 1 or compact is not None:
                await preview_notice(bot, group, self_id, chain, url)
            return False
        message_id = str(receipt.get("message_id", "")) if isinstance(receipt, dict) else ""
        ok = bool(re.fullmatch(r"-?[1-9][0-9]*", message_id))
        _diag("info", "X 完整合并转发补发（确认=%s）", ok)
        return ok
    except (OneBotError, TimeoutError, OSError, ValueError, TypeError, AttributeError, KeyError) as error:
        _diag("info", "X 合并转发回查或补发未确认（%s）", type(error).__name__)
        return False


async def refetch_share(event, reply=None):
    message_id = str(reply.id if reply else getattr(getattr(event, "message_obj", None), "message_id", ""))
    group_id = str(event.get_group_id())
    bot = getattr(event, "bot", None)
    if bot is None or not group_id.isdecimal() or not re.fullmatch(r"-?[0-9]{1,20}", message_id):
        return []
    try:
        async with asyncio.timeout(3):
            result = await bot.call_action("get_msg", message_id=int(message_id), self_id=int(event.get_self_id()))
    except (OneBotError, TimeoutError, OSError, ValueError, TypeError, RuntimeError):
        _diag("info", "群聊媒体引用补拉失败（OneBot 请求未完成）")
        return []
    if (
        not isinstance(result, dict)
        or str(result.get("group_id")) != group_id
        or result.get("message_type", "group") != "group"
        or str(result.get("message_id", message_id)) != message_id
        or (reply is None and (str(result.get("message_id")) != message_id
                               or str(result.get("user_id")) != str(event.get_sender_id())))
        or not isinstance(result.get("message"), list)
    ):
        _diag("info", "群聊媒体引用补拉未找到可核验的同群消息")
        return []
    parts = []
    for segment in result["message"][:40]:
        if not isinstance(segment, dict) or not isinstance(data := segment.get("data"), dict):
            continue
        if segment.get("type") == "json":
            card = data.get("data")
            if isinstance(card, dict) or isinstance(card, str) and len(card) <= MAX_STRING:
                try:
                    parts.append(Json(data=card))
                except (ValueError, RecursionError):
                    continue
        elif segment.get("type") == "text" and isinstance(text := data.get("text"), str):
            parts.append(Plain(text[:MAX_STRING]))
    links, _ = scan_share(parts, quoted=True)
    _diag("info", "群聊媒体引用补拉完成（媒体链接=%s，卡片=%s）", bool(links), any(isinstance(p, Json) for p in parts))
    return links


def short_text(value, limit):
    return str(value or "").strip()[:limit]


def is_animated_webp(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            header = stream.read(4096)
        return header.startswith(b"RIFF") and header[8:12] == b"WEBP" and b"ANIM" in header
    except OSError:
        return False


def animated_gif(path):
    try:
        from PIL import Image as PILImage
        if not 0 < path.stat().st_size <= LIVE_GIF_LIMIT:
            return False
        with PILImage.open(path) as img:
            return img.format == "GIF" and img.is_animated
    except (OSError, ValueError, ImportError, EOFError):
        return False


def webp_to_gif(source: Path, target: Path) -> bool:
    try:
        from PIL import Image as PILImage
    except ImportError:
        return False
    try:
        with PILImage.open(source) as img:
            if not getattr(img, "is_animated", False) or getattr(img, "n_frames", 1) <= 1:
                return False
            frames = []
            durations = []
            for idx in range(min(img.n_frames, 150)):
                img.seek(idx)
                frame = img.convert("RGBA")
                if max(frame.size) > 640:
                    frame.thumbnail((640, 640))
                frames.append(frame)
                durations.append(max(20, int(img.info.get("duration", 80))))
            if len(frames) <= 1:
                return False
            frames[0].save(
                target, format="GIF", save_all=True, append_images=frames[1:],
                duration=durations, loop=0, disposal=2, optimize=True,
            )
        return animated_gif(target)
    except Exception:
        target.unlink(missing_ok=True)
        return False


def image_extension(path):
    with path.open("rb") as stream:
        header = stream.read(16)
    if header.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return ".webp"
    raise MediaError("平台没有返回可发送的图片格式")


async def run_tool(*args, cwd=None):
    process = await asyncio.create_subprocess_exec(
        *args, cwd=cwd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout, _ = await process.communicate()
    except asyncio.CancelledError:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()
        raise
    if process.returncode:
        raise MediaError("视频文件无法合并或读取")
    return stdout


@dataclass
class MediaJob:
    sender: str
    url: str
    started: float
    uploading: bool = False
    task: asyncio.Task | None = None
    outcome: str = "未确认完成"
    ticket: media_jobs.Ticket | None = None
    group_lock: asyncio.Lock | None = None


def gallery_budget(media, max_images):
    count = min(max_images, len(media.images))
    live = sum(bool(urls) for urls in media.image_videos[:count])
    size = (count - live) * PICTURE_LIMIT + live * LIVE_LIMIT
    return min(DOUYIN_GALLERY_CAP, max(GALLERY_DOWNLOAD_BYTES, size))


def merge_motion(media, slides):
    videos = list(media.image_videos)
    for images, video in slides:
        if not is_douyin_video_cdn(video):
            continue
        paths = [urlsplit(u).path for u in images]
        for index, url in enumerate(media.images):
            token = urlsplit(url).path.rsplit("/", 1)[-1].split("~")[0]
            if len(token) >= 16 and any(p.split("~")[0].endswith("/" + token) for p in paths):
                videos[index] = tuple(dict.fromkeys((*videos[index], video)))
    return replace(media, image_videos=tuple(videos))


async def rendered_motion(media):
    script = Path.cwd() / "tools" / "douyin_motion.py"
    if not script.is_file() or not re.fullmatch(r"[0-9]{1,20}", media.note_id):
        return media
    try:
        async with asyncio.timeout(100):
            result = json.loads(await run_tool(sys.executable, str(script), media.note_id))
        if isinstance(result, list):
            result = {"slides": result}
        if isinstance(result, dict) and isinstance(result.get("slides"), list):
            media = merge_motion(media, result["slides"])
            if any(media.image_videos):
                media = replace(media, music=music_sources((*media.music, *result.get("music", []))))
            _diag("info", "抖音网页实况核对完成（匹配流数=%s）", sum(map(bool, media.image_videos)))
        else:
            _diag("info", "抖音网页实况未完成（%s）", result.get("error"))
    except (MediaError, TimeoutError, OSError, ValueError, TypeError, AttributeError) as exc:
        _diag("info", "抖音网页实况核对失败（%s）", type(exc).__name__)
    return media


class SocialMediaPlugin(Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        config = config or {}
        self.tools_dir = Path(config.get("ffmpeg_dir", "tools/ffmpeg/bin")).resolve()
        self.saved_downloads = Path.cwd().resolve() / "downloads"
        self.x_public_fallback = config.get("x_public_fallback", True)
        self.video_limit = min(100, max(1, config.get("video_limit_mib", 20))) * MIB
        self.large_download_seconds = max(20, min(180, config.get("large_download_seconds", 150)))
        self.large_job_seconds = max(SHORT_JOB_SECONDS, min(300, config.get("large_job_seconds", 210)))
        self.large_send_seconds = max(SHORT_SEND_SECONDS, min(175, config.get("large_send_seconds", 150)))
        self.max_images = min(GALLERY_IMAGE_LIMIT, max(1, config.get("max_images", GALLERY_IMAGE_LIMIT)))
        self.root = StarTools.get_data_dir(PLUGIN_NAME) / "uploads"
        self.jobs: dict[tuple[tuple[str, str], str], MediaJob] = {}
        self._slots = asyncio.Semaphore(2)
        self.closing = False
        self.active_paths = set()
        self.recent_shares = {}
        self.session = None
        self.resolver = None
        self.sweeper = None

    async def initialize(self):
        self.root.mkdir(parents=True, exist_ok=True)
        self.resolver = PublicResolver()
        connector = aiohttp.TCPConnector(resolver=self.resolver, use_dns_cache=False, limit=12)
        self.session = aiohttp.ClientSession(
            connector=connector, trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
            timeout=METADATA_TIMEOUT,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"},
        )
        self.sweeper = asyncio.create_task(self.sweep())
        _diag("info", "群聊媒体解析已加载，自动处理小红书、B站、抖音和 X 直接分享")

    async def terminate(self):
        self.closing = True
        tasks = [job.task for job in self.jobs.values() if job.task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.jobs.clear()
        if self.sweeper:
            self.sweeper.cancel()
            await asyncio.gather(self.sweeper, return_exceptions=True)
        if self.session:
            await self.session.close()
        if self.resolver:
            await self.resolver.close()

    async def sweep(self):
        while True:
            for path in self.root.glob("media-*"):
                if path in self.active_paths or path.is_symlink():
                    continue
                try:
                    if path.is_dir() and time.time() - path.stat().st_mtime > TEMP_RETENTION:
                        shutil.rmtree(path)
                except OSError:
                    _diag("warning", "群聊媒体临时目录清理失败，将在下一轮重试")
            await asyncio.sleep(60)

    def executable(self, stem):
        for name in (stem + ".exe", stem):
            local = self.tools_dir / name
            if local.is_file():
                return str(local)
        return shutil.which(stem)

    async def x_cover(self, part, work):
        path = getattr(part, "path", None)
        tool = self.executable("ffmpeg")
        if not tool or not path or not Path(path).resolve().is_relative_to(work.resolve()):
            return None
        try:
            async with asyncio.timeout(3):
                data = await run_tool(tool, "-v", "error", "-protocol_whitelist", "file",
                                      "-i", str(path), "-frames:v", "1", "-an", "-vf",
                                      "scale=1024:650:force_original_aspect_ratio=decrease",
                                      "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "3", "pipe:1")
            if data.startswith(b"\xff\xd8\xff") and len(data) < 1024 * 1024:
                return data
        except (OSError, TimeoutError, MediaError):
            pass
        return None

    def saved_douyin_video(self, media):
        if not re.fullmatch(r"[0-9]{1,20}", media.douyin_video_id):
            return None
        root = self.saved_downloads
        path = root / f"douyin-{media.douyin_video_id}.mp4"
        try:
            if root.resolve() != root or path.is_symlink() or not path.is_file():
                return None
            if path.resolve().parent != root or not 8 <= path.stat().st_size <= self.video_limit:
                return None
            with path.open("rb") as stream:
                if stream.read(8)[4:] != b"ftyp":
                    return None
        except OSError:
            return None
        return Video.fromFileSystem(path)

    async def get_video(self, client, media, work):
        ffmpeg = self.executable("ffmpeg")
        ffprobe = self.executable("ffprobe")
        output = work / "video.mp4"
        video_part = work / "video.m4s"
        audio_part = work / "audio.m4s"
        last_error = MediaError("平台没有返回兼容的群视频")
        oversized = []
        for index, source in enumerate(media.videos[:5], 1):
            started = time.monotonic()
            try:
                if source.audio:
                    if not ffmpeg:
                        raise MediaError("该作品需要合并音视频，本机 FFmpeg 暂不可用")
                    size = await client.download(source.video, video_part, self.video_limit, "video", media.referer)
                    await client.download(source.audio, audio_part, self.video_limit - size, "audio", media.referer)
                    await run_tool(
                        ffmpeg, "-v", "error", "-nostdin", "-y",
                        "-protocol_whitelist", "file", "-i", str(video_part),
                        "-protocol_whitelist", "file", "-i", str(audio_part),
                        "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                        "-movflags", "+faststart", str(output),
                    )
                else:
                    await client.download(source.video, output, self.video_limit, "video", media.referer)
                with output.open("rb") as stream:
                    if stream.read(8)[4:] != b"ftyp":
                        raise MediaError("平台没有返回兼容的 MP4")
                if output.stat().st_size > self.video_limit:
                    raise TooLarge()
                if ffprobe and ("bilibili" in media.referer or media.douyin_video_id):
                    streams = json.loads(await run_tool(
                        ffprobe, "-v", "error", "-protocol_whitelist", "file",
                        "-show_entries", "stream=codec_type,width,height,bit_rate", "-of", "json", str(output),
                    )).get("streams", [])
                    if not media.douyin_video_id and not any(track.get("codec_type") == "audio" for track in streams):
                        raise MediaError("该视频流没有音轨")
                    video = next((track for track in streams if track.get("codec_type") == "video"), None)
                    if not video:
                        raise MediaError("该视频流没有画面")
                    _diag("info", "%s视频选源（源=%d，%sx%s，码率=%sbps，大小=%.1fMiB）", "抖音" if media.douyin_video_id else "B站",
                          index, video.get("width"), video.get("height"), video.get("bit_rate"),
                          output.stat().st_size / MIB)
                return Video.fromFileSystem(output)
            except (MediaError, aiohttp.ClientError, TimeoutError) as exc:
                if isinstance(exc, TooLarge):
                    oversized.append(source)
                reason = str(exc) if isinstance(exc, MediaError) else network_reason(exc)
                _diag("info", "视频下载失败（源=%d，%s，HTTP=%s，耗时=%.2fs，原因=%s）",
                      index, type(exc).__name__, getattr(exc, "status", "-"),
                      time.monotonic() - started, reason)
                for path in (output, video_part, audio_part):
                    path.unlink(missing_ok=True)
                if transient(exc) or getattr(exc, "status", None) in (404, 410):
                    last_error = RefreshVideo(reason)
                else:
                    last_error = exc if isinstance(exc, MediaError) else MediaError(reason)
        if oversized and ffmpeg and ffprobe and media.referer == "https://www.bilibili.com/":
            # Retry within the original aggregate download budget.
            candidates = [src for src in oversized if not src.audio] + [
                src for src in reversed(oversized) if src.audio]
            if media.compression_source:
                candidates.insert(0, media.compression_source)
            for src in candidates:
                if client.download_budget <= 0:
                    break
                try:
                    await client.download(src.video, video_part, client.download_budget, "video", media.referer)
                    if src.audio:
                        await client.download(src.audio, audio_part, client.download_budget, "audio", media.referer)
                except (MediaError, aiohttp.ClientError, TimeoutError):
                    continue
                return await self._compress_bili(video_part, audio_part if src.audio else None, output)
            raise TooLarge()
        raise last_error

    async def _compress_bili(self, video, audio, output):
        _, duration = await self.probe(video, "v:0")
        # Reserve space for AAC, the MP4 container and rate-control variance.
        bitrate = int(self.video_limit * 8 * 0.92 / duration / 1000) - 64
        if bitrate < 180:
            raise TooLarge()
        inputs = ["-protocol_whitelist", "file", "-i", str(video)]
        if audio:
            inputs.extend(["-protocol_whitelist", "file", "-i", str(audio)])
        _diag("info", "B站视频超限，开始压缩（时长=%.1fs，视频码率=%dk）", duration, bitrate)
        await run_tool(
            self.executable("ffmpeg"), "-v", "error", "-nostdin", "-y", *inputs,
            "-map", "0:v:0", "-map", "1:a:0" if audio else "0:a:0",
            "-vf", "scale=w='min(iw,640)':h='min(ih,640)':force_original_aspect_ratio=decrease:force_divisible_by=2",
            "-c:v", "libx264", "-threads", "4", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-b:v", f"{bitrate}k", "-maxrate", f"{bitrate}k", "-bufsize", f"{2 * bitrate}k",
            "-c:a", "aac", "-b:a", "64k", "-ac", "2", "-movflags", "+faststart", str(output),
        )
        if output.stat().st_size > self.video_limit:
            raise TooLarge()
        await self.probe(output, "a:0")
        _, actual = await self.probe(output, "v:0")
        if abs(actual - duration) > 2:
            raise MediaError("压缩后视频时长不完整")
        return Video.fromFileSystem(output)

    async def compose(self, original_url, work):
        budget = max(GALLERY_DOWNLOAD_BYTES, 2 * self.video_limit)
        async with asyncio.timeout(SHORT_JOB_SECONDS) as deadline:
            if share_platform(original_url) == "x":
                deadline.reschedule(deadline.when() + self.large_job_seconds - SHORT_JOB_SECONDS)
                return await compose_x(self, original_url, work, _diag)
            if share_platform(original_url) == "douyin":
                url = original_url
                if url.startswith("http://"):
                    url = "https://" + url.removeprefix("http://")
                guest_budget = max(budget, DOUYIN_GALLERY_CAP)
                async with douyin_guest_client(self.resolver, guest_budget, self.large_download_seconds) as client:
                    client.diagnostic = _diag
                    media = await resolve_media(client, url)
                    if not media.images:
                        client.download_budget = min(client.download_budget, budget)
                    if media.note_id and not all(media.image_videos):
                        deadline.reschedule(deadline.when() + 100)
                        media = await rendered_motion(media)
                    return await self.compose_media(client, media, url, work, deadline)
            client = PublicMedia(self.session, budget, self.large_download_seconds)
            media = await resolve_media(client, original_url)
            return await self.compose_media(client, media, original_url, work, deadline)

    async def compose_media(self, client, media, original_url, work, deadline):
        payload = await self._compose_payload(client, media, original_url, work, deadline)
        if media.xhs_text is not None:
            deadline.reschedule(deadline.when() + 16 + (15 if media.xhs_page else 0))
            return await format_note(media, payload, work, _diag)
        return payload

    async def _compose_payload(self, client, media, original_url, work, deadline):
        title = short_text(media.title, 450)
        author = short_text(media.author, 60)
        caption = "\n".join(part for part in (title, f"作者 {author}" if author else "") if part)
        segments = [Plain(caption)] if caption else []
        if media.videos:
            if self.video_limit > SMALL_MEDIA_BYTES:
                deadline.reschedule(deadline.when() + self.large_job_seconds - SHORT_JOB_SECONDS)
            if media.compression_source and self.video_limit > SMALL_MEDIA_BYTES:
                deadline.reschedule(deadline.when() + 120)
            video = self.saved_douyin_video(media)
            if video is not None:
                # A manually saved copy may contain the share watermark and outro.
                playback = tuple(src for src in media.videos if is_douyin_video_cdn(src.video)
                                 or (is_douyin_play(src.video) and urlsplit(src.video).path == "/aweme/v1/play/"))
                if playback:
                    try:
                        async with asyncio.timeout(25):
                            video = await self.get_video(client, replace(media, videos=playback), work)
                    except (MediaError, TimeoutError):
                        _diag("info", "抖音播放版不可用，使用已保存的同作品文件")
            if video is None:
                try:
                    video = await self.get_video(client, media, work)
                except RefreshVideo:
                    if not media.douyin_video_id or client.download_budget <= 0:
                        raise
                    _diag("info", "抖音重新获取视频源 1/1")
                    await asyncio.sleep(1.2)
                    refreshed = await resolve_media(client, original_url)
                    if refreshed.douyin_video_id != media.douyin_video_id or not refreshed.videos:
                        raise MediaError("重新解析后未能确认是同一条视频") from None
                    video = await self.get_video(client, refreshed, work)
            segments.append(video)
        elif media.images:
            _diag("info", "群聊图集开始下载（图片数=%s，实况流数=%s）", len(media.images), sum(1 for v in media.image_videos if v))
            if len(media.images) >= GALLERY_FORWARD_MIN:
                deadline.reschedule(deadline.when() + GALLERY_JOB_SECONDS - SHORT_JOB_SECONDS)
            limit = (gallery_budget(media, self.max_images)
                     if share_platform(original_url) == "douyin" else GALLERY_DOWNLOAD_BYTES)
            client.download_budget = min(client.download_budget, limit)
            _diag("info", "图集可用下载额度=%.1fMiB", client.download_budget / MIB)
            if not segments:
                segments.append(Plain("作品图集"))
            missed_live = False
            slides = []
            if any(media.image_videos) and len(media.images) < GALLERY_FORWARD_MIN:
                deadline.reschedule(deadline.when() + GALLERY_JOB_SECONDS - SHORT_JOB_SECONDS)
            for index, url in enumerate(media.images[:self.max_images]):
                backups = media.image_backups[index] if index < len(media.image_backups) else ()
                live_videos = media.image_videos[index] if index < len(media.image_videos) else ()
                marked_live = index < len(media.motion_flags) and media.motion_flags[index]
                candidates = tuple(u for u in (url, *backups) if u)
                if live_videos and self.executable("ffprobe") and self.executable("ffmpeg"):
                    clip = await self.fetch_clip(client, live_videos, work / f"live-{index}.mp4", media.referer)
                    if clip:
                        slides.append(clip)
                        continue
                    live_videos = ()
                    marked_live = True
                picture = await self.get_gallery_picture(
                    client, candidates, work / f"image-{index}", media.referer, live_videos=live_videos,
                )
                if marked_live and picture and not isinstance(picture, tuple) and not animated_gif(work / f"image-{index}.gif"):
                    picture = None
                if picture is not None:
                    slides.append(picture)
                elif live_videos or marked_live:
                    missed_live = True
                if client.download_budget <= 0:
                    break
            if any(isinstance(slide, tuple) for slide in slides):
                try:
                    movie = await self.gallery_movie(client, media, slides, work)
                    if missed_live or len(slides) < len(media.images):
                        segments[0].text += f"\n部分内容未取到，完整作品见原链接。\n{original_url}"
                    return MessageChain([*segments, Video.fromFileSystem(movie)])
                except (MediaError, OSError, TimeoutError, ValueError) as exc:
                    _diag("info", "实况合成失败，改用动图（%s）", type(exc).__name__)
            for idx, slide in enumerate(slides):
                if isinstance(slide, tuple):
                    slide = await self.convert_live_video_to_gif(
                        client, (), work / f"fallback-{idx}", media.referer, embedded=slide[0].read_bytes())
                if slide:
                    segments.append(slide)
            if not any(isinstance(part, Image) for part in segments):
                if missed_live:
                    raise MediaError("实况动态部分暂时无法获取，请打开原分享查看")
                raise MediaError("图文的图片暂时无法下载")
            if sum(isinstance(part, Image) for part in segments) < len(media.images):
                note = "部分实况未能转换，请点开原链接查看。" if missed_live else "其余图片可点开原链接查看。"
                segments.append(Plain(f"{note}\n{original_url}"))
        if not segments:
            raise MediaError("这个分享没有可发送的内容")
        return MessageChain(segments)

    async def probe(self, path, stream):
        data = await run_tool(self.executable("ffprobe"), "-v", "error", "-protocol_whitelist", "file",
                              "-select_streams", stream, "-show_entries",
                              "stream=codec_name,width,height,duration,pix_fmt,nb_frames:format=duration",
                              "-of", "json", str(path))
        info = json.loads(data)
        if not info.get("streams"):
            raise MediaError("没有对应的媒体流")
        track = info["streams"][0]
        duration = float(track.get("duration") or info.get("format", {}).get("duration") or 0)
        if not 0 < duration < 3600:
            raise MediaError("媒体时长异常")
        return track, duration

    async def fetch_clip(self, client, urls, path, referer):
        for url in urls:
            try:
                await client.download(url, path, 16 * MIB, "video", referer)
                track, duration = await self.probe(path, "v:0")
                if (duration <= 15 and int(track.get("nb_frames", 2)) > 1
                        and 0 < track.get("width", 0) <= 4096 and 0 < track.get("height", 0) <= 4096):
                    return path, track, duration
            except (MediaError, aiohttp.ClientError, TimeoutError, OSError, ValueError):
                continue
        return None

    async def check_sound(self, movie, expected):
        _, seconds = await self.probe(movie, "a:0")
        if abs(seconds - expected) > 0.35:
            raise MediaError("配乐时长不匹配")
        pcm = await run_tool(self.executable("ffmpeg"), "-v", "error", "-nostdin",
                             "-protocol_whitelist", "file", "-i", str(movie), "-map", "0:a:0",
                             "-t", "30", "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1")
        samples = memoryview(pcm).cast("h")
        if sum(abs(x) > 32 for x in samples) < 80:
            raise MediaError("合成音轨静音")

    async def gallery_movie(self, client, media, slides, work):
        ff = [self.executable("ffmpeg"), "-v", "error", "-nostdin", "-y"]
        first = next(slide for slide in slides if isinstance(slide, tuple))
        if len(slides) == 1:
            movie, track, duration = first
        else:
            # Normalize one panel at a time to bound decoder memory and keep photo order.
            w, h = (720, 1280) if first[1]["height"] >= first[1]["width"] else (1280, 720)
            vf = (f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
                  f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p")
            entries = []
            for i, slide in enumerate(slides):
                part = work / f"part-{i}.mp4"
                if isinstance(slide, tuple):
                    inp = ["-i", str(slide[0])]
                else:
                    from urllib.request import url2pathname
                    source = Path(url2pathname(urlsplit(slide.file).path)).resolve()
                    if source.parent != work.resolve():
                        raise MediaError("图片路径无效")
                    inp = ["-loop", "1", "-i", str(source), "-t", "2.5"]
                await run_tool(*ff, "-protocol_whitelist", "file", *inp, "-an", "-vf", vf,
                               "-c:v", "libx264", "-preset", "veryfast", "-threads", "3", "-crf", "20", str(part))
                entries.append(f"file '{part.name}'\n")
            listing = work / "parts.txt"
            listing.write_text("".join(entries), encoding="ascii")
            movie = work / "sequence.mp4"
            await run_tool(*ff, "-protocol_whitelist", "file", "-f", "concat", "-safe", "1",
                           "-i", listing.name, "-c", "copy", movie.name, cwd=work)
            track, duration = await self.probe(movie, "v:0")
        music = work / "music.mp3"
        output = work / "gallery.mp4"
        compatible = track["codec_name"] == "h264" and track.get("pix_fmt") == "yuv420p"
        codec = ["-c:v", "copy"] if compatible else [
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-threads", "3", "-preset", "veryfast"]
        for attempt, url in enumerate(media.music, 1):
            stage = "下载"
            try:
                async with asyncio.timeout(15):
                    await client.download(url, music, 8 * MIB, "audio", media.referer)
                    stage = "读取音轨"
                    _, seconds = await self.probe(music, "a:0")
                stage = "合成"
                plays = 3 if duration <= 5 and seconds >= duration * 3 else 1
                length = duration * plays
                await run_tool(*ff, "-protocol_whitelist", "file", "-stream_loop", str(plays-1), "-i", str(movie),
                               "-protocol_whitelist", "file", "-stream_loop", "-1", "-i", str(music),
                               "-map", "0:v:0", "-map", "1:a:0", *codec, "-c:a", "aac", "-b:a", "128k",
                               "-af", f"afade=t=out:st={max(0,length-0.4):.3f}:d=0.4", "-t", f"{length:.4f}",
                               "-movflags", "+faststart", str(output))
                if output.stat().st_size <= self.video_limit:
                    stage = "成片声音检测"
                    await self.check_sound(output, length)
                    _diag("info", "实况视频已配乐（片段数=%s，播放遍数=%s）", len(slides), plays)
                    return output
            except (MediaError, aiohttp.ClientError, TimeoutError, OSError, ValueError) as exc:
                _diag("info", "配乐第%s个来源失败（%s，%s）", attempt, stage, type(exc).__name__)
                continue
        _diag("info", "未能添加背景音乐（来源数=%s，片段数=%s）", len(media.music), len(slides))
        if not compatible:
            await run_tool(*ff, "-protocol_whitelist", "file", "-i", str(movie), *codec,
                           "-c:a", "aac", "-movflags", "+faststart", str(output))
            movie = output
        if movie.stat().st_size > self.video_limit:
            raise MediaError("合成视频超过发送上限")
        return movie

    async def convert_live_video_to_gif(self, client, live_videos, target, referer, *, embedded=None):
        ffmpeg = self.executable("ffmpeg")
        if not ffmpeg:
            return None
        mp4_path = target.with_suffix(".mp4")
        gif_path = target.with_suffix(".gif")
        for video_url in ((None,) if embedded else live_videos):
            if not embedded and client.download_budget <= 0:
                break
            try:
                if embedded:
                    mp4_path.write_bytes(embedded)
                else:
                    await client.download(video_url, mp4_path, min(LIVE_LIMIT, client.download_budget), "video", referer)
                with mp4_path.open("rb") as stream:
                    if stream.read(8)[4:] != b"ftyp":
                        raise MediaError("实况视频流格式不兼容")
                for fps, width in ((15, 480), (10, 360), (8, 240)):
                    gif_path.unlink(missing_ok=True)
                    vf = f"fps={fps},scale=min({width}\\,iw):-1:flags=lanczos,split[s0][s1];[s0]palettegen=max_colors=128[p];[s1][p]paletteuse=dither=bayer"
                    await run_tool(
                        ffmpeg, "-v", "error", "-nostdin", "-y",
                        "-protocol_whitelist", "file", "-t", "6", "-i", str(mp4_path),
                        "-vf", vf, "-loop", "0", str(gif_path),
                    )
                    if animated_gif(gif_path):
                        _diag("info", "群聊实况图已转为GIF（size=%s）", gif_path.stat().st_size)
                        return Image.fromFileSystem(gif_path)
            except (MediaError, aiohttp.ClientError, TimeoutError, OSError) as exc:
                _diag("info", "群聊实况图转GIF失败（%s）", type(exc).__name__)
                gif_path.unlink(missing_ok=True)
            finally:
                mp4_path.unlink(missing_ok=True)
        gif_path.unlink(missing_ok=True)
        return None

    async def get_gallery_picture(self, client, candidates, target, referer, live_videos=()):
        if live_videos:
            gif = await self.convert_live_video_to_gif(client, live_videos, target, referer)
            if gif is not None:
                return gif
        for url in candidates:
            if client.download_budget <= 0:
                break
            try:
                await client.download(url, target, min(PICTURE_LIMIT, client.download_budget), "image", referer)
                ext = image_extension(target)
                picture = target.with_suffix(ext)
                target.rename(picture)
                if ext == ".jpg":
                    raw = picture.read_bytes()
                    motion = re.search(rb"\xff\xd9(?=.{4}ftyp)", raw, re.S)
                    if motion:
                        if self.executable("ffprobe") and self.executable("ffmpeg"):
                            clip = target.with_suffix(".mp4")
                            clip.write_bytes(raw[motion.end():])
                            track, duration = await self.probe(clip, "v:0")
                            if duration <= 15 and int(track.get("nb_frames", 2)) > 1:
                                return clip, track, duration
                        gif = await self.convert_live_video_to_gif(
                            client, (), target, referer, embedded=raw[motion.end():])
                        picture.unlink(missing_ok=True)
                        if gif:
                            return gif
                        continue
                if ext == ".png" or (ext == ".webp" and is_animated_webp(picture)):
                    gif_path = target.with_suffix(".gif")
                    if await asyncio.to_thread(webp_to_gif, picture, gif_path):
                        picture.unlink(missing_ok=True)
                        _diag("info", "群聊动态图片已转为GIF（size=%s）", gif_path.stat().st_size)
                        return Image.fromFileSystem(gif_path)
                if live_videos and not (ext == ".gif" and animated_gif(picture)):
                    picture.unlink(missing_ok=True)
                    continue
                return Image.fromFileSystem(picture)
            except (MediaError, aiohttp.ClientError, TimeoutError):
                target.unlink(missing_ok=True)
        return None

    def send_timeout(self, chain):
        for part in chain.chain:
            if isinstance(part, Nodes):
                return self.large_send_seconds
            if isinstance(part, Video) and part.path and Path(part.path).stat().st_size > SMALL_MEDIA_BYTES:
                return self.large_send_seconds
        return SHORT_SEND_SECONDS

    async def send_share(self, event, chain, original_url):
        if isinstance(chain, NoteChain):
            if not chain.collapse:
                async with asyncio.timeout(self.send_timeout(chain)):
                    await event.send(MessageChain(list(chain.chain)))
                return len(chain.chain)
            identity = {"uin": str(event.get_self_id()), "name": "群聊媒体解析"}
            nodes = [Node(content=[p], **identity) for p in chain.chain[:chain.preview_count]]
            group = []
            for part in chain.chain[chain.preview_count:]:
                if isinstance(part, Image):
                    group.append(part)
                    if len(group) < GALLERY_IMAGES_PER_NODE:
                        continue
                if group:
                    nodes.append(Node(content=group, **identity))
                    group = []
                if not isinstance(part, Image):
                    nodes.append(Node(content=[part], **identity))
            if group:
                nodes.append(Node(content=group, **identity))
            try:
                async with asyncio.timeout(self.large_send_seconds):
                    await event.send(MessageChain([Nodes(nodes=nodes)]))
                return 1
            except (ActionFailed, NotImplementedError):
                preview = chain.chain[:min(1, chain.preview_count)]
                async with asyncio.timeout(SHORT_SEND_SECONDS):
                    await event.send(MessageChain([*preview, Plain("完整笔记见原链接。\n" + original_url)]))
                return len(preview)+1
        if share_platform(original_url) == "x":
            # Keep a single-photo preview and its unmodified original together.
            # Both are still independent image segments in one QQ forward entry.
            paired = len(chain.chain) == 2 and all(isinstance(part, Image) for part in chain.chain)
            groups = [chain.chain] if paired else [[part] for part in chain.chain]
            nodes = [Node(content=group, uin=str(event.get_self_id()), name="群聊媒体解析")
                     for group in groups]
            bundle = Nodes(nodes=nodes)
            _diag("info", "X 开始发送完整卡片（节点数=%d，组件数=%d，单图同节点=%s）",
                  len(nodes), len(chain.chain), paired)
            try:
                async with asyncio.timeout(self.large_send_seconds):
                    await event.send(MessageChain([bundle]))
            except ActionFailed as exc:
                async with asyncio.timeout(self.large_send_seconds):
                    if not await recover_x_forward(event, exc, bundle, original_url, self, chain):
                        raise
            return 1
        pictures = [part for part in chain.chain if isinstance(part, Image)]
        forward_min = 1 if share_platform(original_url) == "douyin" else GALLERY_FORWARD_MIN
        if len(pictures) < forward_min:
            async with asyncio.timeout(self.send_timeout(chain)):
                await event.send(chain)
            return len(chain.chain)

        first = chain.chain[0]
        caption = first if isinstance(first, Plain) else Plain("作品图集")
        identity = {"uin": str(event.get_self_id()), "name": "群聊媒体解析"}
        nodes = [Node(content=[caption], **identity)]
        for start in range(0, len(pictures), GALLERY_IMAGES_PER_NODE):
            nodes.append(Node(content=pictures[start:start + GALLERY_IMAGES_PER_NODE], **identity))
        last = chain.chain[-1]
        if isinstance(last, Plain) and last is not caption:
            nodes.append(Node(content=[last], **identity))
        forward = MessageChain([Nodes(nodes=nodes)])
        try:
            async with asyncio.timeout(self.send_timeout(forward)):
                await event.send(forward)
            return len(forward.chain)
        except (ActionFailed, NotImplementedError):
            _diag("info", "群聊图集合并转发明确失败，改发少量原图")
            preview = MessageChain([
                caption, *pictures[:GALLERY_IMAGES_PER_NODE],
                Plain(f"合并转发未成功，先发几张，完整图集见原链接。\n{original_url}"),
            ])
            async with asyncio.timeout(SHORT_SEND_SECONDS):
                await event.send(preview)
            return len(preview.chain)

    def _recent_share_cache(self) -> dict:
        cache = getattr(self, "recent_shares", None)
        if cache is None:
            cache = {}
            self.recent_shares = cache
        return cache

    def _remember_recent_share(self, group: str, sender: str, url: str) -> None:
        if not group or not sender:
            return
        cache = self._recent_share_cache()
        now = time.monotonic()
        if len(cache) > 128:
            expired = [k for k, (_, ts) in cache.items() if now - ts > RECENT_SHARE_TTL]
            for k in expired:
                cache.pop(k, None)
        cache[(group, sender)] = (url, now)

    def _pop_recent_share(self, group: str, sender: str) -> str | None:
        cache = self._recent_share_cache()
        now = time.monotonic()
        entry = cache.pop((group, sender), None)
        if entry and now - entry[1] <= RECENT_SHARE_TTL:
            return entry[0]
        return None

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=100,
                               capability_platform="aiocqhttp",
                               capability_hint="群里直接发B站、抖音、小红书或X公开分享链接尝试解析。引用原分享并艾特可重试，不支持全站搜索。")
    async def handle_share(self, event: AstrMessageEvent):
        if event.get_platform_name() != "aiocqhttp":
            return
        messages = event.get_messages()
        group = str(event.get_group_id())
        get_sender = getattr(event, "get_sender_id", None)
        sender = str((get_sender() if callable(get_sender) else "") or "")
        bot = str(event.get_self_id())
        if sender == bot:
            return
        key = (bot, group)
        cache_group = f"{bot}:{group}"
        mentioned = any(isinstance(part, At) and not isinstance(part, AtAll) and str(part.qq) == str(event.get_self_id()) for part in messages)
        direct_links, missing_card = scan_share(messages)
        if any(isinstance(part, Json) for part in messages):
            _diag("info", "群聊卡片进入媒体插件（链接数=%s，支持平台缺链接=%s，艾特=%s）",
                  len(direct_links), missing_card, mentioned)
        if not mentioned:
            self._recent_share_cache().pop((cache_group, sender), None)
            if not sender or not group or group == "None" or not (direct_links or missing_card):
                return
            if any(isinstance(part, (At, AtAll)) for part in messages):
                return
        plain_text = "".join(part.text for part in messages if isinstance(part, Plain)).strip()
        has_reply = any(isinstance(part, Reply) for part in messages)
        route = media_route(plain_text, quoted_only=has_reply and not direct_links)
        if (direct_links or missing_card) and not plain_text.startswith("/"):
            reason = await share_decision(self, event, plain_text)
            if reason:
                _diag("info", "群聊媒体未自动处理（%s）", reason)
                return
        if not mentioned and (plain_text.startswith("/") or route in (
                Route.STATUS, Route.CANCEL, Route.MODERATION, Route.MEME)):
            return
        if missing_card and not direct_links and (route is Route.AUTO or not mentioned):
            platforms = set().union(*(inspect_card(p.data).platforms for p in messages if isinstance(p, Json)))
            direct_links = [link for link in await refetch_share(event) if share_platform(link) in platforms]
            if not direct_links:
                event.stop_event()
                await event.send(MessageChain([Plain("这张卡片里没读到明确的笔记或视频链接，复制原链接发我吧。")]))
                return
        if not mentioned:
            event.stop_event()
            await self._enqueue_links(event, key, sender, direct_links, automatic=True)
            return
        if route in (Route.STATUS, Route.CANCEL):
            job = self._sender_job(key, sender)
            if sender and job:
                event.stop_event()
                if route is Route.STATUS:
                    phase = job.ticket.phase
                    answer = f"{phase}，已用 {int(time.monotonic() - job.started)} 秒。"
                elif job.ticket:
                    answer = await job.ticket.stop(event)
                elif job.uploading:
                    answer = "已经开始上传到 QQ，暂时无法撤回这次发送。"
                else:
                    job.task.cancel()
                    await asyncio.gather(job.task, return_exceptions=True)
                    answer = "已取消这次媒体下载。"
                await event.send(MessageChain([Plain(answer)]))
            elif re.search(r"视频|图集|媒体", plain_text):
                event.stop_event()
                await event.send(MessageChain([Plain("你在这个群里没有进行中的媒体任务。")]))
            return
        if route is not Route.AUTO:
            self._recent_share_cache().pop((cache_group, sender), None)
            return
        links, missing_quote = (direct_links, False) if direct_links else select_links(messages)
        if not links:
            empty_reply = next((part for part in messages if isinstance(part, Reply) and (
                not part.chain or any(isinstance(item, Json) and inspect_card(item.data).platforms
                                      for item in part.chain))), None)
            if empty_reply is not None:
                links = await refetch_share(event, empty_reply)
        if not (links or missing_quote):
            plain_mention = all(
                isinstance(part, Plain) or (isinstance(part, At) and str(part.qq) == str(event.get_self_id()))
                for part in messages
            )
            if not has_reply and plain_mention and (not plain_text or EMPTY_REFERENCE.fullmatch(plain_text)):
                cached = self._pop_recent_share(cache_group, sender)
                if cached:
                    links = [cached]
                    _diag("info", "群聊媒体命中近期分享缓存")
            elif not has_reply and plain_mention and sender and recent_media_request(plain_text):
                entry = self._recent_share_cache().pop((cache_group, sender), None)
                if entry and time.monotonic() - entry[1] <= RECENT_SHARE_TTL:
                    event.set_extra("social_media_offer", (bot, group, sender, *entry))
                return
        if not (links or missing_quote):
            self._recent_share_cache().pop((cache_group, sender), None)
            return
        self._recent_share_cache().pop((cache_group, sender), None)
        event.stop_event()
        if not links:
            await event.send(MessageChain([Plain("我没能从这条分享里读出链接，把平台原链接发给我吧。")]))
            return
        await self._enqueue_links(event, key, sender, links, automatic=False)

    async def _enqueue_links(self, event, key, sender, links, *, automatic):
        recent = getattr(self, "_auto_sent", {})
        for index, url in enumerate(links):
            if automatic and time.monotonic() - recent.get((key, url), float("-inf")) < 60:
                continue
            status = self.queue_share(event, key, sender, url)
            _diag("info", "群聊媒体解析（%s）", status)
            if status == "busy":
                self._remember_recent_share(":".join(key), sender, url)
                text = f"媒体队列已满，从第 {index + 1} 条起请稍后重发。"
                await self.send_share(event, MessageChain([Plain(text)]), url)
                break

    def _sender_job(self, key, sender):
        return next((job for (group, _), job in self.jobs.items()
                     if group == key and job.sender == sender and not job.task.done()), None)

    def accept_offer(self, event):
        bot, group, sender, url, timestamp = event.get_extra("social_media_offer")
        if (event.get_platform_name() != "aiocqhttp" or not group or not sender
                or (bot, group, sender) != (str(event.get_self_id()), str(event.get_group_id()), str(event.get_sender_id()))
                or not 0 <= time.monotonic() - timestamp <= RECENT_SHARE_TTL):
            return "expired"
        return self.queue_share(event, (bot, group), sender, url)

    def share_status(self, event):
        """Expose only this sender's phase, never a link or another member's activity."""
        key = (str(event.get_self_id()), str(event.get_group_id()))
        sender = str(event.get_sender_id())
        job = self._sender_job(key, sender)
        if job:
            return "正在请求发送" if job.uploading else job.ticket.phase
        previous = getattr(self, "_share_outcomes", {}).get((key, sender))
        if previous and time.monotonic() - previous[0] <= 300:
            return previous[1]
        return None

    def queue_share(self, event, key, sender, url):
        job_key = (key, url)
        if job_key in self.jobs:
            return "duplicate"
        group_jobs = [job for (group, _), job in self.jobs.items() if group == key]
        if self.closing or len(group_jobs) >= 10 or len(self.jobs) >= 32:
            return "busy"
        job = MediaJob(sender, url, time.monotonic())
        job.group_lock = group_jobs[0].group_lock if group_jobs else asyncio.Lock()
        job.ticket = media_jobs.begin(self, event, "媒体")
        job.ticket.phase = "排队中" if group_jobs or self._slots.locked() else "正在解析或下载"
        self.jobs[job_key] = job

        async def process():
            async with job.group_lock, self._slots:
                job.started = time.monotonic()
                job.ticket.phase = "正在解析或下载"
                await self._run_share(event, job)

        job.task = asyncio.create_task(process())
        job.ticket.worker = job.task

        def finished(task):
            if task.cancelled():
                job.outcome = "上传中断，发送未确认" if job.uploading else "已取消"
            elif task.exception():
                job.outcome = "发送未确认" if job.uploading else "处理失败"
            job.ticket.finish(job.outcome)
            if self.jobs.get(job_key) is job:
                self.jobs.pop(job_key)
                now = time.monotonic()
                outcomes = {k: v for k, v in getattr(self, "_share_outcomes", {}).items()
                            if now - v[0] <= 300 and k != (key, sender)}
                if len(outcomes) >= 128:
                    outcomes.pop(next(iter(outcomes)))
                outcomes[(key, sender)] = (now, job.outcome)
                self._share_outcomes = outcomes
            if not task.cancelled() and task.exception():
                _diag("error", "媒体后台任务异常（%s）", type(task.exception()).__name__)

        job.task.add_done_callback(finished)
        return "queued"

    async def _run_share(self, event, job):
        post_id = x_post_id(job.url)
        if not post_id:
            return await self._process_share(event, job)
        token = trace.set(f"[X post={post_id} req={uuid4().hex[:12]}]")
        try:
            _diag("info", "X 开始解析")
            return await self._process_share(event, job)
        except asyncio.CancelledError:
            _diag("info", "X 任务取消（发送中=%s）", job.uploading)
            raise
        except Exception as exc:
            _diag("error", "X 任务异常（%s）", type(exc).__name__)
            raise
        finally:
            trace.reset(token)

    async def _process_share(self, event, job):
        url = job.url
        work = None
        keep_for_napcat = False
        try:
            work = Path(tempfile.mkdtemp(prefix="media-", dir=self.root))
            self.active_paths.add(work)
            lookup = url
            if share_platform(url) == "x":
                parts = list(event.get_messages())
                quoted = [part for reply in parts if isinstance(reply, Reply) for part in reply.chain or []]
                lookup = x_lookup_link(url, (p.text for p in parts + quoted if isinstance(p, Plain)))
            chain = await self.compose(lookup, work)
            if trace.get():
                await asyncio.gather(*(describe(part, work, self, run_tool, _diag,
                                                f"media-{i}" if i else "preview")
                                       for i, part in enumerate(chain.chain)))
            if job.ticket and job.ticket.stopping:
                raise asyncio.CancelledError
            job.uploading = True
            if job.ticket:
                job.ticket.sending()
            keep_for_napcat = True
            try:
                sent_count = await self.send_share(event, chain, url)
                job.outcome = "发送接口已返回，未确认对方收到"
                keep_for_napcat = False
                now = time.monotonic()
                self._auto_sent = {k: t for k, t in getattr(self, "_auto_sent", {}).items() if now - t < 60}
                self._auto_sent[((str(event.get_self_id()), str(event.get_group_id())), url)] = now
                if share_platform(url) == "x":
                    _diag("info", "X 合并转发已收到 OneBot 发送回执（耗时=%.2fs）", now - job.started)
                else:
                    _diag("info", "群聊媒体发送成功（组件数=%s）", sent_count)
            except ActionFailed:
                keep_for_napcat = False
                if share_platform(url) == "x":
                    raise MediaError("X 合并转发未确认送达") from None
                raise MediaError("QQ 拒绝了这次媒体发送") from None
        except (MediaError, TimeoutError, aiohttp.ClientError, OneBotError, OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            if job.ticket and job.ticket.stopping:
                raise asyncio.CancelledError
            job.outcome = "发送未确认" if job.uploading else "解析或下载失败"
            if job.ticket:
                job.ticket.finish(job.outcome)
            _diag("info", "群聊媒体未完成（阶段=%s，%s，HTTP=%s，耗时=%.2fs）",
                  "发送" if job.uploading else "解析或下载", type(exc).__name__,
                  getattr(exc, "status", "-"), time.monotonic() - job.started)
            if isinstance(exc, MediaError):
                reason = str(exc)
            elif keep_for_napcat:
                reason = "QQ 暂时没确认是否发出，可先打开原链接"
            elif isinstance(exc, TimeoutError):
                reason = "平台响应太慢，解析超时"
            else:
                reason = "暂时无法读取平台媒体"
            try:
                async with asyncio.timeout(10):
                    if not (job.uploading and share_platform(url) == "x"):
                        await self.send_share(event, MessageChain([Plain(f"{reason}。\n{url}")]), url)
            except Exception as send_error:
                _diag("info", "群聊媒体的文字提示未送达（%s）", type(send_error).__name__)
        finally:
            if work is not None:
                self.active_paths.discard(work)
                if not keep_for_napcat:
                    try:
                        shutil.rmtree(work)
                    except OSError:
                        _diag("warning", "群聊媒体临时目录将在下一轮清理")
