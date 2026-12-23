import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote

import aiohttp
import pytest
from aiocqhttp.exceptions import ActionFailed
from astrbot.api.event import MessageChain
from astrbot.api.message_components import At, AtAll, Image, Json, Nodes, Plain, Reply, Video
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent

from astrbot_plugin_social_media import network
from astrbot_plugin_social_media.main import SocialMediaPlugin, select_links
from astrbot_plugin_social_media.network import MediaError, PublicMedia, PublicResolver, TooLarge, validate_url
from astrbot_plugin_social_media.platforms import Media, VideoSource, resolve_media


@pytest.fixture(autouse=True)
def isolate_diagnostics(monkeypatch):
    from astrbot_plugin_social_media import main
    monkeypatch.setattr(main, "_DIAG_LOGGER", logging.getLogger("test.social_media"))


BILI = "https://www.bilibili.com/video/BV1GJ411x7h7"
DOUYIN = "https://www.douyin.com/note/1234567"
VIDEO_URL = "https://v.example.bilivideo.com/video.mp4"
AUDIO_URL = "https://v.example.bilivideo.com/audio.m4s"
PHOTO_URL = "https://p.douyinpic.com/photo.jpeg"
WATERMARK_ROUTE = "https://aweme.snssdk.com/aweme/v1/playwm/?video_id=sample"
PLAY_ROUTE = "https://aweme.snssdk.com/aweme/v1/play/?video_id=sample"
DOUYIN_NODE = "https://sample01234.v1d.pkoplink.com/test.mp4"
DOUYIN_TESTED_NODE = "https://bvqhvjdhbjjhik.jspcdn.cn:20443/test.mp4"


def test_x_proxy_under_astrbot(monkeypatch):
    from astrbot_plugin_social_media import x_posts
    settings = {"https": "http://127.0.0.1:7890"}
    env = {"no": "localhost,127.0.0.1,::1"}
    monkeypatch.setattr(x_posts.request, "getproxies", lambda: env)
    monkeypatch.setattr(x_posts.request, "getproxies_registry", lambda: settings, raising=False)
    assert x_posts.local_proxy() == settings["https"]
    env["https"] = "http://127.0.0.1:9999"
    assert x_posts.local_proxy() == env.pop("https")
    settings["https"] = "http://remote.invalid:7890"
    assert x_posts.local_proxy() is None
    settings.clear()
    assert x_posts.local_proxy() is None


def test_x_post_links():
    links = [Plain("https://twitter.com/test/status/123/photo/1?s=20"),
             Plain("https://x.com/i/web/status/123"), card("https://x.com/test/status/123")]
    for item in links:
        assert select_links([item])[0] == ["https://x.com/i/status/123"]
    for url in ("https://x.com/test", "https://x.com.evil.org/test/status/123",
                "https://user@x.com/test/status/123", "https://x.com/test/status/123foo"):
        assert not select_links([Plain(url)])[0]


@pytest.mark.asyncio
async def test_x_mixed_forward(tmp_path, monkeypatch):
    from astrbot_plugin_social_media import x_posts
    async def screenshot(post, handle, body, note, target, proxy, cover):
        assert body == "A & B" and "部分媒体" in note and handle == "demo"
        target.write_bytes(b"\x89PNG\r\n\x1a\n")
        return "本地预览"
    monkeypatch.setattr(x_posts, "screenshot", screenshot)
    plugin = bare_plugin(tmp_path)
    plugin.large_job_seconds = plugin.large_download_seconds = 120
    plugin.tools_dir = tmp_path
    plugin.video_limit = 10000000
    plugin.resolver = None
    bot = SimpleNamespace(call_action=AsyncMock())
    photo = {"type": "photo", "media_url_https": "https://pbs.twimg.com/media/a.jpg",
             "url": "https://t.co/img"}
    variants = [{"content_type": "video/mp4", "bitrate": rate,
                 "url": f"https://video.twimg.com/{rate}.mp4"} for rate in (10, 20)]
    video = {"type": "video", "video_info": {"variants": variants}}
    post = {"id_str": "123", "__typename": "Tweet", "user": {"screen_name": "demo"},
            "text": "A &amp; B https://t.co/img", "mediaDetails": [
                video, photo, dict(video, type="animated_gif"), dict(photo, media_url_https="https://invalid.example/")]}
    monkeypatch.setattr(x_posts.XClient, "read", AsyncMock(return_value=("", json.dumps(post))))

    async def download(self, url, target, limit, kind, referer):
        assert url in (photo["media_url_https"], variants[1]["url"])
        return target.write_bytes(b"0000ftyp" if kind == "video" else b"\xff\xd8\xff")

    monkeypatch.setattr(x_posts.XClient, "download", download)
    event = FakeEvent([Plain("https://x.com/demo/status/123?s=20")])
    event.get_sender_id = lambda: "12345"

    async def send(chain):
        await AiocqhttpMessageEvent.send_message(bot, chain, is_group=True, session_id="44")

    event.send = send
    await finish_share(plugin, event)
    event.parts = [Plain("https://twitter.com/demo/status/123")]
    await finish_share(plugin, event)
    bot.call_action.assert_awaited_once()
    call = bot.call_action.await_args
    assert call.args == ("send_group_forward_msg",)
    parts = [n["data"]["content"][0] for n in call.kwargs["messages"]]
    assert [part["type"] for part in parts] == ["image", "video", "image", "video"]
    assert parts[1]["data"]["file"] != parts[3]["data"]["file"]
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_x_rejected_forward_never_splits(tmp_path):
    plugin = bare_plugin(tmp_path)
    plugin.compose = AsyncMock(return_value=MessageChain([Plain("caption"), Image.fromURL(PHOTO_URL)]))
    event = FakeEvent([At(qq=42), Plain("https://x.com/demo/status/123")], ActionFailed({"retcode": 100}))
    await finish_share(plugin, event)
    assert len(event.sent) == 1 and isinstance(event.sent[0].chain[0], Nodes)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["success", "disabled", "wrong_id", "bad_host"])
async def test_x_tombstone_fallback(tmp_path, monkeypatch, mode):
    from astrbot_plugin_social_media import x_posts
    monkeypatch.setattr(x_posts, "screenshot", AsyncMock(side_effect=TimeoutError()))
    plugin = bare_plugin(tmp_path)
    plugin.video_limit = 1000000
    plugin.large_download_seconds = 60
    plugin.resolver = None
    plugin.x_public_fallback = mode != "disabled"
    src = "https://video.twimg.com/demo.mp4" if mode != "bad_host" else "https://example.org/a.mp4"
    tweet = {"id": "987" if mode == "wrong_id" else "123", "text": "hello",
             "author": {"screen_name": "demo"}, "media": {"all": [{"type": "video", "url": src}]}}
    read = AsyncMock(side_effect=[("", '{"__typename":"TweetTombstone"}'),
                                  ("", json.dumps({"code": 200, "tweet": tweet}))])
    monkeypatch.setattr(x_posts.XClient, "read", read)
    plugin.get_video = AsyncMock(return_value=Video.fromURL(src))
    url = "https://x.com/demo/status/123?s=secret"
    if mode in ("disabled", "wrong_id"):
        with pytest.raises(MediaError):
            await x_posts.compose_x(plugin, url, tmp_path)
    else:
        chain = await x_posts.compose_x(plugin, url, tmp_path)
        assert "hello" in chain.chain[0].text
        assert len(chain.chain) == (2 if mode == "success" else 1)
    assert plugin.get_video.await_count == int(mode == "success")
    if mode == "disabled":
        assert read.await_count == 1
    else:
        assert read.await_args.args == ("https://api.fxtwitter.com/status/123",)


@pytest.mark.asyncio
async def test_x_timeout_recovery(tmp_path, monkeypatch):
    from astrbot_plugin_social_media import x_posts
    plugin = bare_plugin(tmp_path)
    plugin.video_limit, plugin.large_download_seconds, plugin.resolver = 1000000, 60, None
    tweet = {"tweetID":"123","text":"recovered","user_screen_name":"demo"}
    read = AsyncMock(side_effect=[TimeoutError(), TimeoutError(),
                                 ("", json.dumps(tweet))])
    monkeypatch.setattr(x_posts.XClient, "read", read)
    monkeypatch.setattr(x_posts, "screenshot", AsyncMock(side_effect=TimeoutError()))
    chain = await x_posts.compose_x(plugin, "https://x.com/i/status/123", tmp_path)
    assert read.await_count == 3 and "recovered" in chain.chain[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [True, False])
async def test_x_readable_resource_without_delivery(tmp_path, monkeypatch, late):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    rid = "abcdefgh123"
    error = ActionFailed({"retcode":1200,"wording":f"发送转发消息（res_id：{rid} 失败"})
    event = FakeEvent([], error)
    event.stopped = True
    event.message_obj = SimpleNamespace(message_id="123")
    anchor = dict(group_id=44, user_id=333333, message_id=123, real_seq="53")
    card = dict(group_id=44, user_id=42, message_id=124, real_seq="53",
                message=[{"type":"forward","data":{"id":rid}}])
    history = {"messages":[anchor, card]}
    third = {"messages":[anchor, dict(card, real_seq="54")]} if late else history
    calls = AsyncMock(side_effect=[history, history, {"messages":[{},{}]}, third, {"message_id":125}])
    event.bot = SimpleNamespace(call_action=calls)
    preview = tmp_path / "preview.png"
    preview.write_bytes(b"\x89PNG\r\n\x1a\n")
    original = tmp_path / "original.jpg"
    original.write_bytes(b"original")
    chain = MessageChain([Image.fromFileSystem(preview), Image.fromFileSystem(original)])
    send = bare_plugin(tmp_path).send_share(event, chain, "https://x.com/i/status/123")
    if late:
        with pytest.raises(ActionFailed):
            await send
    else:
        assert await send == 1
    assert calls.await_count == (4 if late else 5)
    if not late:
        assert calls.await_args.args[0] == "send_group_forward_msg"
        nodes = calls.await_args.kwargs["messages"]
        assert len(nodes)==1 and [p["type"] for p in nodes[0]["data"]["content"]] == ["text","image"]
        assert nodes[0]["data"]["content"][1]["data"]["file"] == "base64://b3JpZ2luYWw="


@pytest.mark.asyncio
async def test_x_author_after_transient_404_and_cache(tmp_path, monkeypatch):
    from astrbot_plugin_social_media import x_posts
    from astrbot_plugin_social_media.cards import x_lookup_link
    import aiohttp
    plugin = bare_plugin(tmp_path)
    plugin.video_limit, plugin.large_download_seconds, plugin.resolver = 1000000, 60, None
    pid = "1000000000000000001"
    original = f"https://twitter.com/sample_user/status/{pid}?s=19"
    canonical = select_links([Plain(original)])[0][0]
    url = x_lookup_link(canonical, ["https://x.com/wrong/status/12", original])
    assert url == f"https://x.com/sample_user/status/{pid}"
    assert x_lookup_link(canonical, [original.replace("twitter.com","twitter.com.invalid")]) == canonical
    tomb = ("", '{"__typename":"TweetTombstone"}')
    tweet = {"tweetID":pid,"text":"ok","user_screen_name":"sample_user"}
    read = AsyncMock(side_effect=[tomb, aiohttp.ClientResponseError(None, (), status=404),
                                  ("", json.dumps(tweet)), tomb])
    monkeypatch.setattr(x_posts.XClient, "read", read)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(x_posts, "screenshot", AsyncMock(side_effect=TimeoutError()))
    for address in (url, canonical):
        chain = await x_posts.compose_x(plugin,address,tmp_path)
        assert "ok" in chain.chain[0].text
    assert read.await_count == 4
    assert read.await_args_list[2].args[0] == f"https://api.vxtwitter.com/sample_user/status/{pid}"


@pytest.mark.asyncio
async def test_x_404_bounded_and_wrong_id_not_accepted(monkeypatch):
    from astrbot_plugin_social_media import x_posts
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    read = AsyncMock(return_value=("", '{"code":404}'))
    client = SimpleNamespace(read=read,diagnostic=None)
    with pytest.raises(x_posts.MissingPost):
        await x_posts.fallback_post(client,"123")
    assert read.await_count == 3
    read.reset_mock()
    read.return_value = ("", '{"code":200,"tweet":{"id":"321","text":"wrong"}}')
    with pytest.raises(MediaError):
        await x_posts.fallback_post(client,"123")
    assert read.await_count == 1


