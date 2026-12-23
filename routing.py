"""Decide which actions the current message permits, independently of quoted text."""

import re
from enum import Enum

from .meme_save_requests import ban_meme_request, save_request

from .workbuddy import contains_credentials


class Route(Enum):
    CHAT = "chat"
    MEME = "meme"
    MODERATION = "moderation"
    STATUS = "media_status"
    CANCEL = "media_cancel"
    AUTO = "auto"


_DECLINED = re.compile(
    r"(?:别|不用|不要|无需|没让你|没有让你|不需要|不想让你)\s*(?:再|真|去|给我|帮我|你|了)*\s*"
    r"(?:找|搜|查|下[载发]|发|推荐|订阅|收藏|解析|打开|换|登录|退出|保存|提取|转发)"
    r"|^(?:算了|停下|取消吧|我只是问问|我就随便说说)[吧了。！!，,\s]*$"
)
_DISCUSS = re.compile(r"你觉得|你怎么看|讲了什么|讲的什么|什么意思|笑死我了|为什么|怎么回事|怎么评价|帮我解释|背景音乐|什么歌")
_STATUS = re.compile(r"(?:我的|刚才的|那个)?(?:视频|图集|媒体)(?:下载|解析)?(?:进度|好了没|好了吗|到哪了|完了吗|怎么样了)|(?:下载|解析)(?:进度|好了吗|好了没|到哪了)")
_CANCEL = re.compile(r"(?:请|帮我)?(?:取消|停止|终止)(?:我的|刚才的)?(?:视频|图集|媒体)?(?:下载|解析)(?:任务)?")
_MEDIA_ACTION = re.compile(r"解析|下载|提取|保存|转发|发(?:给我|一下|出来)|打开|看看|看下|瞅瞅")
_MEDIA_TALK = re.compile(
    r"(?:怎么|如何|怎样|为啥|教我|自己|无法|不能|不想|不必|先别|禁止|不用|别|不要)"
    r"[^，。！？\n]{0,10}(?:解析|下载|提取|保存|转发|打开)"
    r"|(?:下载|解析|保存)(?:失败|不了|不动|过吗|过了|了吗|很慢|太慢)"
    r"|(?:这[个条段]|视频|链接)(?:视频|链接)?(?:是啥|是什么|安全吗|好看吗|好笑吗|谁拍的|讲的啥)"
)


QUOTED_RETRY = re.compile(r"(?:请|帮我|麻烦)?(?:重试|再试一次|再试试|重新解析|重新下载)(?:一下|一次)?[吧。！!\s]*")


def media_route(text: str, *, quoted_only: bool) -> Route:
    """AUTO permits the adapter to look for a link, never guarantees a download."""
    route = route_text(text)
    if route is not Route.AUTO:
        return route
    if quoted_only and text.strip() and not (_MEDIA_ACTION.search(text) or QUOTED_RETRY.fullmatch(text.strip())):
        return Route.CHAT
    return Route.AUTO


def recent_media_request(text: str) -> bool:
    """Allow the model to select only a recent share bound to this event."""
    if not 1 <= len(text) <= 96 or route_text(text) is not Route.AUTO:
        return False
    if re.search(r"别|不要|不用|不必|不想|没有|取消|先不|如果|假如|教我|怎么|如何|为什么|不能|[“”「」]|https?://|私聊|私发|私信|其他群", text):
        return False
    return bool(
        re.search(r"刚才|刚刚|上个|上一条|刚发|那个视频|这个视频|那个链接|这个链接", text)
        and re.search(r"下载|[弄搞存下拿]下来|发(?:给我|一下|出来)|提取|解析|保存到群里", text)
    )


def declines_action(text: str) -> bool:
    return bool(_DECLINED.search(text.strip().rstrip("。！？!? ")))


def route_text(text: str) -> Route:
    text = text.strip().rstrip("。！？!? ")
    if contains_credentials(text) or text.startswith("/"):
        return Route.CHAT
    if _CANCEL.fullmatch(text):
        return Route.CANCEL
    if _STATUS.fullmatch(text):
        return Route.STATUS
    if ban_meme_request(text) and not _DISCUSS.search(text):
        return Route.MODERATION
    if declines_action(text) or _DISCUSS.search(text) or _MEDIA_TALK.search(text):
        return Route.CHAT
    if "表情" in text and save_request(text) == "save":
        return Route.MEME
    return Route.AUTO
