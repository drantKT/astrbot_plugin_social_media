"""Local job tickets shared by the actual delivery plugins. No payloads or URLs."""
import asyncio
import time
from dataclasses import dataclass
from secrets import token_hex


def owner(event):
    def read(name):
        method = getattr(event, name, None)
        return str(method() or "") if callable(method) else ""
    return tuple(map(read, ("get_platform_name", "get_self_id", "get_group_id", "get_sender_id")))


@dataclass
class Ticket:
    number: str
    key: tuple
    kind: str
    started: float
    phase: str = "准备中"
    stopping: bool = False
    uploading: bool = False
    ended: float | None = None
    worker: asyncio.Task | None = None

    def finish(self, phase):
        if self.ended is None:
            self.ended = time.monotonic()
            self.phase = phase
            self.worker = None

    def sending(self):
        self.uploading = True
        self.phase = "正在上传，无法撤回"

    def view(self):
        return {"编号": self.number, "类型": self.kind, "状态": self.phase,
                "耗时秒": int(((self.ended if self.ended is not None else time.monotonic()) - self.started)),
                "可取消": self.ended is None and not self.uploading and not self.stopping}

    async def stop(self, event):
        if self.key != owner(event) or not self.key[-1]:
            return "找不到本人任务。"
        if self.ended is not None:
            return "任务已结束，" + self.phase
        if self.uploading:
            return "已经开始上传到 QQ，无法撤回这次发送。"
        if self.stopping:
            return "已请求停止，等待当前步骤结束。"
        self.stopping = True
        self.phase = "停止中，等待当前步骤结束"
        # Only media owns an independently cancellable asyncio worker.
        if self.worker is not None:
            worker = self.worker
            if not worker.done():
                worker.cancel()
                await asyncio.wait({worker}, timeout=2)
            if worker.cancelled():
                self.finish("已取消")
                return "已取消这次媒体下载。"
            if self.ended is not None:
                return "任务已结束，" + self.phase
        return "已请求停止，不再发送文件，等待当前步骤结束。"


def tickets(plugin):
    now = time.monotonic()
    rows = getattr(plugin, "_media_jobs", None)
    if not isinstance(rows, dict):
        rows = {}
        plugin._media_jobs = rows
    done = sorted((x.ended, n) for n, x in rows.items() if x.ended is not None)
    for stamp, n in done:
        if now - stamp > 300:
            rows.pop(n)
    for _, n in done[:-128]:
        rows.pop(n, None)
    return rows


def begin(plugin, event, kind):
    rows = tickets(plugin)
    number = token_hex(4)
    while number in rows:
        number = token_hex(4)
    job = Ticket(number, owner(event), kind, time.monotonic())
    rows[number] = job
    return job


def mine(plugin, event):
    key = owner(event)
    if not (key[0] and key[1] and key[-1]):
        return []
    return [t for t in tickets(plugin).values() if t.key == key]


def summary(jobs):
    active = [t for t in jobs if t.ended is None]
    done = sorted((t for t in jobs if t.ended is not None), key=lambda t: -t.ended)
    rows = [t.view() for t in active + done[:5]]
    if not rows:
        return "本会话没有你的进行中任务或近五分钟的记录。"
    return "\n".join(f"{r['编号']} {r['类型']} · {r['状态']} · {r['耗时秒']}秒"
                     + (" · 可取消" if r["可取消"] else "") for r in rows)


async def cancel(event, jobs, number=""):
    options = [t for t in jobs if t.key == owner(event) and
               (t.number == number if number else t.ended is None)]
    if len(options) != 1:
        if not options:
            return "找不到对应的本人任务，请查看 /我的任务。"
        return "请指定任务，例如 /取消任务 " + options[0].number + "\n" + summary(options)
    target = options[0]
    return target.number + " " + target.kind + " · " + await target.stop(event)