@pytest.mark.asyncio
async def test_x_vx_media_and_author_retry(monkeypatch):
    from astrbot_plugin_social_media import x_posts
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    photo = "https://pbs.twimg.com/media/example.jpg"
    vx = {"tweetID":"123","user_screen_name":"demo","text":"hello",
          "media_extended":[{"type":"image","url":photo}]}
    missing = ("", '{"code":404}')
    read = AsyncMock(side_effect=[missing, ("",json.dumps(vx))])
    client = SimpleNamespace(read=read,diagnostic=None)
    post = await x_posts.fallback_post(client,"123","demo")
    assert post["mediaDetails"] == [{"type":"photo","media_url_https":photo}]
    assert post["user"]["screen_name"] == "demo"
    read.side_effect = [missing, ("",json.dumps(vx))]
    with pytest.raises(MediaError):
        await x_posts.fallback_post(client,"456","demo")
    read.side_effect = [missing,missing,("",'{"code":200,"tweet":{"id":"123","text":"hi"}}')]
    await x_posts.fallback_post(client,"123","demo")
    assert read.await_args.args[0] == "https://api.fxtwitter.com/demo/status/123"


def test_x_preview_no_external_html():
    from astrbot_plugin_social_media.x_preview import preview_html
    post = {"id_str": "12", "user": {"name": "<script>", "avatar_url": "https://invalid.example/a.jpg"},
            "mediaDetails": [{"type":"video","media_url_https":"https://pbs.twimg.com/thumb/test.jpg"}]}
    markup = preview_html(post, "demo", "A & B\n<img src=x>", "")
    assert "<script>" not in markup and "invalid.example" not in markup
    assert "A &amp; B\n&lt;img src=x&gt;" in markup and "▶" in markup
    assert "https://pbs.twimg.com/thumb/test.jpg" in markup and "x.com/demo/status/12" in markup


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["late", "retry", "missing", "wrong_group", "other", "error", "rejected",
                                  "zero", "json_zero", "no_seq", "zero_then_positive", "no_receipt",
                                  "stable", "changed", "duplicate", "uncovered", "stable_rejected",
                                  "independent", "readable", "lookup_error"])
async def test_x_forward_confirmation(tmp_path, monkeypatch, mode):
    plugin = bare_plugin(tmp_path)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    rid = "abcd+EFG/123"
    error = ActionFailed({"retcode": 1200, "wording": f"发送转发消息（res_id：{rid} 失败"})
    event = FakeEvent([], error)
    event.stopped = True
    event.message_obj = SimpleNamespace(message_id="123")
    request = {"group_id": 55 if mode == "wrong_group" else 44, "message_id": 123, "user_id": 12345}
    answer = {"group_id": 44, "message_id": 124, "message_seq": 124, "user_id": 42,
              "message": [{"type": "forward", "data": {"id": "unknown" if mode == "other" else rid}}]}
    if mode == "json_zero":
        card_data = {"app": "com.tencent.multimsg", "meta": {"detail": {"resid": rid}}}
        answer["message"] = [{"type": "json", "data": {"data": json.dumps(card_data)}}]
    if mode != "no_seq":
        answer["real_seq"] = "53" if mode == "late" else "0"
    history = {"messages": [] if mode == "missing" else [request]}
    if mode in ("zero", "json_zero", "no_seq", "zero_then_positive", "no_receipt"):
        history = {"messages": [request, answer]}
    second = {"messages": [request, answer]} if mode in ("late", "other") else history
    if mode in ("stable", "changed", "duplicate", "uncovered", "stable_rejected", "independent"):
        request["real_seq"] = "52" if mode == "independent" else "53"
        candidate = dict(answer, real_seq="53")
        history = {"messages": [request, candidate]}
        second = history
        if mode == "changed":
            second = {"messages": [request, dict(candidate, real_seq="54")]}
        if mode == "duplicate":
            second = {"messages": [request, candidate, dict(candidate, message_id=125)]}
        if mode == "uncovered":
            second = {"messages": [candidate]}
    if mode == "zero_then_positive":
        second = {"messages": [request, dict(answer, real_seq="54")]}
    receipt = {} if mode == "no_receipt" else {"message_id": 9}
    lookup = ActionFailed({"retcode": 200, "message": "protocolFallbackLogic: 找不到相关的聊天记录"})
    if mode == "readable":
        lookup = {"messages": [{"message": []}]}
    elif mode == "lookup_error":
        lookup = TimeoutError()
    calls = AsyncMock(side_effect=[history, second, lookup,
                                  *([second] if mode in ("stable", "stable_rejected") else []),
                                  error if mode in ("rejected", "stable_rejected") else receipt, receipt])
    if mode == "error":
        calls.side_effect = TimeoutError()
    event.bot = SimpleNamespace(call_action=calls)
    clip = tmp_path / "video.mp4"
    clip.write_bytes(b"0000ftyp")
    chain = MessageChain([Plain("hello"), Video.fromFileSystem(clip)])
    if mode == "stable_rejected":
        preview = tmp_path / "x-post.png"
        preview.write_bytes(b"\x89PNG\r\n\x1a\n")
        chain.chain[0] = Image.fromFileSystem(preview)
    if mode == "stable":
        from astrbot_plugin_social_media import x_posts
        plugin.resolver = None
        plugin.large_download_seconds = 30
        alternate = VideoSource("https://video.twimg.com/second.mp4")
        chain = x_posts.XChain(chain.chain, alternate=alternate, remaining=2345)
        plugin.get_video = AsyncMock(return_value=Video.fromFileSystem(tmp_path / "lower.mp4"))
    task = plugin.send_share(event, chain, "https://x.com/i/status/123")
    if mode in ("zero", "json_zero", "retry", "stable"):
        assert await task == 1
    else:
        with pytest.raises(ActionFailed):
            await task
    assert all(isinstance(item.chain[0], Nodes) for item in event.sent)
    assert len(event.sent) == 1
    rejected = mode in ("rejected", "stable_rejected")
    if rejected:
        notice = calls.await_args.kwargs["messages"]
        assert len(notice) == 1
        content = notice[0]["data"]["content"]
        expected = ["image", "text"] if mode == "stable_rejected" else ["text"]
        assert [p["type"] for p in content] == expected
        assert "https://x.com/i/status/123" in content[-1]["data"]["text"]
    actions = [call.args[0] for call in calls.await_args_list]
    if mode in ("retry", "rejected", "zero", "json_zero", "no_receipt", "stable", "stable_rejected"):
        assert actions == ["get_group_msg_history", "get_group_msg_history", "get_forward_msg",
                           *(["get_group_msg_history"] if mode in ("stable", "stable_rejected") else []),
                           "send_group_forward_msg"] + (["send_group_forward_msg"] if rejected else [])
        retry = calls.await_args_list[actions.index("send_group_forward_msg")].kwargs
        assert retry["group_id"] == 44 and retry["self_id"] == 42
        first = "text"
        assert [n["data"]["content"][0]["type"] for n in retry["messages"]] == [first, "video"]
        assert rid not in str(retry["messages"])
        if mode == "stable":
            client, media, _ = plugin.get_video.await_args.args
            assert media.videos == (alternate,) and client.download_budget == 2345
            assert "lower.mp4" in str(retry["messages"])
    elif mode in ("readable", "lookup_error"):
        assert actions == ["get_group_msg_history", "get_group_msg_history", "get_forward_msg"]
    else:
        assert set(actions) == {"get_group_msg_history"}


def card(url):
    return Json(data={"meta": {"detail_1": {"desc": BILI, "qqdocurl": url}}})


def test_direct_links_take_precedence_over_quoted_card():
    reply = Reply(id=1, chain=[card(DOUYIN)])
    assert select_links([reply, Plain("看这个 " + BILI + "。")]) == ([BILI], False)
    assert select_links([reply, Plain("解析一下")]) == ([DOUYIN], False)
    assert select_links([card(DOUYIN)]) == ([DOUYIN], False)
    assert select_links([Reply(id=1), Plain("解析一下")]) == ([], True)
    assert select_links([Reply(id=1), Plain("之前说什么？")]) == ([], False)


def bili_miniapp(path):
    return Json(data={
        "app": "com.tencent.miniapp_01",
        "meta": {"detail_1": json.dumps({
            "appid": 1109937557, "pcJumpUrl": "https://www.bilibili.com/",
            "jumpUrl": "https://m.q.qq.com/a/p/opaque?path=" + quote(path, safe=""),
        })},
    })


@pytest.mark.parametrize("path,expected", [
    ("pages/video/video?bvid=BV1GJ411x7h7&aid=12", BILI),
    ("pages/video/video?aid=av12", "https://www.bilibili.com/video/av12"),
    ("pages/opus/opus?id=12345", "https://www.bilibili.com/opus/12345"),
])
def test_miniapp_card_recovers_platform_route_in_stringified_json(path, expected):
    assert select_links([Reply(id=1, chain=[bili_miniapp(path)])]) == ([expected], False)


def test_douyin_card_with_modal_id_and_known_source():
    share = Json(data={"meta": {
        "appName": "抖音", "modal_id": "7000000000000000000", "pagePath": "pages/note/note"
    }})
    assert select_links([share]) == (["https://www.douyin.com/note/7000000000000000000"], False)
    assert select_links([Json(data={"appid": 42, "modal_id": "7000000000000000000"})]) == ([], False)


def test_card_reads_short_link_from_nonstandard_field():
    link = "https://bili2233.cn/example"
    assert select_links([Json(data={"meta": {"pages": [{"webpageUrl": link}]}})]) == ([link], False)
    wrapper = "https://m.q.qq.com/a/p/opaque?url=" + quote(link, safe="")
    assert select_links([Json(data={"pcJumpUrl": wrapper})]) == ([link], False)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/a", "http://[::1]/a", "http://169.254.169.254/a",
    "https://b23.tv.evil.example", "https://b23.tv@evil.example",
    "https://b23.tv:3000", "file:///C:/x", "https://b23.tv\\@example.test",
])
def test_rejects_unsupported_destinations(url):
    with pytest.raises(MediaError):
        validate_url(url)


@pytest.mark.parametrize("address", ["127.0.0.1", "192.168.1.10", "::ffff:127.0.0.1", "224.0.0.1"])
def test_rejects_non_public_dns_answers(address):
    async def run():
        resolver = PublicResolver()
        resolver.resolver.resolve = AsyncMock(return_value=[{"host": address}])
        with pytest.raises(MediaError):
            await resolver.resolve("b23.tv")
        await resolver.close()

    asyncio.run(run())


