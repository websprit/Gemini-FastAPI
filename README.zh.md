# Gemini-FastAPI

[![Python 3.13](https://img.shields.io/badge/python-3.13+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-green.svg)](https://fastapi.tiangolo.com/)
[![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

[ [English](README.md) | 中文 ]

将 Gemini 网页端模型封装为兼容 OpenAI API 的 API Server。基于 [HanaokaYuzu/Gemini-API](https://github.com/HanaokaYuzu/Gemini-API) 实现。

**使用 Gemini 网页会话访问模型。网关要求独立的调用密钥，管理台使用另一把密钥。**

## 功能特性

- **无需 Google API Key**：使用已登录的 Gemini 网页会话的 Cookie 进行认证。
- **三套 API 接口**：OpenAI Chat Completions、OpenAI Responses，以及 Gemini 原生的 `generateContent`。
- **流式输出、工具调用与结构化输出**：三套接口均支持。
- **多模态**：支持图片与文件输入，以及图片生成。
- **内置 Google 搜索**：回答可以使用 Gemini 网页端自带的搜索能力。
- **会话复用**：后续请求会接着同一个 Google 会话继续，而不是重新发送全部历史。
- **多账号**：请求在多个账号之间分发，每个账号可单独配置代理。

## 快速开始

需要 Python 3.13+、[uv](https://docs.astral.sh/uv/)，以及一个可以使用 [Gemini](https://gemini.google.com/) 的 Google 账号。如需在容器中运行，请参见 [Docker](#docker)。

```bash
uv sync --locked
uv run python run.py
```

在当前仓库根目录执行以上命令，然后打开 [管理台](http://127.0.0.1:8000/admin)。

1. 用本机首次启动生成的 `.secrets/admin.key` 登录。默认调用密钥位于 `.secrets/api.key`。
2. 在「账号管理」登记短名（如 `work`）或邮箱（如 `user@example.com`）。邮箱只用作账号 ID。在「导入凭证」中粘贴自己已授权的单行 Cookie 值，或选择包含该值的 `.cookie` 或 `.txt` 文件（最多 64 KiB）。点击「验证并保存」。验证通过后，服务会将凭证保存到 `.secrets/accounts/<账号ID>.cookie`，文件权限为 0600。
3. 已登记的账号可点击「导入凭证」或「更新凭证」。更新验证失败会保留原文件。也可直接在服务器上放置同名文件，点击「加载并验证」登记。服务约每 30 秒检查已登记的文件，也可点击「重新检查」。服务不会读取浏览器的登录数据库。没有可用账号时，管理台仍可使用，默认就绪检查返回 503。
4. 在「调用密钥」中为不同使用者分别签发密钥。每把密钥只在创建时显示一次。请勿共享主密钥。

用下面的命令查看模型，并将示例中的模型名称换成实际返回值。

```bash
API_KEY="$(cat .secrets/api.key)"
curl http://127.0.0.1:8000/v1/models -H "Authorization: Bearer $API_KEY"
curl http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer $API_KEY" -H "Content-Type: application/json" \
  -d '{"model":"MODEL_FROM_THE_LIST","messages":[{"role":"user","content":"Hello"}]}'
```

### 获取 Cookie

1. 在无痕窗口中打开 [Gemini](https://gemini.google.com/)，只登录要给服务使用的那一个账号。同时登录多个账号时，服务使用第一个。
2. 打开开发者工具（F12），进入 **Network**（网络）面板，刷新页面。
3. 选中一个发往 `gemini.google.com` 的请求，例如 `app` 或 `batchexecute`。
4. 在 **Request Headers**（请求标头）中复制 `cookie` 的完整值。
5. 关闭无痕窗口，但不要退出登录，这样浏览器就不会再更新你复制的 Cookie。

> [!WARNING]
> 这些 Cookie 可以访问你的 Google 账号，请勿提交到版本控制。

- **如果 Cookie 几小时内就失效，请改用 Firefox。** 基于 Chromium 的浏览器会把会话绑定到设备，从中复制出来的 Cookie 无法续期。
- **请开启 [Gemini Apps 应用活动](https://myactivity.google.com/product/gemini)。** 未开启时 Google 随时可能丢弃会话，多轮对话会因此丢失上下文。

## Docker

从当前工作区构建镜像。通过运行环境注入两个不同的随机密钥，每个至少 24 个字符。以下命令只向本机发布端口。容器以 UID 10001 运行，挂载宿主机目录时需授予该用户适当权限。请在受信任的 HTTPS 反向代理后使用管理台，容器内看到的非回环来源不能通过 HTTP 管理。

```bash
docker build -t gemini-fastapi:local .
docker run --rm -p 127.0.0.1:8000:8000 \
  -v gemini-data:/app/data -v gemini-cache:/app/cache \
  -v gemini-private:/app/.secrets \
  -e CONFIG_SERVER__API_KEY -e CONFIG_SERVER__ADMIN_KEY \
  gemini-fastapi:local
```

镜像不包含工作区中的配置文件。可按需只读挂载 `/app/config/config.yaml`。保留数据、会话缓存和凭证三个卷。数据库需要对应的 `storage.key` 才能重开。对外部署时请使用可信代理，避免记录包含令牌的查询字符串。详见 [部署与升级](CONFIG.zh.md)。

## API 接口

| 接口 | 说明 |
| --- | --- |
| `GET /v1/models` | 已配置账号可以使用的模型。 |
| `POST /v1/files` | 通过 multipart/form-data 上传一个文件，返回可复用的 `id`。 |
| `GET /v1/files`、`GET /v1/files/{id}` | 列出当前密钥的文件或查询单个文件信息。 |
| `GET /v1/files/{id}/content`、`DELETE /v1/files/{id}` | 下载或删除本地文件。 |
| `POST /v1/chat/completions` | OpenAI Chat Completions：流式输出、工具调用、图片与文件输入、`response_format`。 |
| `POST /v1/responses` | OpenAI Responses：流式输出、工具调用、图片与文件输入、图片生成、`text.format`。 |
| `GET /v1beta/models`、`GET /v1beta/models/{model}` | Gemini 原生的模型列表。 |
| `POST /v1beta/models/{model}:generateContent` | Gemini 原生的生成接口。 |
| `POST /v1beta/models/{model}:streamGenerateContent` | Gemini 原生的流式生成接口。 |
| `GET /health` | 仅返回就绪标志。详细信息见管理台。 |
| `GET /media/{filename}` | 生成的图片和媒体文件。响应中的链接带有签名令牌。 |

所有模型和生成接口都要求调用密钥。优先使用 `Authorization: Bearer <key>` 或 Gemini 的 `x-goog-api-key`。为兼容 SDK 仍接受 Gemini 的 `key` 查询参数。以 Google 方式传入密钥的 `/v1/models…` 请求会由原生接口处理。媒体链接包含短期签名，持有链接即可访问，撤销相应调用密钥后链接也会失效。

### 独立文件上传

先上传，再用同一把调用密钥引用返回的 `id`。每次上传一个文件，支持 `purpose=user_data`（默认）、`assistants` 或 `vision`。上传只写入本机文件库。将文件用于对话时才转发给 Gemini，需有可用的已登录账号。文件默认保留 48 小时，可提前删除。删除本地文件不会撤回已发送给 Gemini 的内容。

```bash
BASE=http://127.0.0.1:8000/v1
FILE_ID=$(curl -fsS "$BASE/files" -H "Authorization: Bearer $API_KEY" \
  -F purpose=user_data -F file=@report.pdf | jq -r .id)
curl -fsS "$BASE/chat/completions" -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d "$(jq -n --arg id "$FILE_ID" --arg model "$MODEL" \
    '{model:$model,messages:[{role:"user",content:[{type:"text",text:"Summarize"},{type:"file",file:{file_id:$id}}]}]}')"
```

将示例中的 `$MODEL` 设为 `/v1/models` 返回的模型 ID。使用 `/v1/responses` 时，在消息的 `content` 数组中加入 `{"type":"input_file","file_id":"file-…"}`。图片也可使用 `input_image`。引用多个文件时，每个文件使用独立的内容项。

默认按 [Gemini 网页端说明](https://support.google.com/gemini/answer/14903178?hl=zh-Hans) 设置每次最多 10 个附件，普通文件每个 100 MB，视频每个 2 GB。JSON 请求体另限 144 MiB，包含 Base64 开销。大文件建议使用独立上传。管理台「网关设置」可调低附件限制。

### 兼容性

Gemini 网页端提供的控制项比本服务所模拟的 API 少。合法的请求不会因为某个无法转发的选项而被拒绝。

- **会被忽略的选项。** `temperature`、`top_p`、输出 token 上限、`parallel_tool_calls`、Gemini 的 `generationConfig` 字段和安全设置都会被接受，但不产生任何效果。
- **会被拒绝的输入。** 格式错误的请求，以及服务完全无法解析的内容：其他服务签发的 `file_id`、`cachedContent` 句柄，以及 `/v1/responses` 上用 `previous_response_id` 或 `conversation` 引用的前几轮对话。请把这几轮放在 `input` 中发送。
- **错误使用被调用 API 自己的格式**：OpenAI 接口为 `{"error": {"message", "type", "param", "code"}}`，Gemini 原生接口为 `{"error": {"code", "message", "status"}}`。格式错误的请求在两者上都返回 `400`。
- **生成的视频和音频以链接形式返回**，在所有接口上都放在回复文本中。图片在 OpenAI 接口上同样是链接，其中 `/v1/responses` 还会为每张图片附带一个 `image_generation_call` 项；Gemini 原生接口则以 `inlineData` 分段返回图片。
- **结构化输出是在提示词中提出要求**，再由服务在事后校验，因为 Gemini 网页端没有约束解码。
  - `strict: true` 时，回复不符合 Schema 即为错误：返回 `502`，流式响应中则是一个错误事件。
  - `strict: false`（两套 OpenAI 接口的默认值）或 JSON 模式下，回复按原样返回。
  - Gemini 原生的 `responseSchema` 和 `responseJsonSchema` 始终是尽力而为。
  - 返回工具调用的那一轮不按响应 Schema 校验。
- **工具调用同样是在提示词中提出要求**，在回复完整后校验。
  - 调用了请求没有提供的工具即为错误：返回 `502`，流式响应中则是一个错误事件。`tool_choice: "none"` 或 Gemini 原生 `NONE` 模式下的任何调用都属于这种情况。
  - 函数声明了 `strict: true`，或在 Gemini 原生 `ANY`、`VALIDATED` 模式下，参数不符合 Schema 的调用也是错误。其他调用即使参数不符合 Schema 也照样返回，并在日志中记录警告。省略 `strict` 时不做强制校验，`/v1/responses` 会把它回报为 `false`。
  - 参数保留其 JSON 类型，但只有原文符合参数 Schema 时保留原文：字符串参数的 `10001` 仍是 `"10001"`。
- **服务无法求值的 Schema 仍会发给模型，但不会被强制执行**，也不会导致请求失败。包括非法的 JSON Schema、无法翻译成 JSON Schema 的 `responseSchema`、无法解析的 `$ref`（远程引用一律不会去抓取），以及正则关键字超出 `server.schema_validation_budget_seconds` 的情况。唯一的例外是不合法的 `responseJsonSchema`，会返回 `400`。
- **带 Schema 的流式响应**会在校验后作为单个分块返回，因为 JSON 只有完整后才能校验。
- **Google 的 SDK 使用默认设置即可**，文字和图片的对话（流式和非流式）以及 `responseSchema` 和函数工具都可以正常使用。字段名接受驼峰和下划线两种形式，与 Google 一致。

## 配置说明

配置项都在 [`config/config.yaml`](config/config.yaml) 中，任何一项都可以用环境变量覆盖。[CONFIG.zh.md](CONFIG.zh.md) 说明了这两种方式，以及账号、会话模式、访客与失效的 Cookie、模型、Gem 和输入长度。

## 维护

导出和清理会话存储的脚本见 [`scripts/USAGE.md`](scripts/USAGE.md)。

## 鸣谢

- [HanaokaYuzu/Gemini-API](https://github.com/HanaokaYuzu/Gemini-API) - 底层 Gemini Web API 客户端
- [zhiyu1998/Gemi2Api-Server](https://github.com/zhiyu1998/Gemi2Api-Server) - 本项目最初基于此仓库，经过深度重构与工程化改进，现已成为独立项目，并增加了多轮会话复用等新特性。在此表示特别感谢。

## 免责声明

本项目与 Google 或 OpenAI 无关，仅供学习和研究使用。本项目使用了逆向工程 API，可能不符合 Google 服务条款。使用风险自负。
