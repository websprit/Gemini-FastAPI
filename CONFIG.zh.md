# 配置说明

[ [English](CONFIG.md) | 中文 ]

每个配置项及其默认值都列在 [`config/config.yaml`](config/config.yaml) 中。本页说明注释里讲不清的部分。

## 部署与升级

- 默认仅监听 `127.0.0.1:8000`，关闭 CORS。非回环监听必须提供至少 24 字符的随机 `CONFIG_SERVER__API_KEY`。管理功能需另设不同的 `CONFIG_SERVER__ADMIN_KEY`。远程管理必须使用 HTTPS。只信任实际反向代理提供的转发头。建议只在管理网络开放 `/admin`。
- 通过 `server.secrets_dir` 指定私有目录（默认 `.secrets`）。使用本地管理密钥登录 `/admin`，密钥仅暂存在页面内存。请将该目录和 Cookie 缓存放在受保护的独立卷。请勿把凭证写入受 Git 跟踪的配置文件。
- 管理台对允许修改的网关参数进行校验，保存到私有目录的 `control.json`，优先级高于 YAML 和环境变量。保存时必须没有正在执行的模型请求。账号和密钥清单也保存在该文件中。不要手动覆盖正在运行的配置。
- 每个调用密钥独立匹配历史并限流。多个密钥仍共用 Google 账号池。需要 Google 账号级数据隔离时，应分别部署实例、账号、密钥和存储。每个 LMDB 目录只启动一个工作进程。不同进程不能共享全局并发计数。
- 默认每把密钥每分钟最多 60 个请求，全局并发 16，每账号 2。超出容量立即返回 429。JSON 请求体默认最大 144 MiB。下载不跟随重定向，不使用环境代理。生产环境还应限制网络出口。
- 新记录以密钥身份、模式、模型、账号和历史摘要匹配，停用模糊回退。对话内容不再写入新记录。会话元数据使用 AES-GCM 加密。历史明文数据不会被自动重写，将按原保留规则清理。远端删除队列中的账号和会话 ID、普通媒体、Cookie 文件仍须依靠磁盘权限和卷加密保护。备份数据库时请单独保管 `storage.key`，密钥丢失后无法解密。
- 普通媒体默认最多保留 2 GiB，达到容量后停止发布新文件。链接默认 900 秒有效。仅清理符合生成文件名规则的文件，仍请使用独立目录。切换模式后会使用当前配置计算磁盘媒体的清理时间。临时模式仅在内存缓存已下载的媒体（总上限 64 MiB），上游下载和附件处理仍会使用临时文件。
- 模型列表按账号当前状态计算。Token 用量仍为估算，网页端不支持的采样参数不会生效。工具调用的实际执行方必须自行授权和校验参数。

## 配置文件与环境变量

服务读取 `config/config.yaml`，或 `CONFIG_PATH` 指定的文件。名为 `CONFIG_` 加上配置项路径的环境变量（层级之间用 `__` 分隔）会覆盖该配置项：

```bash
export CONFIG_SERVER__API_KEY="$(openssl rand -hex 32)"
export CONFIG_SERVER__ADMIN_KEY="$(openssl rand -hex 32)"
export CONFIG_GEMINI__CLIENTS__0__ID=work
export CONFIG_GEMINI__CLIENTS__0__COOKIES='your-cookie-header'
export CONFIG_GEMINI__CLIENTS__0__PROXY="socks5://127.0.0.1:1080"
export CONFIG_GEMINI__CHAT_MODE="auto_delete"
```

- `CONFIG_GEMINI__CLIENTS__<n>__<key>` 修改配置文件中的第 `n` 个账号；`n` 是下一个空闲序号时，则新增一个账号。序号再往后会导致服务无法启动。
- `GEMINI_COOKIE_PATH` 指定服务刷新后的 Cookie 的缓存目录。
- 服务不接受的配置值会让它在启动时退出，日志会指出是哪一项。

## 账号

`gemini.clients` 下的每一项对应一个 Google 账号。