def test_redirect_to_local_address_is_rejected_before_connection():
    class Redirect:
        url = BILI
        status = 302
        headers = {"Location": "http://127.0.0.1/private"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    requests = []

    def request(url, **kwargs):
        requests.append(url)
        return Redirect()

    with pytest.raises(MediaError):
        asyncio.run(PublicMedia(SimpleNamespace(get=request)).final_url(BILI))
    assert requests == [BILI]


@pytest.mark.parametrize("redirect, allowed", [
    ("https://v1.douyinvod.com/file.mp4", True),
    ("https://www.bilibili.com/video/BV1GJ411x7h7", False),
    ("https://v1.douyinvod.com.example.net/file.mp4", False),
    ("http://v1.douyinvod.com/file.mp4", False),
])
def test_douyin_play_redirect_must_stay_on_public_media_cdn(redirect, allowed):
    calls = []

    class Response:
        def __init__(self, url):
            self.url = url
            self.status = 302 if url == WATERMARK_ROUTE else 200
            self.headers = {"Location": redirect}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def raise_for_status(self):
            return None

    def request(url, **kwargs):
        calls.append(url)
        return Response(url)

    media = PublicMedia(SimpleNamespace(get=request))
    if allowed:
        assert asyncio.run(media.final_url(WATERMARK_ROUTE)) == redirect
        assert calls == [WATERMARK_ROUTE, redirect]
    else:
        with pytest.raises(MediaError):
            asyncio.run(media.final_url(WATERMARK_ROUTE))
        assert calls == [WATERMARK_ROUTE]


@pytest.mark.parametrize("mode", ["complete", "partial", "node_redirects", "unrelated_start"])
@pytest.mark.parametrize("delegated_node", [DOUYIN_NODE, DOUYIN_TESTED_NODE])
def test_douyin_video_uses_one_delegated_node_and_requires_complete_range(tmp_path, mode, delegated_node):
    cdn = "https://v1.douyinvod.com/test.mp4"
    transitions = {WATERMARK_ROUTE: cdn, cdn: delegated_node}
    if mode == "node_redirects":
        transitions[delegated_node] = cdn
    calls = []

    class Content:
        async def iter_chunked(self, amount):
            yield b"0000ftyp"

    class Response:
        content = Content()
        content_type = "video/mp4"
        content_length = 8

        def __init__(self, url):
            self.url = url
            self.status = 302 if url in transitions else 206
            self.headers = {"Location": transitions[url]} if self.status == 302 else {
                "Content-Range": "bytes 0-7/16" if mode == "partial" else "bytes 0-7/8",
            }

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def raise_for_status(self):
            return None

    def request(url, **kwargs):
        calls.append((url, kwargs["headers"].get("Range")))
        return Response(url)

    client = PublicMedia(SimpleNamespace(get=request))
    target = tmp_path / "video.mp4"
    origin = cdn if mode == "unrelated_start" else WATERMARK_ROUTE
    if mode == "complete":
        assert asyncio.run(client.download(origin, target, 100, "video", DOUYIN)) == 8
        assert target.read_bytes() == b"0000ftyp"
    else:
        with pytest.raises(MediaError):
            asyncio.run(client.download(origin, target, 100, "video", DOUYIN))
        assert not target.exists()
    if mode == "unrelated_start":
        assert calls == [(cdn, None)]
    else:
        attempts = 2 if mode == "partial" else 1
        assert calls == [(url, "bytes=0-") for url in (WATERMARK_ROUTE, cdn, delegated_node)] * attempts
    with pytest.raises(MediaError):
        validate_url(delegated_node)


@pytest.mark.parametrize("url", [
    "http://bvqhvjdhbjjhik.jspcdn.cn:20443/test.mp4",
    "https://user@bvqhvjdhbjjhik.jspcdn.cn:20443/test.mp4",
    "https://127.0.0.1:8443/test.mp4",
    "https://192.168.1.10:8443/test.mp4",
    "https://localhost:8443/test.mp4",
    "https://example.com:80/test.mp4",
])
def test_additional_douyin_distribution_node_rejects_other_addresses(url):
    assert not network.is_douyin_delegated_node(url)


def test_douyin_delegated_node_accepts_any_https_public_cdn_from_douyinvod():
    assert network.is_douyin_delegated_node("https://any-new-node.examplecdn.com:58001/video.mp4")
    assert network.is_douyin_delegated_node("https://249c48a0.ydycdn.cn:58001/video.mp4")


@pytest.mark.parametrize("url", [
    "http://aweme.snssdk.com/aweme/v1/playwm/",
    "http://aweme.snssdk.com/aweme/v1/play/",
    "https://aweme.snssdk.com/aweme/v1/play/../",
    "https://other.snssdk.com/aweme/v1/play/",
    "https://aweme.snssdk.com/aweme/v1/playwm/../",
    "https://other.snssdk.com/aweme/v1/playwm/",
])
def test_only_exact_https_play_endpoints_are_allowed(url):
    with pytest.raises(MediaError):
        validate_url(url)


def test_each_douyin_guest_client_visits_home_and_discards_its_own_session(monkeypatch):
    sessions = []

    class Landing:
        status = 200
        content = SimpleNamespace(read=AsyncMock(return_value=b"page"))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def raise_for_status(self):
            return None

    class Session:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.calls = []
            self.closed = False
            sessions.append(self)

        def get(self, url, **kwargs):
            self.calls.append(url)
            return Landing()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            self.closed = True

    monkeypatch.setattr(network.aiohttp, "TCPConnector", lambda **kwargs: kwargs)
    monkeypatch.setattr(network.aiohttp, "ClientSession", Session)

    async def run():
        for _ in range(2):
            async with network.douyin_guest_client(object(), 100, 150) as client:
                assert client.session.calls == [network.DOUYIN_GUEST_HOME]
                assert not client.session.kwargs["trust_env"]
                assert "iPhone" in client.session.kwargs["headers"]["User-Agent"]
                assert not client.session.closed

    asyncio.run(run())
    assert all(s.closed for s in sessions)
    assert sessions[0].kwargs["cookie_jar"] is not sessions[1].kwargs["cookie_jar"]


class FixtureClient:
    def __init__(self, short_target, replies):
        self.short_target = short_target
        self.replies = replies

    async def final_url(self, url):
        return self.short_target

    async def read(self, url, **kwargs):
        for fragment, fixture in self.replies.items():
            if fragment in url:
                return fixture if isinstance(fixture, tuple) else (url, json.dumps({"code": 0, "data": fixture}).encode())
        raise AssertionError(url)


def test_bilibili_short_link_direct_mp4_and_dash():
    client = FixtureClient(BILI, {
        "web-interface/view?": {"cid": 42, "title": "测试", "owner": {"name": "作者"}},
        "qn=80&fnval=1": {"quality": 64, "format": "mp4720", "durl": [{"url": VIDEO_URL}]},
    })

    async def read(url, **kwargs):
        if "fnval=16" in url:
            data = {"dash": {
                "audio": [{"baseUrl": "https://unlisted.example/audio", "backupUrl": [AUDIO_URL]}],
                "video": [{"bandwidth": 100, "codecs": "avc1.123", "base_url": VIDEO_URL}],
            }}
            return url, json.dumps({"code": 0, "data": data}).encode()
        return await client.read(url, **kwargs)

    media = asyncio.run(resolve_media(SimpleNamespace(final_url=client.final_url, read=read), "https://b23.tv/test"))
    assert media.videos == (VideoSource(VIDEO_URL), VideoSource(VIDEO_URL, AUDIO_URL))


def test_bilibili_dynamic():
    photo = "https://i0.hdslb.com/test.png"
    client = FixtureClient(None, {"dynamic/v1/detail": {
        "item": {"modules": {
            "module_author": {"name": "作者"},
            "module_dynamic": {"major": {"opus": {"summary": {"text": "正文"}, "pics": [{"url": photo}]}}},
        }},
    }})
    media = asyncio.run(resolve_media(client, "https://www.bilibili.com/opus/123456"))
    assert (media.title, media.author, media.images) == ("正文", "作者", (photo,))


@pytest.mark.parametrize("url, field, expected", [
    (DOUYIN, {"images": [{"url_list": [PHOTO_URL]}]}, (PHOTO_URL,)),
    ("https://www.douyin.com/video/1234567",
     {"video": {"bit_rate": None, "play_addr": {"url_list": [WATERMARK_ROUTE]}}},
     (VideoSource(PLAY_ROUTE), VideoSource(WATERMARK_ROUTE))),
])
def test_douyin_short_link_and_share_payload(url, field, expected):
    item = {"aweme_id": "1234567", "desc": "分享内容", "author": {"nickname": "作者"}, **field}
    page = ("<script>window._ROUTER_DATA = " + json.dumps({"loaderData": {"items": [item]}}) + "</script>").encode()
    client = FixtureClient(None, {"v.douyin.com": (url, page)})
    media = asyncio.run(resolve_media(client, "https://v.douyin.com/sample/"))
    assert (media.title, media.author, media.images or media.videos) == ("分享内容", "作者", expected)


class FakeEvent:
    def __init__(self, parts, error=None):
        self.parts = parts
        self.stopped = False
        self.sent = []
        self.error = error

    def get_platform_name(self):
        return "aiocqhttp"

    def get_self_id(self):
        return "42"

    def get_group_id(self):
        return "44"

    def get_messages(self):
        return self.parts

    def stop_event(self):
        self.stopped = True

    async def send(self, chain):
        assert self.stopped
        self.sent.append(chain)
        if self.error and len(self.sent) == 1:
            raise self.error


async def finish_share(plugin, event):
    await plugin.handle_share(event)
    await asyncio.gather(*(job.task for job in plugin.jobs.values()))


@pytest.mark.asyncio
async def test_background_download_is_isolated_and_can_be_cancelled(tmp_path):
    plugin = bare_plugin(tmp_path)
    started = asyncio.Event()

    async def compose(url, work):
        started.set()
        await asyncio.Event().wait()

    plugin.compose = AsyncMock(side_effect=compose)

    async def receive(text, sender="12345"):
        event = FakeEvent([At(qq=42), Plain(text)])
        event.get_sender_id = lambda: sender
        await asyncio.wait_for(plugin.handle_share(event), timeout=1)
        return event

    assert (await receive(BILI)).stopped
    await asyncio.wait_for(started.wait(), timeout=1)
    assert not (await receive("今天过得怎么样")).stopped
    assert "没有进行中" in (await receive("取消视频下载", "67890")).sent[0].chain[0].text
    assert "已用" in (await receive("视频下载进度")).sent[0].chain[0].text
    assert not (await receive(BILI)).sent
    plugin.compose.assert_awaited_once()
    assert "已取消" in (await receive("取消视频下载")).sent[0].chain[0].text
    assert not plugin.jobs and not plugin.active_paths and not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_upload_is_not_cancelled_and_shutdown_keeps_unconfirmed_file(tmp_path):
    plugin = bare_plugin(tmp_path)
    uploading = asyncio.Event()

    async def send_share(event, chain, url):
        uploading.set()
        await asyncio.Event().wait()

    plugin.send_share = send_share
    plugin.compose = AsyncMock(return_value=MessageChain([Plain("媒体")]))
    plugin.sweeper = plugin.session = plugin.resolver = None
    event = FakeEvent([At(qq=42), Plain(BILI)])
    event.get_sender_id = lambda: "12345"
    await plugin.handle_share(event)
    await asyncio.wait_for(uploading.wait(), timeout=1)
    cancel = FakeEvent([At(qq=42), Plain("取消视频下载")])
    cancel.get_sender_id = event.get_sender_id
    await plugin.handle_share(cancel)
    assert "已经开始上传" in cancel.sent[0].chain[0].text
    assert plugin.jobs
    await plugin.terminate()
    assert not plugin.jobs and not plugin.active_paths
    assert len(list(tmp_path.iterdir())) == 1


def bare_plugin(path):
    plugin = object.__new__(SocialMediaPlugin)
    plugin.root = path
    plugin.jobs = {}
    plugin._slots = asyncio.Semaphore(2)
    plugin.closing = False
    plugin.active_paths = set()
    plugin.large_send_seconds = 150
    return plugin


def test_unsupported_bili_miniapp_is_consumed_without_exposing_card_data(tmp_path, caplog):
    raw = {"app": "com.tencent.miniapp_01", "appid": 1109937557, "desc": "private-card-title"}
    event = FakeEvent([Reply(id=7, chain=[Json(data=raw)]), At(qq=42)])
    asyncio.run(finish_share(bare_plugin(tmp_path), event))
    assert event.stopped and len(event.sent) == 1
    assert "平台原链接" in event.sent[0].chain[0].text
    assert "private-card-title" not in caplog.text


@pytest.mark.parametrize("group_id", [44, 99])
def test_refetches_empty_reply_once_and_requires_the_same_group(tmp_path, group_id):
    event = FakeEvent([Reply(id=7), At(qq=42)])
    event.bot = SimpleNamespace(call_action=AsyncMock(return_value={
        "group_id": group_id, "message_type": "group", "message_id": 7,
        "message": [{"type": "json", "data": {"data": bili_miniapp("pages/video/video?bvid=BV1GJ411x7h7").data}}],
    }))
    plugin = bare_plugin(tmp_path)

    async def compose(url, work):
        assert event.stopped and url == BILI
        output = work / "video.mp4"
        output.write_bytes(b"0000ftyp")
        return MessageChain([Video.fromFileSystem(output)])

    plugin.compose = AsyncMock(side_effect=compose)
    asyncio.run(finish_share(plugin, event))
    event.bot.call_action.assert_awaited_once_with("get_msg", message_id=7, self_id=42)
    assert event.stopped and len(event.sent) == 1
    if group_id == 44:
        plugin.compose.assert_awaited_once()
        assert isinstance(event.sent[0].chain[0], Video)
    else:
        plugin.compose.assert_not_awaited()
        assert "平台原链接" in event.sent[0].chain[0].text


@pytest.mark.parametrize("at", [At(qq="17"), AtAll()])
def test_ignores_messages_addressed_elsewhere(tmp_path, at):
    event = FakeEvent([Plain(BILI)] + ([at] if at else []))
    event.get_sender_id = lambda: "123456"
    asyncio.run(finish_share(bare_plugin(tmp_path), event))
    assert not event.stopped and not event.sent


@pytest.mark.parametrize("error, texts, leftovers", [
    (None, 1, 0),
    (ActionFailed({"retcode": 100}), 2, 0),
    (TimeoutError(), 2, 1),
])
def test_owns_event_before_download_and_cleans_up_according_to_send_result(tmp_path, error, texts, leftovers):
    event = FakeEvent([At(qq=42), card(BILI)], error)
    plugin = bare_plugin(tmp_path)

    async def compose(url, work):
        assert event.stopped and url == BILI
        assert work in plugin.active_paths
        output = work / "demo.mp4"
        output.write_bytes(b"0000ftyp")
        return MessageChain([Video.fromFileSystem(output)])

    plugin.compose = compose
    asyncio.run(finish_share(plugin, event))
    assert len(event.sent) == texts
    assert isinstance(event.sent[0].chain[0], Video)
    if texts > 1:
        assert BILI in event.sent[1].chain[0].text
    assert len(list(tmp_path.iterdir())) == leftovers
    assert not plugin.jobs and not plugin.active_paths


@pytest.mark.parametrize("error", [TooLarge(), TimeoutError()])
def test_video_tries_a_smaller_candidate_after_size_limit_or_timeout(tmp_path, error):
    plugin = bare_plugin(tmp_path)
    plugin.tools_dir = Path("does-not-exist")
    plugin.executable = lambda name: None
    plugin.video_limit = 16
    second_url = VIDEO_URL + "?small"

    async def download(url, target, limit, kind, referer):
        if url == VIDEO_URL:
            target.write_bytes(b"partial")
            raise error
        target.write_bytes(b"0000ftyp")
        return 8

    client = SimpleNamespace(download=AsyncMock(side_effect=download))
    media = Media("", "", "", (VideoSource(VIDEO_URL), VideoSource(second_url)))
    assert isinstance(asyncio.run(plugin.get_video(client, media, tmp_path)), Video)
    assert client.download.await_count == 2


def test_onebot_send_uses_larger_timeout_only_for_large_video(tmp_path):
    plugin = bare_plugin(tmp_path)
    plugin.large_send_seconds = 155
    file = tmp_path / "demo.mp4"
    file.write_bytes(b"tiny")
    chain = MessageChain([Video.fromFileSystem(file)])
    assert plugin.send_timeout(chain) == 35
    with file.open("r+b") as stream:
        stream.truncate(network.SMALL_MEDIA_BYTES + 1)
    assert plugin.send_timeout(chain) == 155


@pytest.mark.parametrize("url, limit, kind, seconds", [
    (VIDEO_URL, 100, "image", 20),
    (VIDEO_URL, 100, "video", 123),
    (VIDEO_URL, 10, "video", 20),
    (WATERMARK_ROUTE, 10, "video", 45),
])
def test_media_uses_bounded_timeout_for_kind_and_limit(tmp_path, url, limit, kind, seconds):
    class Content:
        async def iter_chunked(self, amount):
            yield b"0000ftyp"

    class Response:
        status = 200
        content_length = 8
        content = Content()
        content_type = kind + "/example"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def raise_for_status(self):
            return None

    def request(url, **kwargs):
        assert kwargs["timeout"].total == seconds
        return Response()

    target = tmp_path / "media"
    media = PublicMedia(
        SimpleNamespace(get=request), download_budget=100 * 1024 * 1024, large_download_seconds=123,
    )
    assert asyncio.run(media.download(url, target, limit * 1024 * 1024, kind, BILI)) == 8
    assert media.download_budget == 100 * 1024 * 1024 - 8


@pytest.mark.parametrize("fails_one", [False, True])
def test_gallery_downloads_all_available_images_and_sends_one_forward(tmp_path, fails_one):
    urls = tuple(PHOTO_URL + f"?image={i}" for i in range(12))
    plugin = bare_plugin(tmp_path)
    plugin.max_images = 60
    used = []

    async def download(url, target, limit, kind, referer):
        used.append(url)
        if fails_one and url == urls[3]:
            raise MediaError("样本图暂时不可用")
        target.write_bytes(b"\xff\xd8\xff" + bytes([len(used)]))
        client.download_budget -= 4
        return 4

    client = SimpleNamespace(download=download, download_budget=100 * 1024 * 1024)
    media = Media("测试相册", "公开作者", "https://www.douyin.com/", images=urls)

    async def compose(url, work):
        async with asyncio.timeout(80) as deadline:
            return await plugin.compose_media(client, media, url, work, deadline)

    plugin.compose = compose
    bot = SimpleNamespace(call_action=AsyncMock())
    event = FakeEvent([At(qq=42), Plain(DOUYIN)])

    async def send(chain):
        assert event.stopped and len(chain.chain) == 1 and isinstance(chain.chain[0], Nodes)
        await AiocqhttpMessageEvent.send_message(bot, chain, is_group=True, session_id="44")

    event.send = send
    asyncio.run(finish_share(plugin, event))
    assert used == list(urls)
    bot.call_action.assert_awaited_once()
    call = bot.call_action.await_args
    assert call.args == ("send_group_forward_msg",)
    assert call.kwargs["group_id"] == "44"
    nodes = call.kwargs["messages"]
    assert all(n["data"]["user_id"] == "42" and n["data"]["nickname"] == "群聊媒体解析" for n in nodes)
    assert nodes[0]["data"]["content"][0]["data"]["text"] == "测试相册\n作者 公开作者"
    images = [part for node in nodes for part in node["data"]["content"] if part["type"] == "image"]
    assert len(images) == 12 - fails_one
    if fails_one:
        assert DOUYIN in nodes[-1]["data"]["content"][0]["data"]["text"]
    else:
        assert all(part["type"] == "image" for part in nodes[-1]["data"]["content"])
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("error, expected_images, leftovers", [
    (ActionFailed({"retcode": 100}), 3, 0),
    (NotImplementedError(), 3, 0),
    (TimeoutError(), 0, 1),
])
def test_gallery_fallback_only_after_definite_forward_failure(tmp_path, error, expected_images, leftovers):
    event = FakeEvent([At(qq=42), Plain(DOUYIN)], error)
    plugin = bare_plugin(tmp_path)

    async def compose(url, work):
        pictures = []
        for index in range(10):
            file = work / f"test-{index}.jpg"
            file.write_bytes(b"\xff\xd8\xffsample")
            pictures.append(Image.fromFileSystem(file))
        return MessageChain([Plain("标题"), *pictures])

    plugin.compose = compose
    asyncio.run(finish_share(plugin, event))
    assert len(event.sent) == 2
    assert isinstance(event.sent[0].chain[0], Nodes)
    assert sum(isinstance(part, Image) for part in event.sent[1].chain) == expected_images
    assert DOUYIN in event.sent[1].chain[-1].text
    assert len(list(tmp_path.iterdir())) == leftovers


def test_picture_can_use_second_platform_provided_address(tmp_path):
    secondary = "https://p26.douyinpic.com/photo.jpeg"
    requested = []

    async def download(url, target, limit, kind, referer):
        requested.append(url)
        if url == PHOTO_URL:
            raise MediaError("样本地址不可用")
        target.write_bytes(b"\xff\xd8\xffsample")

    client = SimpleNamespace(download=download, download_budget=100)
    image = asyncio.run(bare_plugin(tmp_path).get_gallery_picture(
        client, (PHOTO_URL, secondary), tmp_path / "picture", DOUYIN,
    ))
    assert isinstance(image, Image)
    assert requested == [PHOTO_URL, secondary]


@pytest.mark.parametrize("first_error", [TimeoutError(), aiohttp.ServerDisconnectedError(), aiohttp.ClientPayloadError()])
def test_douyin_transport_failure_refreshes_the_playback_request_once(tmp_path, monkeypatch, first_error):
    async def timeout_then_succeed(url, target, limit, kind, referer):
        if target.exists():
            raise AssertionError("partial attempt was not removed")
        if download.await_count == 1:
            target.write_bytes(b"partial")
            raise first_error
        target.write_bytes(b"0000ftyp")
        return 8

    download = AsyncMock(side_effect=timeout_then_succeed)
    client = PublicMedia(SimpleNamespace())
    monkeypatch.setattr(client, "download_once", download)
    path = tmp_path / "video.mp4"
    assert asyncio.run(client.download(WATERMARK_ROUTE, path, 100, "video", DOUYIN)) == 8
    assert path.read_bytes() == b"0000ftyp"
    assert download.await_count == 2


@pytest.mark.parametrize("mode", ["recover", "offline", "wrong_id", "restricted", "expired", "bad_mp4", "budget"])
def test_video_recovery_limits_and_identity(tmp_path, monkeypatch, mode):
    from astrbot_plugin_social_media import main
    plugin = bare_plugin(tmp_path)
    plugin.video_limit = 100
    plugin.executable = lambda name: None
    plugin.saved_downloads = tmp_path
    client = PublicMedia(SimpleNamespace(), 100)
    old = Media("", "", DOUYIN, (VideoSource(WATERMARK_ROUTE),), douyin_video_id="1234567")
    new_url = WATERMARK_ROUTE + "2"
    new = Media("", "", DOUYIN, (VideoSource(new_url),),
                douyin_video_id="9999999" if mode == "wrong_id" else "1234567")
    resolve = AsyncMock(return_value=new)
    monkeypatch.setattr(main, "resolve_media", resolve)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    calls = []

    async def fetch(url, target, *args):
        assert not target.exists()
        calls.append(url)
        target.write_bytes(b"partial!")
        if mode == "restricted":
            raise MediaError("平台暂时限制访问")
        if mode == "bad_mp4":
            return 8
        if mode == "expired" and url != new_url:
            raise aiohttp.ClientResponseError(None, (), status=410)
        if mode == "budget":
            client.download_budget = 0
        if url != new_url or mode == "offline":
            raise aiohttp.ClientConnectionError("secret-url")
        target.write_bytes(b"0000ftyp")
        return 8

    client.download_once = fetch

    async def run():
        async with asyncio.timeout(10) as deadline:
            return await plugin.compose_media(client, old, DOUYIN, tmp_path, deadline)

    if mode in ("recover", "expired"):
        assert isinstance(asyncio.run(run()).chain[-1], Video)
        assert calls[-1] == new_url
    else:
        expected = {"wrong_id": "同一条视频", "restricted": "限制访问", "bad_mp4": "MP4"}
        with pytest.raises(MediaError, match=expected.get(mode, "连接失败")) as caught:
            asyncio.run(run())
        assert "secret-url" not in str(caught.value)
        assert not (tmp_path / "video.mp4").exists()
    assert resolve.await_count == int(mode in ("recover", "wrong_id", "offline", "expired"))
    assert len(calls) == {"recover": 3, "wrong_id": 2, "offline": 3, "expired": 2}.get(mode, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("saved, failed", [(False, False), (False, True), (True, False), (True, True)])
async def test_douyin_playback_first(tmp_path, saved, failed):
    validate_url(PLAY_ROUTE)
    plugin = bare_plugin(tmp_path)
    plugin.tools_dir = plugin.saved_downloads = tmp_path
    # This routing fixture uses a synthetic MP4 header, not a playable stream.
    plugin.executable = lambda name: None
    plugin.video_limit = 1000
    local = tmp_path / "douyin-123.mp4"
    if saved:
        local.write_bytes(b"0000ftyplocal")
    media = Media("", "", DOUYIN, (VideoSource(PLAY_ROUTE), VideoSource(WATERMARK_ROUTE)),
                  douyin_video_id="123")
    calls = []

    async def download(url, target, *args):
        calls.append(url)
        if failed and url == PLAY_ROUTE:
            raise MediaError("播放版不可用")
        return target.write_bytes(b"0000ftypremote")

    async with asyncio.timeout(10) as deadline:
        chain = await plugin.compose_media(SimpleNamespace(download=download), media, DOUYIN, tmp_path, deadline)
    assert calls == ([PLAY_ROUTE, WATERMARK_ROUTE] if failed and not saved else [PLAY_ROUTE])
    assert Path(chain.chain[-1].path) == (local if failed and saved else tmp_path / "video.mp4")


def test_verified_douyin_id_selects_matching_local_video_and_leaves_it_in_place(tmp_path):
    download_dir = tmp_path / "downloads"
    download_dir.mkdir()
    saved = download_dir / "douyin-1234567890.mp4"
    saved.write_bytes(b"0000ftyp")
    work = tmp_path / "work"
    work.mkdir()
    plugin = bare_plugin(work)
    plugin.saved_downloads = download_dir
    plugin.video_limit = 100
    plugin.get_video = AsyncMock()
    media = Media(
        "已保存的作品", "", "https://www.douyin.com/", (VideoSource(WATERMARK_ROUTE),),
        douyin_video_id="1234567890",
    )
    assert plugin.saved_douyin_video(Media("", "", "", douyin_video_id="../1234567890")) is None
    assert plugin.saved_douyin_video(Media("", "", "", douyin_video_id="1234567891")) is None

    async def compose():
        async with asyncio.timeout(80) as deadline:
            return await plugin.compose_media(SimpleNamespace(), media, DOUYIN, work, deadline)

    message = asyncio.run(compose())
    assert isinstance(message.chain[-1], Video)
    assert Path(message.chain[-1].path) == saved
    plugin.get_video.assert_not_awaited()
    assert saved.read_bytes() == b"0000ftyp"
    assert not list(work.iterdir())


XHS_ID = "a123456789abcdef01234567"
XHS_URL = "https://www.xiaohongshu.com/discovery/item/" + XHS_ID
XHS_SHORT = "http://xhslink.com/o/a12b345cd"
XHS_PHOTO = "https://sns-webpic-qc.xhscdn.com/pic"
XHS_VIDEO = "https://sns-video-v6.xhscdn.com/clip.mp4"


def test_xhs_links_and_card():
    assert select_links([Plain("复制到小红书 " + XHS_SHORT + "。")])[0] == [XHS_SHORT]
    assert select_links([Json(data={"meta":{"detail_1":{"qqdocurl":XHS_URL}}})])[0] == [XHS_URL]
    assert network.share_platform(XHS_URL.replace("discovery/item", "explore")+"?xsec_token=a") == "xiaohongshu"
    # 真实分享短链：xhslink.com 与 xhslink.cn 均为官方域名，/a/、/o/、/m/ 与裸码路径都要识别。
    for url in ("https://xhslink.com/a/jqL6B32eU0F7", "https://xhslink.cn/m/EXCcWbUXnl",
                "https://xhslink.cn/o/abc123XYZ", "https://xhslink.com/WNd9gI"):
        assert network.share_platform(url) == "xiaohongshu"
    for url in ("https://xhslink.com/a/", "https://xhslink.cn/m/", XHS_URL.replace(".com/", ".com.example/"),
                "https://www.xiaohongshu.com/user/profile/" + XHS_ID):
        assert network.share_platform(url) is None


def test_xhs_tuwen_card_and_short_link_from_card():
    # 小红书在 QQ 中以 com.tencent.tuwen.lua 的 news 卡片出现，jumpUrl 常是 xhslink 短链。
    card = Json(data={"app": "com.tencent.tuwen.lua", "meta": {"news": {
        "appid": 1105462926, "title": "健身两个月后的背", "tag": "小红书",
        "jumpUrl": "https://xhslink.com/a/jqL6B32eU0F7",
    }}})
    assert select_links([card]) == (["https://xhslink.com/a/jqL6B32eU0F7"], False)
    assert network.share_platform("https://xhslink.cn/o/abc123XYZ") == "xiaohongshu"


@pytest.mark.asyncio
async def test_xhs_graphic_note_order_and_live():
    note = {"noteId":XHS_ID, "title":"undefined", "desc":"春天 #花[话题]#", "user":{"nickname":"作者"},
            "imageList":[{"url":XHS_PHOTO+"1", "infoList":[{"url":XHS_PHOTO+"2"}]},
                         {"urlDefault":XHS_PHOTO+"3", "livePhoto":True,
                          "stream":{"h264":[{"masterUrl":XHS_VIDEO}]}}]}
    data = json.dumps({"noteData":{"data":{"noteData":note}}})
    page = ("<script>window.__INITIAL_STATE__ = {\"test\":undefined,"+data[1:]+";</script>").encode()
    client = SimpleNamespace(read=AsyncMock(return_value=(XHS_URL,page)))
    media = await resolve_media(client, XHS_SHORT)
    client.read.assert_awaited_once_with(XHS_SHORT.replace("http:", "https:"))
    assert media.xhs_html == page and media.xhs_page == XHS_URL
    assert media.author == "作者" and media.title == "undefined\n春天 #花"
    assert media.images == (XHS_PHOTO+"1", XHS_PHOTO+"3")
    assert media.image_backups[0] == (XHS_PHOTO+"2",)
    assert media.image_videos == ((), (XHS_VIDEO,))


@pytest.mark.asyncio
async def test_xhs_video_does_not_send_cover_or_related_note():
    note = {"noteId":XHS_ID,"type":"video","video":{"media":{"stream":{
        "h264":[{"masterUrl":"http://127.0.0.1/local","backupUrls":[XHS_VIDEO]}]}}},
        "imageList":[{"url":XHS_PHOTO}]}
    async def parse():
        data = {"note":{"noteDetailMap":{XHS_ID:{"note":note}}}}
        page = ("window.__INITIAL_STATE__="+json.dumps(data)).encode()
        return await resolve_media(SimpleNamespace(read=AsyncMock(return_value=(XHS_URL,page))), XHS_URL)
    assert (await parse()).videos == (VideoSource(XHS_VIDEO),)
    note["video"] = {}
    with pytest.raises(MediaError):
        await parse()
    note.update(noteId="f"*24, type="normal")
    with pytest.raises(MediaError):
        await parse()


@pytest.mark.asyncio
async def test_xhs_auto_without_at(tmp_path):
    plugin = bare_plugin(tmp_path)
    plugin.compose = AsyncMock(return_value=MessageChain([Plain("笔记"), Image(file="file:///example.jpg")]))
    event = FakeEvent([Plain("分享美食 "+XHS_SHORT)])
    event.get_sender_id = lambda: "1001"
    await finish_share(plugin, event)
    assert event.stopped and len(event.sent) == 1
    plugin.compose.assert_awaited_once()


@pytest.mark.asyncio
async def test_caption_words_do_not_suppress_direct_share(tmp_path):
    """平台文案里的「不要发奶蛙」等字样不能当成用户拒绝解析。"""
    short = "https://v.douyin.com/rrYADPZ3Gic/"
    caption = ("9.92 复制打开抖音，看看【奶味特别浓_的作品】奶龙脚臭大排名 "
               "不要发奶蛙，看见就删！真爱奶粉才能... " + short + " 03/13 x@s.Eu :6pm trE:/")
    plugin = bare_plugin(tmp_path)
    plugin.compose = AsyncMock(return_value=MessageChain([Plain("已解析")]))
    event = FakeEvent([Plain(caption)])
    event.get_sender_id = lambda: "1001"
    await finish_share(plugin, event)
    assert event.stopped
    plugin.compose.assert_awaited_once()
    assert plugin.compose.await_args.args[0] == short


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["别下载这个", "不要解析这个视频", "这个视频不要发", "不要发这个", "别转发"])
async def test_explicit_opt_out_suppresses_direct_share(tmp_path, text):
    plugin = bare_plugin(tmp_path)
    plugin.compose = AsyncMock()
    event = FakeEvent([Plain(text + " " + DOUYIN)])
    event.get_sender_id = lambda: "1001"
    await finish_share(plugin, event)
    assert not event.stopped
    plugin.compose.assert_not_awaited()




@pytest.mark.asyncio
@pytest.mark.parametrize("user,group,ok", [(1001,44,True),(1002,44,False),(1001,45,False)])
async def test_direct_missing_card_one_checked_refetch(tmp_path,user,group,ok):
    event = FakeEvent([Json(data={"meta":{"news":{"tag":"小红书"}}})])
    event.get_sender_id = lambda:"1001"
    event.message_obj = SimpleNamespace(message_id=7)
    event.bot = SimpleNamespace(call_action=AsyncMock(return_value={
        "group_id":group,"message_id":7,"message_type":"group","user_id":user,
        "message":[{"type":"json","data":{"data":{"meta":{"news":{"jumpUrl":XHS_URL}}}}}],
    }))
    plugin = bare_plugin(tmp_path)
    plugin.compose = AsyncMock(return_value=MessageChain([Plain("ok")]))
    await finish_share(plugin,event)
    event.bot.call_action.assert_awaited_once()
    assert plugin.compose.await_count == int(ok)
    assert len(event.sent)==1 and event.stopped
    if not ok:
        assert "原链接" in event.sent[0].chain[0].text


@pytest.mark.asyncio
async def test_ambiguous_share_only_sends_excerpt(monkeypatch):
    from astrbot_plugin_social_media import share_intent as si
    model = AsyncMock(side_effect=["SHARE", None])
    monkeypatch.setattr(si, "_request_model", model)
    plugin = SimpleNamespace(context=object())
    event = SimpleNamespace(unified_msg_origin="test")
    for text in ("别发了","不用发了","不要发啊","不要发给群里"):
        assert await si.share_decision(plugin,event,text+" "+DOUYIN)
    assert not await si.share_decision(plugin,event,"复制打开抖音，看看【作者的作品】不要打开冰箱 "+DOUYIN)
    model.assert_not_awaited()
    message = "不要下载这个软件 "+XHS_URL+"?xsec_token=test"
    assert not await si.share_decision(plugin,event,message)
    assert "xsec_token" not in model.await_args.args[0]
    assert await si.share_decision(plugin,event,message)


@pytest.mark.asyncio
@pytest.mark.parametrize("size,lines,count,video,merged", [
    (120,5,2,False,False), (121,5,1,False,True), (10,6,1,False,True),
    (16,2,4,False,True), (600,20,1,True,True), (15,1,1,True,False),
])
async def test_xhs_preview_delivery(tmp_path,monkeypatch,size,lines,count,video,merged):
    from astrbot_plugin_social_media import xhs_preview as preview
    from astrbot_plugin_social_media.xiaohongshu import parse_note
    body = "字"*size
    note = parse_note({"desc":body,"imageList":[{"url":XHS_PHOTO}]},XHS_ID)
    plugin = bare_plugin(tmp_path)
    path = tmp_path / "note.png"
    path.write_bytes(b"test")
    renderer = AsyncMock(return_value=([path],lines))
    monkeypatch.setattr(preview, "render_note", renderer)
    parts = [Video.fromFileSystem(path)] if video else [Image.fromFileSystem(path) for _ in range(count)]
    plugin._compose_payload = AsyncMock(return_value=MessageChain([Plain(body[:450]),*parts]))
    async with asyncio.timeout(30) as deadline:
        chain = await plugin.compose_media(None,note,XHS_URL,tmp_path,deadline)
    assert renderer.await_args.args[2] == body
    event = SimpleNamespace(send=AsyncMock(),get_self_id=lambda:"42")
    await plugin.send_share(event,chain,XHS_URL)
    event.send.assert_awaited_once()
    sent = event.send.await_args.args[0].chain
    if merged:
        assert len(sent)==1 and isinstance(sent[0],Nodes)
        nodes = sent[0].nodes
        assert len(nodes[0].content)==1 and all(len(n.content)<=3 for n in nodes)
        sent = [part for node in nodes for part in node.content]
    assert isinstance(sent[0],Image) and sent[1:]==parts


@pytest.mark.asyncio
async def test_xhs_preview_fallback_and_forward_rejection(tmp_path, monkeypatch):
    from astrbot_plugin_social_media import xhs_preview as preview
    monkeypatch.setattr(preview,"render_note",AsyncMock(side_effect=ValueError()))
    media = Media("标题","作者","",xhs_text=("标题","文"*600))
    chain = await preview.format_note(media,MessageChain([Plain("标题"),Image(file="a.jpg")]),tmp_path,lambda *a:None)
    assert chain.collapse and chain.chain[0].text.endswith("文"*600)
    event = SimpleNamespace(get_self_id=lambda:"42",send=AsyncMock(side_effect=[NotImplementedError(),None]))
    await bare_plugin(tmp_path).send_share(event,chain,XHS_URL)
    assert XHS_URL in event.send.await_args.args[0].chain[-1].text


def test_direct_share_does_not_replay_on_empty_at(tmp_path):
    plugin = bare_plugin(tmp_path)
    plugin.compose = AsyncMock(return_value=MessageChain([Plain("已解析")]))

    unmentioned = SimpleNamespace(
        get_platform_name=lambda: "aiocqhttp",
        get_group_id=lambda: "1001",
        get_sender_id=lambda: "2002",
        get_self_id=lambda: "9999",
        get_messages=lambda: [Plain("看这个 " + DOUYIN)],
        stop_event=lambda: None,
        send=AsyncMock(),
    )
    asyncio.run(finish_share(plugin, unmentioned))
    plugin.compose.assert_awaited_once()

    unrelated = FakeEvent([At(qq="9999"), Plain("看看")])
    unrelated.get_self_id = lambda: "9999"
    unrelated.get_group_id = lambda: "1001"
    unrelated.get_sender_id = lambda: "3003"
    asyncio.run(finish_share(plugin, unrelated))
    assert not unrelated.stopped
    plugin.compose.assert_awaited_once()

    stopped = []
    empty_at = SimpleNamespace(
        get_platform_name=lambda: "aiocqhttp",
        get_group_id=lambda: "1001",
        get_sender_id=lambda: "2002",
        get_self_id=lambda: "9999",
        get_messages=lambda: [At(qq="9999")],
        stop_event=lambda: stopped.append(True),
        send=AsyncMock(),
    )
    asyncio.run(finish_share(plugin, empty_at))
    assert stopped == []
    plugin.compose.assert_awaited_once()
    assert plugin.compose.await_args.args[0] == DOUYIN

    stopped_again = []
    second_at = SimpleNamespace(
        get_platform_name=lambda: "aiocqhttp",
        get_group_id=lambda: "1001",
        get_sender_id=lambda: "2002",
        get_self_id=lambda: "9999",
        get_messages=lambda: [At(qq="9999")],
        stop_event=lambda: stopped_again.append(True),
        send=AsyncMock(),
    )
    asyncio.run(finish_share(plugin, second_at))
    assert stopped_again == []
    assert plugin.compose.await_count == 1


@pytest.mark.parametrize("question", ["这个怎么下载", "教我保存这个视频", "这个链接安全吗", "下载失败了"])
def test_media_questions_do_not_execute(tmp_path, question):
    plugin = bare_plugin(tmp_path)
    plugin.compose = AsyncMock()
    for source in (Plain(DOUYIN), Reply(id=1, chain=[Plain(DOUYIN)])):
        event = FakeEvent([At(qq="42"), Plain(question), source])
        asyncio.run(finish_share(plugin, event))
        assert not event.stopped
    plugin.compose.assert_not_awaited()




def test_discussing_quoted_share_does_not_start_download(tmp_path):
    plugin = bare_plugin(tmp_path)
    plugin.compose = AsyncMock()
    for text in ("别下载这个", "你觉得这个视频怎么样", "我没让你解析", "背景音乐叫什么"):
        event = FakeEvent([At(qq="42"), Reply(id=1, chain=[Plain(DOUYIN)]), Plain(text)])
        asyncio.run(finish_share(plugin, event))
        assert not event.stopped
    plugin.compose.assert_not_awaited()


def test_douyin_live_photo_gallery_converts_to_gif_and_falls_back(tmp_path, monkeypatch):
    from astrbot_plugin_social_media import main as sm_main
    from astrbot_plugin_social_media.platforms import douyin

    router = {
        "loaderData": {
            "note_(1234567)/page": {
                "videoInfoRes": {
                    "item_list": [{
                        "aweme_id": "1234567",
                        "desc": "实况图集",
                        "author": {"nickname": "测试作者"},
                        "images": [
                            {
                                "url_list": [PHOTO_URL],
                                "video": {"play_addr": {"url_list": [WATERMARK_ROUTE]}},
                            }
                        ],
                    }]
                }
            }
        }
    }
    html_page = f"<script>window._ROUTER_DATA = {json.dumps(router)}</script>".encode("utf-8")
    media = asyncio.run(douyin(SimpleNamespace(), DOUYIN, html_page))
    assert media.image_videos == ((WATERMARK_ROUTE,),)

    plugin = bare_plugin(tmp_path)
    plugin.executable = lambda stem: "ffmpeg.exe" if stem == "ffmpeg" else None

    async def fake_download(url, target, limit, kind, referer):
        target.write_bytes(b"0000ftyp" if kind == "video" else b"\xff\xd8\xffstatic")

    async def fake_run_tool(*args):
        from PIL import Image as PILImage
        PILImage.new("RGB",(8,8),"red").save(args[-1], save_all=True,
            append_images=[PILImage.new("RGB",(8,8),"blue")],duration=100)
        return b""

    monkeypatch.setattr(sm_main, "run_tool", fake_run_tool)
    client = SimpleNamespace(download=fake_download, download_budget=10 * 1024 * 1024)
    pic = asyncio.run(plugin.get_gallery_picture(
        client, (PHOTO_URL,), tmp_path / "img0", DOUYIN, live_videos=(WATERMARK_ROUTE,),
    ))
    assert isinstance(pic, Image)
    assert Path(pic.file).suffix == ".gif"

    async def failing_tool(*args):
        raise MediaError("ffmpeg failed")

    monkeypatch.setattr(sm_main, "run_tool", failing_tool)
    fallback_pic = asyncio.run(plugin.get_gallery_picture(
        client, (PHOTO_URL,), tmp_path / "img1", DOUYIN, live_videos=(WATERMARK_ROUTE,),
    ))
    assert fallback_pic is None


@pytest.mark.parametrize("source", [Plain(BILI), card(BILI), Plain(DOUYIN), Plain("为什么这么好笑 "+DOUYIN)])
def test_auto_share_deduplicates(tmp_path, source):
    plugin = bare_plugin(tmp_path)
    plugin.compose = AsyncMock(return_value=MessageChain([Plain("ok")]))
    for sender in ("111111","222222"):
        event = FakeEvent([source])
        event.get_sender_id = lambda: sender
        asyncio.run(finish_share(plugin, event))
        assert event.stopped
        assert len(event.sent) == int(sender == "111111")
    plugin.compose.assert_awaited_once()


def test_nested_motion_and_static_images(tmp_path):
    from astrbot_plugin_social_media.platforms import live_sources, bili_image_preview
    assert live_sources({"live_photo":True,"videoInfo":{"bitRate":[{"playAddr":{"urlList":[WATERMARK_ROUTE,VIDEO_URL]}}]}}) == (WATERMARK_ROUTE,VIDEO_URL)
    assert live_sources({"livePhoto":{"video":{"playAddr":{"urlList":[VIDEO_URL]}}}}) == (VIDEO_URL,)
    assert live_sources({"url_list":[PHOTO_URL]}) == ()
    assert bili_image_preview("//i0.hdslb.com/a.gif") == "https://i0.hdslb.com/a.gif"


def test_rendered_motion_matches_only_correct_slide_and_cdn():
    from astrbot_plugin_social_media.main import merge_motion
    urls = ("https://a.douyinpic.com/abcdefghij1234567~a.webp",
            "https://a.douyinpic.com/abcdefghij7654321~b.webp")
    media = Media("", "", DOUYIN, images=urls, image_videos=((), ()))
    video = "https://v11-weba.douyinvod.com/clip.mp4"
    slides = [([urls[0]], "https://example.com/audio.mp3"),
              (["https://a.douyinpic.com/unknownimage1234567~c.webp"], video),
              ([urls[1].replace("~b", "~preview")], video)]
    assert merge_motion(media, slides).image_videos == ((), (video,))


def test_real_motion_conversion(tmp_path):
    from PIL import Image as PILImage
    from astrbot_plugin_social_media.main import run_tool
    plugin = bare_plugin(tmp_path)
    plugin.tools_dir = Path("tools/ffmpeg/bin").resolve()
    if not plugin.executable("ffmpeg"):
        pytest.skip("ffmpeg unavailable")
    async def download(url, target, *args):
        await run_tool(plugin.executable("ffmpeg"), "-v","error","-f","lavfi","-i",
                       "testsrc2=size=128x96:duration=1:rate=12","-c:v","mpeg4",str(target))
    client = SimpleNamespace(download=download,download_budget=12*1024*1024)
    pic = asyncio.run(plugin.get_gallery_picture(client, (), tmp_path / "live", DOUYIN, (VIDEO_URL,)))
    assert pic.file.endswith("live.gif")
    with PILImage.open(tmp_path / "live.gif") as img:
        assert img.format == "GIF" and img.n_frames > 1

    async def mixed_download(url, target, *args):
        if url == "static":
            PILImage.new("RGB",(128,96),"red").save(target,format="JPEG")
        else:
            movie = tmp_path / "embedded.mp4"
            await download(url, movie)
            target.write_bytes(b"\xff\xd8\xffjpeg\xff\xd9" + movie.read_bytes())
    client.download = mixed_download
    plugin.max_images = 10
    plugin.video_limit = 20*1024*1024
    async def mixed():
        async with asyncio.timeout(30) as deadline:
            return await plugin.compose_media(client, Media("a","b",DOUYIN,images=("static","live")),DOUYIN,tmp_path,deadline)
    chain = asyncio.run(mixed())
    assert isinstance(chain.chain[-1], Video)
    _, seconds = asyncio.run(plugin.probe(chain.chain[-1].path, "v:0"))
    assert abs(seconds - 3.5) < 0.1


def test_note_player_music_requires_public_mp3_object():
    from astrbot_plugin_social_media.platforms import music_sources
    from astrbot_plugin_social_media.network import validate_url
    url = "https://sf6-cdn-tos.douyinstatic.com/obj/ies-music/123.mp3"
    assert music_sources([url, url + ".exe", url.replace(".com/", ".com.example/")]) == (url,)
    validate_url(url)


def test_music_mirror_keeps_object_and_skips_signed_urls():
    from astrbot_plugin_social_media.platforms import music_sources
    first = "https://lf9-music-east.douyinstatic.com/obj/ies-music-hj/1234.mp3"
    second = first.replace("lf9-", "lf26-")
    assert music_sources([first]) == (first,second)
    assert music_sources([second,first]) == (second,first)
    assert music_sources([first+"?signed=1"]) == (first+"?signed=1",)


@pytest.mark.parametrize("mixed,music_ok,music_seconds,expected", [
    (False, True, 10, 3), (False, False, 10, 1),
    (True, True, 10, 4.5), (True, True, 20, 13.5),
])
def test_live_movie_with_continuous_music(tmp_path, mixed, music_ok, music_seconds, expected):
    from astrbot_plugin_social_media.main import run_tool
    from PIL import Image as PILImage
    plugin = bare_plugin(tmp_path)
    plugin.tools_dir = Path("tools/ffmpeg/bin").resolve()
    plugin.video_limit = 20*1024*1024
    plugin.max_images = 10
    ff = plugin.executable("ffmpeg")
    if not ff or not plugin.executable("ffprobe"):
        pytest.skip("ffmpeg unavailable")
    async def download(url, target, limit, kind, referer):
        if kind == "audio" and (not music_ok or url == "blocked"):
            raise MediaError("music unavailable")
        if kind == "image":
            PILImage.new("RGB",(128,96),"blue").save(target,format="JPEG")
            return
        source = f"sine=frequency=440:duration={music_seconds}" if kind=="audio" else "testsrc2=size=128x96:rate=12:duration=1"
        if url == "silent":
            source = "anullsrc=r=44100:cl=mono:d=10"
        await run_tool(ff,"-v","error","-y","-f","lavfi","-i",source,str(target))
    client = SimpleNamespace(download=download,download_budget=32000000)
    videos = ((VIDEO_URL,), (), (VIDEO_URL,)) if mixed else ((VIDEO_URL,),)
    media = Media("","","",images=(PHOTO_URL,)*len(videos),image_videos=videos,music=("blocked","silent","audio"))
    async def check():
        async with asyncio.timeout(80) as deadline:
            chain = await plugin.compose_media(client, media, DOUYIN, tmp_path, deadline)
        video = chain.chain[-1]
        assert isinstance(video,Video)
        track, duration = await plugin.probe(video.path,"v:0")
        assert track["codec_name"]=="h264" and abs(duration-expected)<0.1
        if music_ok:
            audio, seconds = await plugin.probe(video.path,"a:0")
            assert audio["codec_name"]=="aac" and abs(seconds-expected)<0.1
            await plugin.check_sound(video.path, expected)
    asyncio.run(check())


def test_marked_motion_without_stream_does_not_send_cover(tmp_path):
    plugin = bare_plugin(tmp_path)
    plugin.max_images = 10
    async def download(url, target, *args):
        target.write_bytes(b"\xff\xd8\xffstill")
    client = SimpleNamespace(download=download,download_budget=1000000)
    async def compose():
        async with asyncio.timeout(10) as deadline:
            media = Media("a","b",DOUYIN,images=(PHOTO_URL,),motion_flags=(True,))
            await plugin.compose_media(client,media,DOUYIN,tmp_path,deadline)
    with pytest.raises(MediaError,match="实况"):
        asyncio.run(compose())


def test_animated_webp_converts_to_gif(tmp_path):
    from PIL import Image as PILImage
    from astrbot_plugin_social_media.main import is_animated_webp, webp_to_gif

    src = tmp_path / "anim.webp"
    dst = tmp_path / "anim.gif"
    f1 = PILImage.new("RGBA", (16, 16), (255, 0, 0, 255))
    f2 = PILImage.new("RGBA", (16, 16), (0, 255, 0, 255))
    f1.save(src, format="WEBP", save_all=True, append_images=[f2], duration=100, loop=0)
    assert is_animated_webp(src)
    assert webp_to_gif(src, dst)
    assert dst.read_bytes().startswith(b"GIF8")


def test_douyin_delegated_ydycdn_node_allowed_only_via_douyinvod():
    ydy = "https://249c48a0.ydycdn.cn:58001/sample/test.mp4"
    assert network.is_douyin_delegated_node(ydy)
    with pytest.raises(MediaError):
        validate_url(ydy)

@pytest.mark.asyncio
@pytest.mark.parametrize("available", [True, False])
async def test_xhs_original_priority(tmp_path,monkeypatch,available):
    from astrbot_plugin_social_media import xhs_preview as preview
    path = tmp_path / "test.png"
    path.write_bytes(b"fixture")
    native = AsyncMock(return_value=([path], 2), side_effect=None if available else TimeoutError())
    fallback = AsyncMock(return_value=([path], 6))
    monkeypatch.setattr(preview, "capture_original", native)
    monkeypatch.setattr(preview, "render_note", fallback)
    media = Media("title","author","",xhs_page=XHS_URL,xhs_text=("title","body"))
    result = await preview.format_note(media,MessageChain([Plain("title")]),tmp_path,lambda *a:None)
    assert native.await_count == 1 and fallback.await_count == int(not available)
    assert result.collapse == (not available) and isinstance(result.chain[0],Image)
    assert XHS_URL not in repr(media)

@pytest.mark.asyncio
@pytest.mark.parametrize("success", ["live","html","local"])
async def test_xhs_capture_order(tmp_path,monkeypatch,success):
    from astrbot_plugin_social_media import xhs_preview as preview
    calls = []
    path = tmp_path / "result.png"
    path.write_bytes(b"fixture")
    async def capture(media, work, *, replay):
        calls.append("html" if replay else "live")
        if calls[-1] != success:
            raise TimeoutError
        return [path], 2
    async def local(*args):
        calls.append("local")
        return [path], 2
    monkeypatch.setattr(preview,"capture_original",capture)
    monkeypatch.setattr(preview,"render_note",local)
    media = Media("t","a","",xhs_page=XHS_URL,xhs_html=b"<html>",xhs_text=("t","b"))
    await preview.format_note(media,MessageChain([Plain("t")]),tmp_path,lambda *a:None)
    order = ["live","html","local"]
    assert calls == order[:order.index(success)+1]

@pytest.mark.asyncio
async def test_x_trace_concurrent_repeat(tmp_path, caplog):
    import re
    import time
    from PIL import Image as Photo
    from astrbot_plugin_social_media import main
    caplog.set_level(logging.INFO, logger="test.social_media")
    plugin = bare_plugin(tmp_path)
    async def compose(url, work):
        path = work / "private.png"
        Photo.new("RGB", (64,32)).save(path)
        await asyncio.sleep(0)
        return MessageChain([Image.fromFileSystem(path), Video.fromFileSystem(work/"absent.mp4")])
    plugin.compose = compose
    plugin.send_share = AsyncMock(return_value=1)
    event = SimpleNamespace(get_messages=lambda:[],get_group_id=lambda:"2",get_self_id=lambda:"3")
    jobs = [main.MediaJob("1", "https://twitter.com/demo/status/1000000000000000002?s=secret", time.monotonic())
            for _ in range(2)]
    await asyncio.gather(*(plugin._run_share(event,job) for job in jobs))
    lines = [r.getMessage() for r in caplog.records if r.name=="test.social_media"]
    keys = set(re.findall(r"post=1000000000000000002 req=[0-9a-f]{12}", " ".join(lines)))
    assert len(keys)==2 and not main.trace.get()
    for key in keys:
        group = " ".join(s for s in lines if key in s)
        assert "width=64 height=32" in group and "role=media-1 type=video" in group
        assert "probe_error=FileNotFoundError" in group and "OneBot" in group
        assert "secret" not in group and "private.png" not in group
    assert plugin.send_share.await_count == 2


@pytest.mark.asyncio
async def test_x_video_metadata(tmp_path):
    from astrbot_plugin_social_media import main
    plugin = bare_plugin(tmp_path)
    plugin.tools_dir = Path("tools/ffmpeg/bin").resolve()
    if not plugin.executable("ffmpeg") or not plugin.executable("ffprobe"):
        pytest.skip("requires ffmpeg and ffprobe")
    path = tmp_path / "probe.mp4"
    await main.run_tool(plugin.executable("ffmpeg"), "-v","error","-f","lavfi","-i",
                        "color=blue:size=160x96:duration=1","-c:v","libx264",str(path))
    logs = []
    await main.describe(Video.fromFileSystem(path),tmp_path,plugin,main.run_tool,
                        lambda level,fmt,*args:logs.append(fmt % args),"media-1")
    assert f"bytes={path.stat().st_size}" in logs[0]
    assert "width=160 height=96 codec=h264" in logs[0]

def test_x_resource_diagnostic(caplog):
    from astrbot_plugin_social_media import main
    import hashlib
    caplog.set_level(logging.INFO, logger="test.social_media")
    raw = "fixture+resource/123="
    main.log_x_failure("首次",SimpleNamespace(result={"retcode":1200,"wording":f"发送转发消息（res_id：{raw} 失败"}))
    assert "rid="+hashlib.sha256(raw.encode()).hexdigest()[:16] in caplog.text
    assert raw not in caplog.text

@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1,2,4])
async def test_x_original_bytes_in_forward(tmp_path,count):
    import base64
    from PIL import Image as Photo
    paths = []
    for i in range(count+1):
        path = tmp_path / ("preview.png" if not i else f"original-{i}.jpg")
        Photo.new("RGB",(680,505) if i else (1120,1288),(i*52,80,20)).save(path)
        paths.append(path)
    event = FakeEvent([])
    event.stopped = True
    chain = MessageChain([Image.fromFileSystem(path) for path in paths])
    await bare_plugin(tmp_path).send_share(event,chain,"https://twitter.com/demo/status/123?s=19")
    assert len(event.sent)==1
    messages = (await event.sent[0].chain[0].to_dict())["messages"]
    assert len(messages)==(1 if count==1 else count+1)
    parts = [part for node in messages for part in node["data"]["content"]]
    assert all(p["type"]=="image" for p in parts)
    assert [base64.b64decode(p["data"]["file"].removeprefix("base64://")) for p in parts] == [path.read_bytes() for path in paths]


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_discovery_share_receipt_is_scoped_and_expires(tmp_path, fail):
    plugin = bare_plugin(tmp_path)
    event = FakeEvent([At(qq=42), Plain(BILI)])
    event.get_sender_id = lambda: "12345"
    plugin.compose = AsyncMock(side_effect=MediaError("测试") if fail else None,
                               return_value=MessageChain([Plain("测试")]))
    plugin.send_share = AsyncMock(return_value=1)
    await plugin.handle_share(event)
    assert plugin.share_status(event) == "正在解析或下载"
    await asyncio.gather(*(job.task for job in plugin.jobs.values()))
    await asyncio.sleep(0)
    assert ("解析或下载失败" if fail else "未确认对方收到") in plugin.share_status(event)
    assert BILI not in str(plugin._share_outcomes)
    event.get_sender_id = lambda: "56789"
    assert not plugin.share_status(event)
    event.get_sender_id = lambda: "12345"
    event.get_group_id = lambda: "45"
    assert not plugin.share_status(event)
    event.get_group_id = lambda: "44"
    plugin._share_outcomes = {k: (ts-301, status) for k, (ts, status) in plugin._share_outcomes.items()}
    assert not plugin.share_status(event)


