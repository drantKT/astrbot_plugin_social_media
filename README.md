# 群聊媒体解析

[![AstrBot](https://img.shields.io/badge/AstrBot-aiocqhttp-536DFE)](https://docs.astrbot.app/) [![Release](https://img.shields.io/github/v/release/drantKT/astrbot_plugin_social_media)](https://github.com/drantKT/astrbot_plugin_social_media/releases/latest) [![License](https://img.shields.io/badge/License-MIT-16866b)](LICENSE)

**把实况图变成能直接播放的视频，把长图集和 X 帖子收进一条合并转发。**

在 QQ 群里直接分享抖音、小红书、B 站或 X 的公开链接，插件会自动识别并尝试把内容发回群里。也支持部分 QQ 小程序卡片。

[安装与试用](#安装与试用) · [数据流与使用边界](#数据流与使用边界) · [反馈问题](https://github.com/drantKT/astrbot_plugin_social_media/issues)

## 群里会收到什么？

| 分享内容 | 群内效果 |
| --- | --- |
| 实况图与静态照片混排 | 按原顺序合成一个视频，保留可获取的动态片段。有可用背景音乐时尝试配乐 |
| 普通图集 | 抖音图集按原顺序放进一条合并转发，每个节点最多 3 张。其他普通图集从 4 张起合并转发 |
| X 帖子 | 将帖子预览和可获取的附带媒体放进同一条合并转发，方便对照阅读 |
| 公开视频 | 尝试直接发送可播放的视频，必要时用 FFmpeg 合并音视频流 |

例如，一组 **照片 → 实况 → 照片** 会按这个顺序播放，中间的画面能动起来。合成需要 FFmpeg 和 FFprobe，且原分享必须提供可读取的动态数据。视频合成失败时，插件会尝试改发动图。

## 多链接与画质

同一条消息可带多个链接，也可以连续发分享卡片。同群按顺序处理，重复链接自动去重，单条失败不影响后续任务。每群最多 10 个任务，全局最多 32 个，最多同时处理两个群。

- B 站优先选高清源，常规来源都超限时尝试用 FFmpeg 压缩为 H.264 和 AAC。
- 抖音视频按可用分辨率和码率选源，图集优先原图。单图最多 12 MiB，单条实况素材最多 16 MiB，整套下载额度按张数计算，最低 32 MiB，最高 200 MiB。
- 下载额度不保证 QQ 能接收同等大小的转发。图片缺失时附原链接，合并转发被明确拒绝时尝试发送少量预览和原链接。

## 重试、查进度和取消

- **刚才的分享没解析出来？** 引用原消息并 @机器人，无需重新复制链接。
- **想知道视频还要多久？** 发送「@机器人 视频进度」查询任务状态。
- **临时不想下载了？** 发送「@机器人 取消下载」。已进入上传阶段的消息无法撤回。

## 安装与试用

1. 在 AstrBot 插件管理中从 Git 仓库安装 `https://github.com/drantKT/astrbot_plugin_social_media`。测试环境为 Windows、Python 3.12、AstrBot 4.30.2。
2. 确认插件依赖安装成功。建议将 FFmpeg 和 FFprobe 加入 PATH，或在插件配置里将 ffmpeg_dir 指向两个程序所在目录。需要网页预览时请在运行 AstrBot 的机器上安装 Microsoft Edge。
3. 重载插件，在测试群中发送自己有权分享的公开视频链接。

默认视频上限 20 MiB（可调至 100 MiB），图集最多 60 张，可在插件设置中调整。缺少转码工具会限制音视频合并。部分抖音实况图依赖额外的可选脚本 tools/douyin_motion.py，本仓库不包含该脚本。网页变动、登录限制和平台风控都可能导致解析失败。

## 数据流与使用边界

- 群聊自动解析会向对应平台及媒体 CDN 发起请求。请先告知群成员。仅处理允许转发的内容。
- X 公开嵌入不可用时，默认向 FxTwitter 或 VxTwitter 查询帖子编号和链接中的作者名。可关闭 x_public_fallback。
- 如消息包含「不要解析」等拒绝意图，插件会优先按规则跳过。遇到歧义时可能把过滤后的短文本发给 AstrBot 当前配置的模型判断。无法确认时跳过。
- 排查问题时请先检查插件日志、文件大小限制和 QQ 端文件访问权限。公开反馈前请移除群号、账号、签名链接及凭据。

## 开发验证

在独立测试环境安装 AstrBot、插件依赖、pytest 和 pytest-asyncio。在仓库的上级目录运行以下命令，仓库目录名应为 astrbot_plugin_social_media。

```powershell
$env:RUN_EDGE_TESTS = '1'
python -m pytest -q astrbot_plugin_social_media/tests
```

Edge 测试使用离线页面，转码测试需要 FFmpeg 和 FFprobe。测试不覆盖真实 QQ 投递或第三方平台的实时可用性。

## 开源协议

本插件采用 [MIT 许可证](LICENSE)。分发代码或其重要部分时，请保留版权声明和许可声明。
