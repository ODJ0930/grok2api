# Grok 4.5 / Imagine OpenAI 网关

> **版本定位：** 本仓库是针对当前 Grok 4.5 与 Grok Imagine 重新适配的最新分支。项目演进关系为
> [`ODJ0930/grok2api`](https://github.com/ODJ0930/grok2api) ←
> [`jiujiu532/grok2api`](https://github.com/jiujiu532/grok2api) ←
> [`chenyme/grok2api`](https://github.com/chenyme/grok2api)。详细来源和改造范围见 [NOTICE.md](NOTICE.md)。

这是一个精简的 Grok Web 反向网关，只保留当前已经验证的能力：

- **Grok 4.5**：Grok Web `/rest/modes` 返回的 `auto`、`fast`、`expert`、`heavy` 四种模式。
- **Grok Imagine 图片**：`https://grok.com/imagine` 当前的两种模式：**速度** 与 **质量**。
- **Grok Imagine 视频**：当前的 `480p` / `720p`、`6s` / `10s` 与五种画幅。

历史 console、旧版图像编辑与旧版视频扩展/续写接口均已移除。针对容易触发 Cloudflare 403 的视频调用，本版新增 **CloakBrowser 无头浏览器桥接**：默认仍使用与文案、纯文生图一致的轻量直连方式；如果视频实测返回 403，可在管理后台一键启用桥接，由 `grok.com/imagine` 页面控件完成生成。

## 模型

| OpenAI 模型名 | Grok Web 上游模式 | 账号池 |
| --- | --- | --- |
| `grok-4.5` | `auto` | super / heavy |
| `grok-4.5-fast` | `fast` | basic / super / heavy |
| `grok-4.5-expert` | `expert` | super / heavy |
| `grok-4.5-heavy` | `heavy` | heavy |
| `grok-imagine-speed` | Imagine `enable_pro=false` | basic / super / heavy |
| `grok-imagine-quality` | Imagine `enable_pro=true` | super / heavy |
| `grok-imagine-video-480p` | Imagine Video `480p` | basic / super / heavy |
| `grok-imagine-video-720p` | Imagine Video `720p` | super / heavy |

`/v1/models` 会按已配置账号池及其可用配额过滤上述列表。

## 部署

本仓库的 Compose 文件会直接构建当前源码镜像 `grok2api-local:latest`，不会回退到旧的 GHCR 镜像。

```bash
git clone https://github.com/ODJ0930/grok2api.git
cd grok2api
cp .env.example .env
docker compose -f docker-compose.warp.yml up -d --build
```

启动后访问 `http://<host>:8000/admin/login`，添加 Grok Token，并设置 `app.api_key`。防封版同时启动 WARP、Privoxy 与 FlareSolverr；容器内 FlareSolverr 地址为 `http://flaresolverr:8191`。

标准版不需要 WARP 时：

```bash
docker compose up -d --build
```

## API

### 查询模型

```bash
curl http://localhost:8000/v1/models \
  -H "Authorization: Bearer <API_KEY>"
```

### Grok 4.5 对话

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer <API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "grok-4.5-expert",
    "messages": [{"role": "user", "content": "解释量子纠缠"}],
    "stream": false
  }'
```

`/v1/responses` 与 `/v1/messages` 仅接受四个 Grok 4.5 对话模型。

### Imagine 生成图像

速度与质量模式每次都支持 `1`–`12` 张；当前 Imagine UI 的批量档位为 `×4`、`×8`、`×12`。支持的原生画幅是 `2:3`、`3:2`、`1:1`、`9:16`、`16:9`。`size` 也可使用 `1280x720`、`720x1280`、`1792x1024`、`1024x1792`、`1024x1024`。

```bash
curl http://localhost:8000/v1/images/generations \
  -H "Authorization: Bearer <API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "grok-imagine-quality",
    "prompt": "a cinematic night cityscape in the rain",
    "n": 1,
    "size": "1792x1024",
    "response_format": "url"
  }'
```

- `response_format`：`url` 或 `b64_json`。
- 参考图：原 `/v1/images/generations` 端点支持 JSON `reference_images`（URL 或 base64 data URI），也支持 multipart 中重复提交 `reference_images` 文件。当前实测上限为 **5 张**；只有带参考图的请求会转交 CloakBrowser，纯文生图继续使用原 Imagine WebSocket。
- 每张完成的 Imagine 图片都会保存到服务端 `data/files/images`，因此会显示在管理后台的本地图片缓存中；`url` 响应为本服务的 `/v1/images/{image_id}` 中转地址，不会返回 Imagine 公网链接。
- 也可通过 `/v1/chat/completions` 调用图像模型，并在 `image_config` 提供 `n`、`size`、`response_format`。
- WebUI WebSocket：`/webui/api/imagine/ws`，请求字段 `quality` 仅接受 `speed` 或 `quality`。

```bash
curl http://localhost:8000/v1/images/generations \
  -H "Authorization: Bearer <API_KEY>" \
  -F model=grok-imagine-speed \
  -F prompt="融合参考图生成电影级画面" \
  -F n=1 \
  -F size=16:9 \
  -F reference_images=@reference-1.png \
  -F reference_images=@reference-2.png
```

### Imagine 生成视频

`POST /v1/videos` 是异步接口：创建后用返回的 `id` 查询状态，完成后的 `url` 永远指向本服务器中转，不会暴露上游 CDN 地址。一次请求生成一个视频。

默认配置 `video.browser_enabled = false`，文案、纯文生图和视频都先使用原生轻量接口，不额外启动浏览器。如果 `/v1/videos` 的任务结果出现 403，请先启动下面的 CloakBrowser 服务，再进入 **管理后台 → 设置 → 网络代理 → CloakBrowser 无头桥接**，打开“启用 CloakBrowser 桥接”并保存。启用后，视频任务会由 `grok.com/imagine` 页面控件发起，成品仍下载到本服务的 `data/files/videos` 并通过本地接口中转。

带参考图的图片/视频生成依赖页面交互，因此会直接使用 CloakBrowser；使用这些能力前也必须开启桥接。

```powershell
# Windows：在仓库同级创建独立环境
py -3.12 -m venv ..\.venv-cloak
..\.venv-cloak\Scripts\python.exe -m pip install cloakbrowser
..\.venv-cloak\Scripts\python.exe .\scripts\cloakbrowser_bridge.py `
  --project-root . --host 0.0.0.0 --port 8765
```

```toml
[video]
timeout = 420
browser_enabled = true
browser_endpoint = "http://host.docker.internal:8765"
browser_timeout = 420
```

上述配置可以直接在管理后台修改，无需进入容器编辑文件。Compose 已加入 `host.docker.internal:host-gateway`，因此容器内可通过默认地址访问宿主机桥接。桥接服务读取现有代理配置，浏览器出口应与 Grok 会话使用的出口一致；先在宿主机访问 `GET http://127.0.0.1:8765/health`，再从容器执行下面的命令确认网络可达：

```bash
docker compose exec grok2api python -c "import urllib.request; print(urllib.request.urlopen('http://host.docker.internal:8765/health').read().decode())"
```

```bash
curl http://localhost:8000/v1/videos \
  -H "Authorization: Bearer <API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "grok-imagine-video-720p",
    "prompt": "赛博朋克城市夜景，电影镜头缓慢推进",
    "seconds": 10,
    "size": "16:9"
  }'

curl http://localhost:8000/v1/videos/<VIDEO_ID> \
  -H "Authorization: Bearer <API_KEY>"

curl -L http://localhost:8000/v1/videos/<VIDEO_ID>/content \
  -o result.mp4
```

- 清晰度由模型固定：`grok-imagine-video-480p` 或 `grok-imagine-video-720p`。
- `seconds`：仅 `6` 或 `10`。
- `size` / `aspect_ratio`：`2:3`、`3:2`、`1:1`、`9:16`、`16:9`，也接受与图片相同的像素尺寸映射。
- 参考图：JSON `reference_images` 或 multipart 重复文件字段 `reference_images`，当前实测上限为 **7 张**。
- 也可通过 `/v1/chat/completions` 调用视频模型，在 `video_config` 传入 `seconds`、`size` 或 `aspect_ratio`。
- 完成的视频保存到 `data/files/videos`，并登记在管理后台的本地视频缓存中。

```bash
curl http://localhost:8000/v1/videos \
  -H "Authorization: Bearer <API_KEY>" \
  -F model=grok-imagine-video-480p \
  -F prompt="根据参考图生成电影级动作视频" \
  -F seconds=6 \
  -F size=9:16 \
  -F reference_images=@reference-1.png \
  -F reference_images=@reference-2.png
```

## 保留端点

| 端点 | 用途 |
| --- | --- |
| `GET /v1/models` | 可用模型 |
| `POST /v1/chat/completions` | Grok 4.5 对话、Imagine 图片或视频 |
| `POST /v1/responses` | Grok 4.5 Responses API |
| `POST /v1/messages` | Grok 4.5 Anthropic Messages API |
| `POST /v1/images/generations` | Imagine 图像生成 |
| `POST /v1/videos` | 创建 Imagine 视频任务 |
| `GET /v1/videos/{id}` | 查询视频任务 |
| `GET /v1/videos/{id}/content` | 本地视频中转 |

已移除：`/v1/images/edits`、旧视频扩展/续写接口、旧模型别名及 console.x.ai 路由。