@pytest.mark.asyncio
async def test_shared_job_cancellation_before_download(tmp_path):
    from astrbot_plugin_social_media import media_jobs
    plugin = bare_plugin(tmp_path)
    event = FakeEvent([Plain(BILI)])
    event.get_sender_id = lambda: "12"
    plugin.compose = AsyncMock()
    assert plugin.queue_share(event, ("42","44"), "12", BILI) == "queued"
    jobs = media_jobs.mine(plugin,event)
    assert len(jobs) == 1 and BILI not in media_jobs.summary(jobs)
    assert "已取消" in await media_jobs.cancel(event, jobs, jobs[0].number)
    assert not plugin.jobs
    assert jobs[0].ended is not None
    assert not event.sent
    plugin.compose.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 404, 429, 500])
async def test_x_unavailable_public_readers(tmp_path, monkeypatch, status):
    import aiohttp
    from astrbot_plugin_social_media import x_posts
    plugin = bare_plugin(tmp_path)
    plugin.video_limit, plugin.large_download_seconds, plugin.resolver = 1000000, 60, None
    url = "https://x.com/demo/status/123?s=private"
    denied = aiohttp.ClientResponseError(None, (), status=status)
    fx = ("", json.dumps({"code":200, "tweet":{"id":"123", "text":"ok"}}))
    vx = ("", json.dumps({"tweetID":"123","text":"ok"}))
    read = AsyncMock(side_effect=[denied, fx, denied, denied, vx])
    monkeypatch.setattr(x_posts.XClient, "read", read)
    monkeypatch.setattr(x_posts, "screenshot", AsyncMock(side_effect=TimeoutError()))
    for _ in range(2):
        plugin._x_recent_posts = {}
        chain = await x_posts.compose_x(plugin, url, tmp_path)
        assert "ok" in chain.chain[0].text
    assert read.await_count == 5
    assert not any("private" in c.args[0] for c in read.await_args_list)
    assert "api.vxtwitter.com" in read.await_args.args[0]
    plugin.x_public_fallback = False
    read.side_effect = [denied]
    with pytest.raises(aiohttp.ClientResponseError):
        await x_posts.compose_x(plugin, url, tmp_path)
    assert read.await_count == 6


