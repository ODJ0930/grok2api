# 项目来源与版本说明

本项目的代码演进关系如下：

1. 最上游项目：[chenyme/grok2api](https://github.com/chenyme/grok2api)
2. 直接来源项目：[jiujiu532/grok2api](https://github.com/jiujiu532/grok2api)
3. 当前维护仓库：[ODJ0930/grok2api](https://github.com/ODJ0930/grok2api)

当前仓库是在上述项目基础上，为 Grok 4.5 和当前 Grok Imagine 页面重新整理的适配版本。主要修改包括：

- 对话模型收敛为 Grok Web `/rest/modes` 当前提供的 `auto`、`fast`、`expert`、`heavy`，并映射为 Grok 4.5 模型名。
- 图片接口收敛为 Imagine 当前的速度、质量两种模式，并通过本服务缓存和中转生成文件。
- 视频接口收敛为当前支持的清晰度、时长和画幅；移除旧版扩展、续写以及已经失效的 console 路由。
- 为容易被 Cloudflare 以 403 拦截的视频请求提供 CloakBrowser 无头浏览器桥接。
- 默认关闭浏览器桥接，继续使用轻量直连处理文案、纯文生图和普通视频；当视频实测出现 403，或需要参考图生成时，可在管理后台设置中启用桥接。

原项目许可证继续适用于继承的代码；当前仓库新增和修改的代码按根目录 `LICENSE` 发布。
