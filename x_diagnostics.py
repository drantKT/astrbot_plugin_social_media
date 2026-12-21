"""Task-local X diagnostics. Never log post text, signed URLs or local file paths."""
import asyncio
import json
import re
from contextvars import ContextVar
from pathlib import Path

from astrbot.api.message_components import Image, Video

trace = ContextVar("x_media_trace", default="")


def _photo(path):
    from PIL import Image as Photo
    with Photo.open(path) as photo:
        return f"format={photo.format} width={photo.width} height={photo.height}"


def _codec(value):
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_]{1,32}", value) else "-"


async def describe(part, root, plugin, run_tool, diag, role):
    size = "-"
    kind = "video" if isinstance(part, Video) else "image" if isinstance(part, Image) else "text"
    if kind == "text":
        diag("info", "X 文件 role=%s type=text", role)
        return
    try:
        path = Path(part.path).resolve(strict=True)
        if not path.is_relative_to(root.resolve()) or not path.is_file():
            raise ValueError("outside job")
        size = path.stat().st_size
        async with asyncio.timeout(2):
            if kind == "image":
                details = await asyncio.to_thread(_photo, path)
            else:
                tool = plugin.executable("ffprobe")
                if not tool:
                    raise FileNotFoundError()
                raw = await run_tool(tool, "-v", "error", "-protocol_whitelist", "file",
                                     "-show_entries", "stream=codec_type,codec_name,width,height,pix_fmt:format=duration",
                                     "-of", "json", str(path))
                data = json.loads(raw)
                tracks = data["streams"]
                video = next(t for t in tracks if t.get("codec_type") == "video")
                audio = next((t for t in tracks if t.get("codec_type") == "audio"), {})
                details = (f"width={int(video['width'])} height={int(video['height'])} "
                           f"codec={_codec(video.get('codec_name'))} pix_fmt={_codec(video.get('pix_fmt'))} "
                           f"audio={_codec(audio.get('codec_name'))} "
                           f"seconds={float(data.get('format', {}).get('duration') or 0):.2f}")
    except Exception as exc:
        details = f"probe_error={type(exc).__name__}"
    diag("info", "X 文件 role=%s type=%s bytes=%s %s", role, kind, size, details)