@pytest.mark.asyncio
async def test_x_compact_keeps_caption_photos_and_video_in_order(tmp_path):
    from astrbot_plugin_social_media.main import compact_x_bundle
    from astrbot_plugin_social_media.x_posts import XChain
    url = "https://x.com/i/status/123"
    image = tmp_path / "photo.jpg"
    image.write_bytes(b"original")
    preview = Image.fromFileSystem(tmp_path / "missing-preview.png")
    photo = Image.fromFileSystem(image)
    clip = Video.fromFileSystem(tmp_path / "video.mp4")
    chain = XChain([preview, photo, clip, photo], caption="hello\n" + url)
    bundle = compact_x_bundle(chain, url, "42")
    nodes = (await bundle.to_dict())["messages"]
    content = [n["data"]["content"] for n in nodes]
    assert [[x["type"] for x in parts] for parts in content] == [["text","image"],["video"],["image"]]
    assert content[0][0]["data"]["text"] == chain.caption
    chain.caption = "a"*800
    assert compact_x_bundle(chain, url, "42").nodes[0].content[0].text.endswith("…\n"+url)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["plain", "mention", "quote", "burst"])
async def test_multiple_shares_in_order_after_failure(tmp_path, mode):
    plugin = bare_plugin(tmp_path)
    plugin.compose = AsyncMock(side_effect=[TooLarge(), MessageChain([Plain("ok")])])
    links = Plain(f"{BILI} {DOUYIN} {BILI}")
    parts = {"plain": [[links]], "mention": [[At(qq=42), links]],
             "quote": [[Reply(id=1, chain=[links]), At(qq=42)]],
             "burst": [[card(BILI)], [Plain(DOUYIN)], [card(BILI)]]}
    events = []
    for row in parts[mode]:
        event = FakeEvent(row)
        event.get_sender_id = lambda: "111111"
        events.append(event)
        await plugin.handle_share(event)
    assert len(plugin.jobs) == 2
    await asyncio.gather(*(job.task for job in plugin.jobs.values()))
    assert [call.args[0] for call in plugin.compose.await_args_list] == [BILI, DOUYIN]
    replies = [msg.chain[0].text for event in events for msg in event.sent]
    assert len(replies) == 2 and replies[-1] == "ok"
    assert not plugin.jobs

