# 群聊媒体解析 · AstrBot

在 QQ 群分享 B 站、抖音、小红书或 X 的公开链接，机器人会尝试发送视频、图集或帖子预览。支持部分小程序卡片。只需 AstrBot 和 aiocqhttp 适配器，无需安装鲸鱼娘。

## 安装与试用

1. 在 AstrBot 插件管理中从 Git 仓库安装 `https://github.com/drantKT/astrbot_plugin_social_media`。测试环境为 Windows、Python 3.12、AstrBot 4.30.2。
2. 确认插件依赖安装成功。建议将 FFmpeg 和 FFprobe 加入 PATH，或在插件配置里将 ffmpeg_dir 指向两个程序所在目录。需要网页预览时请在运行 AstrBot 的机器上安装 Microsoft Edge。
3. 重载插件，在测试群中发送自己有权分享的公开视频链接。若需重试，可引用原消息并 @机器人。任务进行时可尝试「@机器人 视频进度」或「@机器人 取消下载」。已经上传的消息无法通过取消下载撤回。

默认视频上限 20 MiB，图集最多 60 张，可在插件设置中调整。缺少转码工具会限制音视频合并。部分抖音实况图依赖额外的可选脚本 tools/douyin_motion.py，本仓库不包含该脚本。网页变动、登录限制和平台风控都可能导致解析失败。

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
