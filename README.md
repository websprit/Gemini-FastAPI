# Gemini-FastAPI

[![Python 3.13](https://img.shields.io/badge/python-3.13+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-green.svg)](https://fastapi.tiangolo.com/)
[![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

[ English | [中文](README.zh.md) ]

Web-based Gemini models wrapped into an OpenAI-compatible API. Powered by [HanaokaYuzu/Gemini-API](https://github.com/HanaokaYuzu/Gemini-API).

**The gateway uses a Gemini web session and requires its own API key. The operator console has a separate key.**

## Features

- **No Google API key**: authenticates with the cookies of a signed-in Gemini web session.
- **Three API surfaces**: OpenAI Chat Completions, OpenAI Responses, and Gemini-native `generateContent`.
- **Streaming, tool calling and structured output** on every surface.
- **Multi-modal**: image and file input, and image generation.
- **Google Search included**: answers can draw on Gemini's built-in web search.
- **Conversation reuse**: a follow-up request continues the same Google chat instead of resending the history.
- **Multiple accounts**: requests are spread across accounts, each with its own proxy.

## Quick Start

You need Python 3.13+, [uv](https://docs.astral.sh/uv/), and a Google account that can use [Gemini](https://gemini.google.com/). To run in a container instead, see [Docker](#docker).

```bash
uv sync --locked
uv run python run.py
```

Run from this checkout. Open [the operator console](http://127.0.0.1:8000/admin).

1. Sign in with the locally generated `.secrets/admin.key`. The primary API key is in `.secrets/api.key`.
2. Enroll a short ID such as `work` or an email address such as `user@example.com`. The email serves only as an ID. In **导入凭证**, paste your authorized single-line Cookie value or select a `.cookie` or `.txt` file containing that value (up to 64 KiB). Click **验证并保存**. After successful validation, the server saves the credential in `.secrets/accounts/<id>.cookie` with mode 0600.
3. Use **导入凭证** or **更新凭证** for enrolled accounts. Failed validation leaves the previous file intact. You can also prepare files on the server and enroll them with **加载并验证**. Enrolled files are checked about every 30 seconds and on demand. The service does not read browser profiles. The console works before any account is ready. Readiness returns 503 by default until an account connects.
4. Issue a separate key for each user. These keys are shown only at creation. Keep the primary API key private.

List the available models before replacing the example model name.

```bash
API_KEY="$(cat .secrets/api.key)"
curl http://127.0.0.1:8000/v1/models -H "Authorization: Bearer $API_KEY"
curl http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer $API_KEY" -H "Content-Type: application/json" \
  -d '{"model":"MODEL_FROM_THE_LIST","messages":[{"role":"user","content":"Hello"}]}'
```

### Getting your cookies

1. Open [Gemini](https://gemini.google.com/) in a private window and sign in to the one account the server should use. With several accounts signed in, the server uses the first.
2. Open Developer Tools (F12), go to **Network**, and reload the page.
3. Select a request to `gemini.google.com`, such as `app` or `batchexecute`.
4. Under **Request Headers**, copy the whole value of `cookie`.
5. Close the private window without signing out, so the browser stops renewing the cookies you copied.

> [!WARNING]
> These cookies give access to your Google account. Keep them out of version control.

- **Use Firefox if cookies expire within hours.** Chromium-based browsers bind sessions to the device, so cookies copied from them cannot be renewed.
- **Turn on [Gemini Apps activity](https://myactivity.google.com/product/gemini).** Without it Google can drop a chat at any time, and a multi-turn conversation loses its context.

## Docker

Build this checkout. Supply two distinct random secrets of at least 24 characters each via the environment. The example publishes only on loopback. The container runs as UID 10001. Ensure bind mounts are accessible to that user. Use a trusted HTTPS reverse proxy for administration when Docker forwards traffic from a non-loopback address.

```bash
docker build -t gemini-fastapi:local .
docker run --rm -p 127.0.0.1:8000:8000 \
  -v gemini-data:/app/data -v gemini-cache:/app/cache \
  -v gemini-private:/app/.secrets \
  -e CONFIG_SERVER__API_KEY -e CONFIG_SERVER__ADMIN_KEY \
  gemini-fastapi:local
```

The image excludes the checkout’s configuration. Mount `/app/config/config.yaml` read-only if needed. Preserve the data, cookie cache and private volumes. Reopening the database requires the matching `storage.key`. Redact query strings at your reverse proxy. See [deployment notes](CONFIG.md).

## API

| Endpoint | Description |
| --- | --- |
| `GET /v1/models` | Models the configured accounts can serve. |
| `POST /v1/files` | Upload one multipart file and get a reusable ID. |
| `GET /v1/files`, `GET /v1/files/{id}` | List the calling key’s files or retrieve metadata. |
| `GET /v1/files/{id}/content`, `DELETE /v1/files/{id}` | Download or delete a local file. |
| `POST /v1/chat/completions` | OpenAI Chat Completions: streaming, tools, image and file input, `response_format`. |
| `POST /v1/responses` | OpenAI Responses: streaming, tools, image and file input, image generation, `text.format`. |
| `GET /v1beta/models`, `GET /v1beta/models/{model}` | Gemini-native model listing. |
| `POST /v1beta/models/{model}:generateContent` | Gemini-native generation. |
| `POST /v1beta/models/{model}:streamGenerateContent` | Gemini-native streaming generation. |
| `GET /health` | Readiness flag only. Details require operator authentication. |
| `GET /media/{filename}` | Generated images and media. Responses link here with a signed token. |

Model and generation endpoints require an API key. Prefer `Authorization: Bearer <key>` or the native `x-goog-api-key` header. Gemini also accepts the SDK’s `key` query parameter. Google-style authentication on `/v1/models…` selects the native routes. Signed media links grant access until expiry or revocation of the issuing API key.

### Independent file uploads

Upload one file per multipart request. Use the same API key to reference its returned `id`. Supported purposes are `user_data` (default), `assistants` and `vision`. The gateway stores files locally for 48 hours by default. It forwards them to Gemini when used in a prompt, which requires a signed-in account. Deleting a local file does not retract content already sent to Gemini.

```bash
BASE=http://127.0.0.1:8000/v1
FILE_ID=$(curl -fsS "$BASE/files" -H "Authorization: Bearer $API_KEY" \
  -F purpose=user_data -F file=@report.pdf | jq -r .id)
curl -fsS "$BASE/chat/completions" -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d "$(jq -n --arg id "$FILE_ID" --arg model "$MODEL" \
    '{model:$model,messages:[{role:"user",content:[{type:"text",text:"Summarize"},{type:"file",file:{file_id:$id}}]}]}')"
```

Set `$MODEL` to an ID from `/v1/models`. For `/v1/responses`, add `{"type":"input_file","file_id":"file-…"}` to the message content array. Images may also use `input_image`. Add one content item for each ID.

Default limits follow [Gemini Apps](https://support.google.com/gemini/answer/14903178?hl=en) at up to ten attachments per prompt, 100 MB each or 2 GB per video. JSON requests have a separate 144 MiB ceiling including Base64 overhead. Prefer independent uploads for large inputs. The console can lower attachment limits.

### Compatibility

Gemini Web offers fewer controls than the APIs this server imitates. A valid request is not rejected because of an option that cannot be forwarded.

- **Ignored options.** `temperature`, `top_p`, output-token limits, `parallel_tool_calls`, Gemini `generationConfig` fields and safety settings are accepted and have no effect.
- **Rejected input.** Malformed requests, and anything the server cannot resolve at all: a `file_id` issued by another service, a `cachedContent` handle, or earlier turns referenced by `previous_response_id` or `conversation` on `/v1/responses`. Send those turns in `input` instead.
- **Errors use the envelope of the API that was called**: `{"error": {"message", "type", "param", "code"}}` on the OpenAI endpoints, `{"error": {"code", "message", "status"}}` on the Gemini-native endpoints. A malformed request is a `400` on both.
- **Generated videos and audio are returned as links** in the reply text on every endpoint. Images are links too on the OpenAI endpoints, where `/v1/responses` adds an `image_generation_call` item for each; the Gemini-native endpoints return them as `inlineData` parts instead.
- **Structured output is requested in the prompt** and checked by the server afterwards, because Gemini Web has no constrained decoding.
  - With `strict: true`, a reply that does not match the schema is an error: `502`, or an error event when streaming.
  - With `strict: false` (the default on both OpenAI surfaces) or JSON mode, the reply is returned as it is.
  - Gemini-native `responseSchema` and `responseJsonSchema` are always best effort.
  - A turn that returns a tool call is not checked against the response schema.
- **Tool calls are requested in the prompt as well**, and checked once the reply is complete.
  - A call to a tool the request does not offer is an error: `502`, or an error event when streaming. Any call under `tool_choice: "none"` or Gemini-native mode `NONE` counts as one.
  - So is a call whose arguments fail the schema of a `strict: true` function, or of any function under Gemini-native modes `ANY` and `VALIDATED`. Other calls are returned even when their arguments miss the schema, with a warning in the log. An omitted `strict` is not enforced, and `/v1/responses` reports it back as `false`.
  - Arguments keep their JSON types, except where only the text fits the parameter's schema: `10001` for a string parameter stays `"10001"`.
- **Schemas the server cannot evaluate are still sent to the model, but not enforced**, and do not fail the request. That covers invalid JSON Schema, a `responseSchema` that does not translate to JSON Schema, a `$ref` that does not resolve (remote references are never fetched), and regex keywords that exceed `server.schema_validation_budget_seconds`. The one exception is a `responseJsonSchema` that is not valid JSON Schema, which is a `400`.
- **Streaming with a schema** delivers the answer as one chunk, since JSON can only be validated once it is complete.
- **Google's SDKs work with their default settings** for chats with text and images, streamed or not, and for `responseSchema` and function tools. Field names are accepted in camelCase or snake_case, as Google accepts them.

## Configuration

Settings live in [`config/config.yaml`](config/config.yaml), and environment variables can override any of them. [CONFIG.md](CONFIG.md) covers both, along with accounts, chat modes, guests and rejected cookies, models, gems and input size.

## Maintenance

[`scripts/USAGE.md`](scripts/USAGE.md) covers the scripts for dumping and pruning the conversation store.

## Acknowledgments

- [HanaokaYuzu/Gemini-API](https://github.com/HanaokaYuzu/Gemini-API) - The underlying Gemini web API client
- [zhiyu1998/Gemi2Api-Server](https://github.com/zhiyu1998/Gemi2Api-Server) - This project originated from this repository. After extensive refactoring and engineering improvements, it has evolved into an independent project, featuring multi-turn conversation reuse among other enhancements. Special thanks for the inspiration and foundational work provided.

## Disclaimer

This project is not affiliated with Google or OpenAI and is intended solely for educational and research purposes. It uses reverse-engineered APIs and may not comply with Google's Terms of Service. Use at your own risk.