@pytest.mark.asyncio
async def test_cancel_waiting_share_does_not_cancel_another_member(tmp_path):
    from astrbot_plugin_social_media import media_jobs
    plugin = bare_plugin(tmp_path)
    plugin.compose = AsyncMock(return_value=MessageChain([Plain("ok")]))
    first, second = FakeEvent([Plain(BILI)]), FakeEvent([Plain(DOUYIN)])
    first.get_sender_id = lambda: "111111"
    second.get_sender_id = lambda: "222222"
    await plugin.handle_share(first)
    await plugin.handle_share(second)
    assert plugin.share_status(second) == "排队中"
    jobs = media_jobs.mine(plugin, second)
    assert len(jobs) == 1
    assert "已取消" in await media_jobs.cancel(second, jobs, jobs[0].number)
    await asyncio.gather(*(job.task for job in plugin.jobs.values()), return_exceptions=True)
    assert len(first.sent) == 1 and not second.sent
    plugin.compose.assert_awaited_once()


@pytest.mark.asyncio
async def test_bili_compression_only_after_all_sources_exceed_limit(tmp_path):
    plugin = bare_plugin(tmp_path)
    plugin.executable = lambda name: name
    plugin.video_limit = 100
    plugin._compress_bili = AsyncMock(return_value="compressed")
    client = SimpleNamespace(download_budget=200, download=AsyncMock(side_effect=[TooLarge(), TooLarge(), 150]))
    media = Media("", "", "https://www.bilibili.com/", (VideoSource(VIDEO_URL), VideoSource(VIDEO_URL, AUDIO_URL)))
    assert await plugin.get_video(client, media, tmp_path) == "compressed"
    assert [call.args[2] for call in client.download.await_args_list] == [100, 100, 200]
    plugin._compress_bili.assert_awaited_once_with(tmp_path/"video.m4s", None, tmp_path/"video.mp4")


