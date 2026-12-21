"""Shared recognition for explicit meme saving and recent-image association."""

import re


SAVE_WORDS = (
    r"(?:储存|存储|存起来|存个|收下|留着|保存|收录|收藏|收集|存下|存到|存一下|存这|加进|加入|存)"
)
_NEGATED_SAVE = re.compile(r"(?:别|不要|不用|无需|不必|禁止)[^，,。！？!?；;]{0,8}" + SAVE_WORDS)
_POSITIVE_SAVE = re.compile(
    r"(?:^\s*|帮我|帮忙|请|麻烦|把[^。！？!?]{1,24}|(?:这张|此图|这个表情包)[^。！？!?]{0,8})"
    + SAVE_WORDS + r"(?!了|过|好|在|档)"
)
_MEME_OBJECT = re.compile(r"表情|这[张个]|那[张个]|此图|这图|存起来|收下")
_BARE_SAVE = re.compile(r"^(?:帮我|帮忙|请|麻烦)?\s*" + SAVE_WORDS + r"[。！! ]*$")
_DONOT_SEND_SUFFIX = re.compile(r"[，,\s]*(?:但|不过)?\s*(?:先)?(?:别|不要|不用)\s*(?:发|发送).*")
_NO_SEND = re.compile(r"(?:别|不要|不用|无需|不必|禁止)\s*(?:再)?\s*(?:发|发送)")
_BAN_MEME = re.compile(
    r"^(?:(?:请|帮我|麻烦)\s*)?(?:(?:删(?:除|掉)?|拉黑|屏蔽)\s*(?:这|那)(?:张(?:图(?:片)?|表情(?:包)?)?|个(?:表情(?:包)?)?)"
    r"|(?:不准|禁止|别|不要)\s*(?:再)?\s*发(?:送)?\s*(?:这|那)(?:张(?:图(?:片)?|表情(?:包)?)?|个(?:表情(?:包)?)?))"
    r"\s*(?:了)?(?=$|[\s，,。！？!?])"
)


def save_request(text: str) -> str:
    if _NEGATED_SAVE.search(text):
        return "denied"
    save_text = _DONOT_SEND_SUFFIX.sub("", text, count=1).strip()
    if _BARE_SAVE.fullmatch(save_text) or (_POSITIVE_SAVE.search(text) and _MEME_OBJECT.search(text)):
        return "save"
    return ""


def meme_send_negated(text: str) -> bool:
    return bool(_NO_SEND.search(text))


def ban_meme_request(text: str) -> bool:
    return bool(_BAN_MEME.match(text.strip()))