- `id`：该账号开启的每个会话都会记录这个值。更新 Cookie 时请保持不变，否则已保存的会话将无法继续。
- `cookies`：已登录的浏览器发往 Gemini 的请求中的 Cookie 请求头（[获取方法](README.zh.md#获取-cookie)）。不填则该客户端以访客身份运行。
- `proxy`：仅用于该账号的代理 URL，可选。
- `impersonate`：供 [`curl_cffi`](https://github.com/lexiforest/curl_cffi) 使用的浏览器指纹，例如 `chrome`，可选。

## 会话模式

`gemini.chat_mode` 决定服务在你的 Google 账号中开启的会话如何处置。

| 模式 | 是否保留在 Google 账号中 | 多轮上下文 |
| --- | --- | --- |
| `normal`（默认） | 保留，直到你手动删除 | 可靠 |
| `temporary` | 从不保存 | 尽力而为 |
| `auto_delete` | 保留，闲置后删除 | 可靠 |

**`temporary`** 使用 Google 临时会话，跳过本地会话库。请每次发送完整历史。

**`auto_delete`** 使用普通会话，并在连续 `gemini.auto_delete_ttl` 秒没有请求后（默认 `86400`，最小 `60`），把它从 Google 账号和本地存储中一并删除。

- 只会删除服务在该模式下开启的会话。其他模式下的会话，以及账号里的其他任何内容，都不会被触碰。
- 删除由周期性的清理任务执行，间隔为 TTL 的一半（最短一分钟，最长六小时），因此会话的实际存活时间可能比 TTL 多出一个间隔。
- 删除连续失败五次后保留失败记录，可在管理台重试。
- 生成的媒体文件按相同的 TTL 过期。

修改 `chat_mode` 之后，位于 `auto_delete` 边界另一侧的已保存会话不会被继续使用，其历史会重放到一个新会话中；在 `auto_delete` 下开启的会话仍会按期删除。

## 附件和独立文件库

- 管理台的附件配置对应 `server.upload_file_mb`、`upload_video_mb`、`upload_max_files` 和 `upload_total_mb`。默认上限依次为 100 MB、2,000 MB、10 个、20,000 MB，按十进制计算。合计为网关上限，实际可用数量、视频时长和上下文还受账号与模型限制。视频按扩展名和常见容器文件头识别。
- `POST /v1/files` 每次收一个文件，传输限制独立于 `server.max_request_body_bytes`。反向代理需额外允许 multipart 封装开销，并留出足够的上传时间。远程 URL 下载超时默认 120 秒。
- 文件以原始内容保存在 `storage.path/uploads` 下的私有子目录，按调用密钥隔离。默认总容量 `storage.upload_store_bytes` 为 40 GB，最多 10,000 个文件，`storage.upload_ttl_hours` 默认 48 小时。到期后不能访问，后台定期清理。上传期间需要临时磁盘空间。生产部署请使用加密卷，避免将该目录配置为静态资源目录。

## 访客与失效的 Cookie

没有配置 `cookies` 的客户端是访客。访客只能回答文本请求：不能上传文件，不能选择模型，也不保留历史。

- 优先使用有账号的客户端。只有在它们都不可用时，访客才会收到请求；如果只剩访客，需要上传的请求会返回 `503`。
- 配置了 Cookie 的客户端永远不会以访客身份运行。当 Google 不再接受它的 Cookie 时（无论是启动时，还是之后因过期或续期失败），错误会记入日志，该客户端停止服务，它正在处理的请求返回 `503`。之后每个本会用到它的请求都会先尝试重启它；只要 Google 仍拒绝它的 Cookie，请求就会交给其他客户端，没有可用客户端时返回 `503`。通过配置文件或环境变量更新 Cookie 后需重启服务。在管理台登记的文件账号可直接点击「更新凭证」，验证通过后立即生效。请关闭反向代理对管理接口请求体的记录。
- 未配置可用账号时仍能进入管理台，就绪检查默认返回 503。
- 客户端未运行，或配置了 Cookie 但 Google 不再接受时，`/health` 会把它报告为不健康。访客在运行时是健康的。`gemini.guest_mode` 决定何时因不健康的客户端返回 HTTP 503：

| `guest_mode` | `/health` 返回 503 的条件 |
| --- | --- |
| `strict` | 任一客户端不健康 |
| `adaptive`（默认） | 所有客户端都不健康 |
| `permissive` | 不会因客户端状态而返回 503 |

存储故障始终返回 503。

## 模型

模型在启动时从各个账号自动发现，无需配置。能用哪些模型、它们叫什么名字，取决于账号的订阅档位。

- 请求可以使用列表中的名称，也可以使用显示名称。
- 匹配是宽松的。版本号会被忽略，并且只要匹配到列表名称中的一个词即可，因此 `gemini-2.5-pro` 和 `pro` 都会解析为 `gemini-pro`。
- 匹配不到任何模型的名称会以 `400` 拒绝。服务不会改用其他模型。

## Gem

> [!WARNING]
> Google 已宣布[下线 Gem](https://support.google.com/gemini/answer/18560919)：个人账号自 2026-11-17 起只读，2026-12-17 移除；Workspace 账号为 2027 年 3 月，教育账号为 2027 年 6 月。服务不再创建 Gem，此功能只会在账号还保留 Gem 时，使用旧版本服务创建的 Gem。账号失去 Gem 后请把策略改回 `off`：被 Google 拒绝的 Gem 请求最多会重试约 15 秒，每次重试都会重启客户端，之后提示词才放在消息正文中发送，每个请求都是如此。

默认关闭。设置 `gemini.gems.policy: fetch_only` 后，`/v1/chat/completions` 或 `/v1/responses` 请求开头的系统提示词，会改为引用旧版本服务为它保存在 Google 账号里的 Gem（Gemini 中保存的自定义指令，名为 `fastapi_policy_...`），而不再放进消息正文。没有对应 Gem 或 Gem 无法使用时，提示词放在消息正文中发送。

- Gem 会一直保留在账号中，直到你删除。再设置 `cleanup.enabled: true` 后，超过 `cleanup.unused_days`（默认 `7`）未使用的 Gem 会被清理任务删除（启动时运行一次，之后每 6 小时一次），并且每个 Gem 的描述会被更新以记录最近使用时间。
- 访客会话和 Gemini 原生接口的请求始终把提示词放在消息正文中发送。

## 输入长度

输入超过 `gemini.max_chars_per_request` 的 90%（`temporary` 模式下为 81%）时，会作为 `message.txt` 附件发送给 Gemini。`server.max_request_body_bytes` 是另一项针对 HTTP 请求体的本地保护，与 Gemini 实际接受的长度无关。