def test_multiple_links_with_ascii_delimiters():
    assert select_links([Plain(f"{BILI},{DOUYIN};{BILI}")]) == ([BILI, DOUYIN], False)


def test_compact_dash_picks_lowest_bandwidth_valid_streams():
    from astrbot_plugin_social_media.platforms import compact_dash_source
    dash = {
        "video": [{"codecs": "hev1", "bandwidth": 1, "baseUrl": "https://invalid.example/sample"},
                  {"codecs": "hev1", "bandwidth": 3, "baseUrl": VIDEO_URL + "?big"},
                  {"codecs": "hev1", "bandwidth": 2, "baseUrl": VIDEO_URL}],
        "audio": [{"codecs": "mp4a", "bandwidth": 2, "baseUrl": AUDIO_URL + "?big"},
                  {"codecs": "mp4a", "bandwidth": 1, "baseUrl": AUDIO_URL}],
    }
    assert compact_dash_source(dash) == VideoSource(VIDEO_URL, AUDIO_URL)
    assert compact_dash_source({"video": dash["video"]}) is None

@pytest.mark.parametrize("quality,expected", [
    (64, ["mp4", "480", "360"]),
    (32, ["mp4", "480", "360"]),
    (16, ["480", "mp4", "360"]),
])
def test_bili_rank_actual_quality_before_bitrate(quality, expected):
    from astrbot_plugin_social_media.platforms import dash_sources
    dash = {"audio": [{"baseUrl": AUDIO_URL}], "video": [
        {"id": 16, "codecs": "avc1", "bandwidth": 900, "baseUrl": VIDEO_URL + "?360"},
        {"id": 32, "codecs": "avc1", "bandwidth": 600, "baseUrl": VIDEO_URL + "?480"},
    ]}
    sources = dash_sources(dash, VideoSource(VIDEO_URL + "?mp4"), quality)
    assert [src.video.split("?")[1] for src in sources] == expected

@pytest.mark.asyncio
async def test_douyin_highest_resolution_then_bitrate_and_size_fallback(tmp_path):
    from astrbot_plugin_social_media.platforms import video_sources
    base = "https://v1.douyinvod.com/"
    streams = video_sources({
        "play_addr": {"url_list": [WATERMARK_ROUTE + "&ratio=720p"]},
        "bitRate": [
            {"gearName": "normal_1080p", "bitRate": 2000, "playAddr": {"urlList": [base+"mid"]}},
            {"width": 720, "height": 1280, "bitRate": 9000, "playAddr": {"urlList": [base+"low"]}},
            {"bitRate": 3000, "playAddr": {"width": 1080, "height": 1920, "urlList": [base+"high"]}},
        ],
    })
    assert streams[:3] == [base+"high", base+"mid", base+"low"]
    assert PLAY_ROUTE + "&ratio=720p" in streams
    plugin = bare_plugin(tmp_path)
    plugin.executable = lambda name: None
    plugin.video_limit = 100
    async def download(url, target, limit, *args):
        assert limit == 100
        if url.endswith("high"):
            raise TooLarge()
        return target.write_bytes(b"0000ftyp")
    client = SimpleNamespace(download=AsyncMock(side_effect=download))
    media = Media("", "", DOUYIN, tuple(VideoSource(u) for u in streams), douyin_video_id="123")
    assert isinstance(await plugin.get_video(client, media, tmp_path), Video)
    assert [call.args[0] for call in client.download.await_args_list] == streams[:2]


@pytest.mark.asyncio
async def test_douyin_gallery_original_first_then_fit_budget(tmp_path):
    from astrbot_plugin_social_media.platforms import douyin
    photo = {"url_list": [PHOTO_URL], "width": 360, "height": 640,
             "originImage": {"width": 1440, "height": 2560, "urlList": [PHOTO_URL+"?orig"]},
             "display_image": {"width": 720, "height": 1280, "url_list": [PHOTO_URL+"?hd"]}}
    page = ("<script>window._ROUTER_DATA = " + json.dumps({"aweme_id": "1234567", "images": [photo]})).encode()
    media = await douyin(None, DOUYIN, page)
    assert media.images == (PHOTO_URL+"?orig",)
    assert media.image_backups == ((PHOTO_URL+"?hd", PHOTO_URL),)
    async def download(url, target, limit, *args):
        assert limit == 100
        if url.endswith("orig"):
            raise TooLarge()
        target.write_bytes(b"\xff\xd8\xffsample")
    client = SimpleNamespace(download=AsyncMock(side_effect=download), download_budget=100)
    candidates = (*media.images, *media.image_backups[0])
    pic = await bare_plugin(tmp_path).get_gallery_picture(client, candidates, tmp_path/"image", DOUYIN)
    assert isinstance(pic, Image)
    assert [call.args[0] for call in client.download.await_args_list] == list(candidates[:2])


def test_douyin_live_quality_before_default():
    from astrbot_plugin_social_media.platforms import live_sources
    photo = {"video": {"play_addr": {"url_list": [PLAY_ROUTE]}, "bit_rate": [
        {"bit_rate": 200, "play_addr": {"url_list": [VIDEO_URL], "width": 1080, "height": 1920}}]}}
    assert live_sources(photo) == (VIDEO_URL, PLAY_ROUTE)


def test_douyin_share_ratio_keeps_original_and_identity():
    from astrbot_plugin_social_media.platforms import video_sources
    url = WATERMARK_ROUTE + "&ratio=720p&line=0"
    video = {"width": 1080, "height": 1920, "play_addr": {"url_list": [url]}}
    assert video_sources(video) == [PLAY_ROUTE + "&ratio=1080p&line=0", PLAY_ROUTE + "&ratio=720p&line=0", url]
    assert video_sources(dict(video, width=720)) == [PLAY_ROUTE + "&ratio=720p&line=0", url]


def test_douyin_photo_encoding_priority_without_rewriting_links():
    from astrbot_plugin_social_media.platforms import photo_sources
    links = [PHOTO_URL + "~tplv-dy-aweme-images:" + mode + ".webp?token=test"
             for mode in ("q70", "origin", "q90")]
    assert photo_sources({"urlList": links}) == [links[1], links[2], links[0]]

@pytest.mark.parametrize("count,live,cap,expected", [
    (1, 0, 60, 32), (3, 0, 60, 36), (3, 2, 60, 44),
    (10, 0, 60, 120), (60, 0, 60, 200), (60, 0, 5, 60),
])
def test_douyin_dynamic_gallery_budget(count, live, cap, expected):
    from astrbot_plugin_social_media.main import gallery_budget, MIB
    media = Media("", "", DOUYIN, images=(PHOTO_URL,) * count, image_videos=((VIDEO_URL,),) * live)
    assert gallery_budget(media, cap) == expected * MIB


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 3, 12, 60])
async def test_douyin_one_forward_even_above_old_budget(tmp_path, count):
    from astrbot_plugin_social_media.main import MIB
    plugin = bare_plugin(tmp_path)
    plugin.max_images = 60
    urls = tuple(f"{PHOTO_URL}?i={i}" for i in range(count))
    client = SimpleNamespace(download_budget=200*MIB)
    async def download(url, target, limit, kind, referer):
        # Account for the full transfer without allocating a large test file.
        size = (3 if count == 60 else 12)*MIB
        assert size <= limit <= 12*MIB
        client.download_budget -= size
        target.write_bytes(b"\xff\xd8\xff" + bytes([urls.index(url)]))
        return size
    client.download = download
    async with asyncio.timeout(80) as deadline:
        chain = await plugin.compose_media(client, Media("相册", "", DOUYIN, images=urls), DOUYIN, tmp_path, deadline)
    event = FakeEvent([Plain(DOUYIN)])
    event.stop_event()
    await plugin.send_share(event, chain, DOUYIN)
    assert len(event.sent) == 1
    bundle, = event.sent[0].chain
    assert isinstance(bundle, Nodes)
    assert [part for node in bundle.nodes for part in node.content if isinstance(part, Image)] == chain.chain[1:]
    assert len(chain.chain) == count + 1

def test_quoted_retry_route():
    from astrbot_plugin_social_media.routing import media_route, Route
    assert media_route("重试", quoted_only=True) == Route.AUTO
    assert media_route("这是什么", quoted_only=True) == Route.CHAT
