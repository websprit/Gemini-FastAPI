import asyncio
import io
import reprlib
import uuid
from collections.abc import AsyncGenerator, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

import orjson
from fastapi import APIRouter, Depends, HTTPException, Request, status
from gemini_webapi import ModelOutput
from gemini_webapi.client import ChatSession
from gemini_webapi.exceptions import AuthError, ModelInvalidError
from loguru import logger

from app.models import (
    AppContentItem,
    AppMessage,
    AppToolCall,
    AppToolCallFunction,
    ChatCompletionChoice,
    ChatCompletionMessageToolCall,
    ChatCompletionNamedToolChoice,
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatCompletionResponseMessage,
    CompletionUsage,
    ConversationInStore,
    FunctionCall,
    FunctionCallOutput,
    FunctionTool,
    ImageGeneration,
    ImageGenerationCall,
    ModelData,
    ModelListResponse,
    ResponseCreateRequest,
    ResponseFormatJSONObject,
    ResponseFormatText,
    ResponseFormatTextJSONSchemaConfig,
    ResponseFunctionToolCall,
    ResponseInputFile,
    ResponseInputImage,
    ResponseInputMessage,
    ResponseInputText,
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
    ResponseReasoningItem,
    ResponseUsage,
    StructuredOutputRequirement,
    ToolChoiceFunction,
    ToolChoiceTypes,
)
from app.server.media import _Downloads
from app.server.middleware import (
    get_temp_dir,
    verify_api_key,
)
from app.services import (
    GeminiClientPool,
    GeminiClientWrapper,
    LMDBConversationStore,
    access,
    uploads,
)
from app.services.client import process_conversation
from app.services.lmdb import cid_of
from app.utils import g_config
from app.utils.config import ChatMode
from app.utils.helper import (
    SCHEMA_ADHERENCE_PROMPT,
    STRICT_SCHEMA_ADHERENCE_PROMPT,
    STRUCTURED_JSON_WRAP_HINT,
    StructuredOutputValidationError,
    ToolCallValidationError,
    append_tool_hint_to_last_user_message,
    build_image_generation_instruction,
    build_tool_prompt,
    calculate_usage,
    convert_to_app_messages,
    extract_named_tool_choice,
    normalize_app_message_role,
    process_llm_output,
    text_from_message,
    validate_json_schema,
)

from .output import _create_responses_standard_payload, _image_generation_call, _tool_choice_failure
from .streaming import _create_real_streaming_response, _create_responses_real_streaming_response

MAX_CHARS_PER_REQUEST = int(g_config.gemini.max_chars_per_request * 0.9)
# Google's temporary chat mode accepts a smaller payload than a normal chat, so tighten
# the guardrail further on top of the standard 10% safety margin.
TEMPORARY_MAX_CHARS_PER_REQUEST = int(MAX_CHARS_PER_REQUEST * 0.9)

router = APIRouter(dependencies=[Depends(verify_api_key)])
_first_seen: dict[str, int] = {}


@dataclass
class _Sent:
    """A request sent upstream: its reply, and the chat the turn is stored under."""

    output: AsyncGenerator[ModelOutput] | ModelOutput
    session: ChatSession
    model: str  # resolved; what the chat is stored under
    prepared: list[AppMessage]  # with the tool and output instructions; what is stored

    async def persist(
        self, reply: str | list[AppContentItem] | None, tool_calls: list[AppToolCall] | None
    ) -> None:
        """Record this turn as the client's latest chat and store the history so a later request
        can continue it. A storage failure is logged, not raised: the reply is already made."""
        client = cast(GeminiClientWrapper, self.session.geminiclient)
        # This turn is now the last chat this client opened; any window it replaced is closed. Set
        # before the store, so a persistence failure cannot leave a closed window looking reusable,
        # and in every mode, since a guest's chats are ephemeral whatever the mode.
        client.latest_chat_cid = cid_of(self.session.metadata)
        if _use_temporary_chat_mode():
            return
        chat_scope = client.chat_scope(False)

        try:
            reply_message = AppMessage(
                role="assistant", content=reply or None, tool_calls=tool_calls or None
            )

            # An ephemeral chat is worth storing like any other while its window is live, tagged
            # with that window so a later session cannot mistake it for one of its own.
            await asyncio.to_thread(
                LMDBConversationStore().store,
                client_id=client.id,
                model=self.model,
                messages=[*self.prepared, reply_message],
                metadata=self.session.metadata,
                chat_scope=chat_scope,
                chat_mode=g_config.gemini.chat_mode,
            )
            logger.debug("Conversation saved to LMDB.")
        except Exception as e:
            logger.warning(f"Failed to save {len(self.prepared) + 1} messages to LMDB: {e}")


def _build_structured_requirement(
    response_format: dict[str, Any] | None,
) -> StructuredOutputRequirement | None:
    """Translate an OpenAI-style response_format into fenced-JSON prompt instructions.

    `json_schema` becomes a validated requirement, `json_object` a best-effort one carrying an
    empty schema, and every other type - including the `text` default - is dropped, since a mode
    this wrapper cannot represent must not block the rest of the request.

    `strict` is read from the payload and defaults to False, matching OpenAI's own default for
    Chat Completions. It has teeth here: Gemini Web has no constrained decoding, so a strict
    requirement that the model misses costs the caller the whole answer. Callers that ask for
    `strict: true` have opted into that; callers that say nothing get the reply as text.
    A schema that is well-formed JSON but not valid JSON Schema is asked for without being
    enforced, rather than failing the request; only a malformed `response_format` is rejected.
    """
    if not response_format:
        return None

    format_type = response_format.get("type")
    if format_type == "json_object":
        return StructuredOutputRequirement(
            schema_name="response",
            schema={},
            instruction=STRUCTURED_JSON_WRAP_HINT,
            strict=False,
        )

    if format_type != "json_schema":
        logger.debug(f"Ignoring response_format type unsupported by Gemini Web: {format_type!r}")
        return None

    json_schema = response_format.get("json_schema")
    if not isinstance(json_schema, dict):
        raise ValueError("response format must contain a json_schema object")

    schema = json_schema.get("schema")
    if not isinstance(schema, dict):
        raise ValueError("json_schema must contain a schema object")

    schema_name = json_schema.get("name") or "response"
    requested_strict = json_schema.get("strict")
    if requested_strict is None:  # absent or null: OpenAI's default
        requested_strict = False
    if not isinstance(requested_strict, bool):
        raise ValueError("json_schema.strict must be a boolean")

    enforced_schema, strict = schema, requested_strict
    try:
        validate_json_schema(schema)
    except ValueError as exc:
        # Same stance as the Gemini surface: a schema we cannot evaluate is still shown to the
        # model, it just cannot be used to judge the reply. Failing the request instead would
        # lose a usable answer over a gap on our side.
        logger.warning(
            f"Asking for schema {schema_name!r} without enforcing it, it is not representable "
            f"as JSON Schema: {exc}"
        )
        enforced_schema, strict = {}, False

    pretty_schema = orjson.dumps(schema, option=orjson.OPT_SORT_KEYS).decode("utf-8")
    instruction_parts = [
        STRUCTURED_JSON_WRAP_HINT,
        SCHEMA_ADHERENCE_PROMPT,
        f'Schema name: "{schema_name}"',
        "JSON Schema:",
        pretty_schema,
    ]
    # Prompted from what the caller asked for, enforced from what we can actually check.
    if requested_strict:
        instruction_parts.insert(1, STRICT_SCHEMA_ADHERENCE_PROMPT)

    instruction = "\n\n".join(instruction_parts)
    return StructuredOutputRequirement(
        schema_name=schema_name,
        schema=enforced_schema,
        instruction=instruction,
        strict=strict,
    )


def _responses_response_format(request: ResponseCreateRequest) -> dict[str, Any] | None:
    """Reduce Responses `text.format` and the legacy `response_format` to one format dict."""
    text_format = request.text.format if request.text is not None else None

    if request.response_format is not None:
        # The legacy project extension only loses to a `text.format` that actually asks for a
        # format; a default or plain-text block alongside it is not a conflict.
        if isinstance(text_format, ResponseFormatText) or text_format is None:
            return request.response_format
        raise ValueError("Use either text.format or response_format, not both")

    if isinstance(text_format, ResponseFormatJSONObject):
        return {"type": "json_object"}
    if not isinstance(text_format, ResponseFormatTextJSONSchemaConfig):
        return None
    if not isinstance(text_format.schema_, dict):
        raise ValueError("text.format.schema is required for json_schema output")
    return {
        "type": "json_schema",
        "json_schema": {
            "name": text_format.name or "response",
            "schema": text_format.schema_,
            "description": text_format.description,
            # Same default as Chat Completions and as OpenAI: an omitted `strict` is best-effort,
            # so one schema cannot hard-fail on one surface and degrade on the other.
            "strict": text_format.strict if text_format.strict is not None else False,
        },
    }


def _log_ignored_openai_options(
    request: ChatCompletionRequest | ResponseCreateRequest,
) -> None:
    """Debug-log generation controls that were accepted but cannot reach Gemini Web."""
    control_fields = {
        "temperature",
        "top_p",
        "max_completion_tokens",
        "max_output_tokens",
        "parallel_tool_calls",
    }
    if ignored := control_fields & request.model_fields_set:
        logger.debug(
            "Ignoring option(s) unsupported by the Gemini Web upstream: "
            f"{', '.join(sorted(ignored))}"
        )


def _tool_choice_declaration_error(
    function_names: set[str],
    has_image_tool: bool,
    tool_choice: Any,
) -> str | None:
    """Reject forced choices that do not name a declared compatible tool."""
    if tool_choice == "required" and not function_names and not has_image_tool:
        return "tool_choice='required' requires at least one tool"
    if (
        target_name := extract_named_tool_choice(tool_choice)
    ) and target_name not in function_names:
        return f"tool_choice names undeclared function {target_name!r}"
    if isinstance(tool_choice, ToolChoiceTypes) and not has_image_tool:
        return "tool_choice='image_generation' requires an image_generation tool"
    return None


def _content_item(
    part: ResponseInputText
    | ResponseInputImage
    | ResponseInputFile
    | ResponseOutputText
    | ResponseOutputRefusal,
    drop_empty: bool,
) -> AppContentItem | None:
    """One part of an input item as a message part; None for a refusal, and with `drop_empty`
    for empty text. A tool result keeps its empty pieces.

    Raises `ValueError` for a reference this wrapper cannot resolve, or a media part whose source
    is missing or ambiguous: dropping either silently would change what the model sees.
    """
    if isinstance(part, ResponseInputImage):
        if bool(part.image_url) == bool(part.file_id):
            raise ValueError("input_image must contain image_url or file_id, never both")
        return AppContentItem(type="image_url", url=part.image_url, file_id=part.file_id)
    if isinstance(part, ResponseInputFile):
        if sum(map(bool, (part.file_url, part.file_data, part.file_id))) != 1:
            raise ValueError("input_file requires exactly one of file_url, file_data or file_id")
        return AppContentItem(
            type="file",
            url=part.file_url,
            file_data=part.file_data,
            filename=part.filename,
            file_id=part.file_id,
        )
    if isinstance(part, ResponseInputText | ResponseOutputText) and (part.text or not drop_empty):
        return AppContentItem(type="text", text=part.text or "")
    return None


def _prepare_messages_for_model(
    source_messages: list[AppMessage],
    tools: Sequence[Any] | None,
    tool_choice: Literal["none", "auto", "required"]
    | ChatCompletionNamedToolChoice
    | ToolChoiceFunction
    | ToolChoiceTypes
    | None,
    extra_instructions: list[str] | None = None,
    inject_system_defaults: bool = True,
) -> list[AppMessage]:
    """Return a copy of messages enriched with tool instructions when needed."""
    prepared = [msg.model_copy(deep=True) for msg in source_messages]

    # Resolve tool names for 'tool' messages by looking back at previous assistant tool calls
    tool_id_to_name = {}
    for msg in prepared:
        if msg.role == "assistant" and msg.tool_calls:
            for tc in msg.tool_calls:
                tool_id_to_name[tc.id] = tc.function.name

    for msg in prepared:
        if msg.role == "tool" and not msg.name and msg.tool_call_id:
            msg.name = tool_id_to_name.get(msg.tool_call_id)

    instructions = (
        [build_tool_prompt(tools, tool_choice)] if inject_system_defaults and tools else []
    )
    instructions += [instruction for instruction in extra_instructions or [] if instruction]
    if instructions:
        combined_instructions = "\n\n".join(instructions)
        if prepared and prepared[0].role == "system" and isinstance(prepared[0].content, str):
            existing = prepared[0].content
            if combined_instructions not in existing:
                separator = "\n\n" if existing else ""
                prepared[0].content = f"{existing}{separator}{combined_instructions}"
        else:
            prepared.insert(0, AppMessage(role="system", content=combined_instructions))

    # A continued chat was given the tool prompt when it was opened; it is only reminded.
    if tools and tool_choice != "none" and not inject_system_defaults:
        append_tool_hint_to_last_user_message(prepared)

    return prepared


def _extract_leading_system_prompt(
    messages: list[AppMessage],
) -> tuple[str | None, list[AppMessage]]:
    """Extract and remove leading text-only system messages, returning joined system text."""
    idx = 0
    system_parts: list[str] = []
    while idx < len(messages) and messages[idx].role == "system":
        msg = messages[idx]
        if isinstance(msg.content, list) and any(item.type != "text" for item in msg.content):
            break
        text = text_from_message(msg).strip()
        if text:
            system_parts.append(text)
        idx += 1

    if not system_parts:
        return None, messages

    return "\n\n".join(system_parts), messages[idx:]


async def _resolve_system_prompt_gem(
    client: GeminiClientWrapper, system_prompt: str | None
) -> str | None:
    """Id of the gem that carries this system prompt, or None to send the prompt inline."""
    if not system_prompt:
        return None
    try:
        return await client.system_prompt_gem_id(system_prompt)
    except Exception as exc:
        logger.warning(
            f"Failed to resolve managed system-prompt gem on client {client.id}; "
            f"falling back to inline system prompt: {exc}"
        )
        return None


def _convert_responses_to_app_messages(
    items: str
    | list[
        ResponseInputMessage
        | ResponseOutputMessage
        | ResponseReasoningItem
        | ResponseFunctionToolCall
        | FunctionCallOutput
        | ImageGenerationCall
    ],
) -> list[AppMessage]:
    """Convert Responses API input items into internal messages.

    Consecutive assistant items - a message, its reasoning, its function calls - are one turn of
    the model and become one message. Raises `ValueError` for a part that cannot be represented.
    """
    if isinstance(items, str):
        return [AppMessage(role="user", content=items)]

    messages: list[AppMessage] = []
    for item in items:
        if isinstance(item, (ResponseInputMessage, ResponseOutputMessage)):
            content = item.content
            if not isinstance(content, str):
                content = [x for part in content if (x := _content_item(part, True))] or None
            messages.append(AppMessage(role=normalize_app_message_role(item.role), content=content))

        elif isinstance(item, ResponseFunctionToolCall):
            call_id = item.call_id or item.id
            if not call_id or not item.name or item.arguments is None:
                logger.warning(
                    f"Skipping incomplete function_call input item: {reprlib.repr(item.model_dump(mode='json'))}"
                )
                continue
            messages.append(
                AppMessage(
                    role="assistant",
                    tool_calls=[
                        AppToolCall(
                            id=call_id,
                            function=AppToolCallFunction(name=item.name, arguments=item.arguments),
                        )
                    ],
                )
            )
        elif isinstance(item, FunctionCallOutput):
            output = item.output
            if isinstance(output, list):
                output = [x for part in output if (x := _content_item(part, False))] or None
            messages.append(AppMessage(role="tool", tool_call_id=item.call_id, content=output))
        elif isinstance(item, ResponseReasoningItem):
            # The reasoning itself is not sent back to the model, but the item still marks a
            # turn of the model: a reply that was only reasoning is stored as an empty one.
            messages.append(AppMessage(role="assistant"))
        # An image_generation_call is skipped: the reply text already links the image, and its
        # base64 is no use to the model as text.

    def as_items(content: str | list[AppContentItem] | None) -> list[AppContentItem]:
        return (
            [AppContentItem(type="text", text=content)]
            if isinstance(content, str)
            else content or []
        )

    turns: list[AppMessage] = []
    for msg in messages:
        last = turns[-1] if turns else None
        if last is None or last.role != "assistant" or msg.role != "assistant":
            turns.append(msg)
            continue
        last.content = [*as_items(last.content), *as_items(msg.content)] or None
        last.tool_calls = [*(last.tool_calls or []), *(msg.tool_calls or [])] or None
    return turns


def _resolve_model_name(pool: GeminiClientPool, name: str) -> str:
    """Canonical name of the model a request asked for, resolved against a client's registry.

    Names, aliases and hex ids all resolve, and every client discovers its own models, so nothing
    here has to be configured or kept up to date. Resolution is canonical on purpose: two aliases
    of one model must reach the same conversation records.

    The name, not the resolved object, is what callers pass on - each client re-resolves it in its
    own registry at send time, where the model header carries that account's tier. Preferring an
    authenticated client keeps a guest, whose registry marks everything but the default
    unavailable, from narrowing what the whole pool accepts.
    """
    # A registry outlives an auto-close, so an idle client still resolves.
    if not pool.clients:
        raise HTTPException(503, "No configured Gemini account")
    for client in sorted(pool.clients, key=lambda c: (c.is_guest(), not c.running())):
        with suppress(ValueError):  # also what a client that never initialized raises
            return client.resolve_model(name).model_name

    if not any(c.is_healthy() for c in pool.clients):
        raise HTTPException(503, "No healthy Gemini account")
    raise ValueError(f"Model '{name}' is not available on any Gemini client.")


def available_models(pool: GeminiClientPool) -> list[ModelData]:
    """Reflect account changes immediately; keep a stable timestamp per model."""
    names = dict.fromkeys(
        model.model_name
        for client in pool.clients
        if client.is_healthy()
        for model in client.list_models() or []
        if model.is_available
    )
    now = int(datetime.now(tz=UTC).timestamp())
    return [ModelData(id=name, created=_first_seen.setdefault(name, now)) for name in names]


def _is_reusable_chat(conv: ConversationInStore, client: GeminiClientWrapper) -> bool:
    """Whether a stored chat can still be continued on this client.

    A normal chat lives in the account's history and stays continuable indefinitely, so only the
    ephemeral records need checking: temporary-mode chats, and everything a guest session opened.
    Those survive only as the one open window of the session that created them, and replaying a
    closed one makes Google answer from a fresh chat without the earlier context - no error, just
    silent loss. So an ephemeral record must still carry the client's current scope, which no
    longer matches once that session is gone (the client was reinitialized), and its cid must be
    the last one this client opened, since a newer conversation has closed anything older.

    A `latest_chat_cid` match is necessary but not proof: the cid's kind is never verified.

    A chat is also never continued across the `auto_delete` boundary. Records are tagged with the
    mode active when they are written, and that tag alone decides whether the chat is later
    removed from the Google account. Continuing a kept chat under `auto_delete` would tag it for
    deletion; continuing an `auto_delete` chat under another mode would keep it alive for good.
    Replaying into a fresh chat keeps every Google chat under the one mode that created it.
    """
    stored_auto_delete = conv.chat_mode == ChatMode.AUTO_DELETE
    if stored_auto_delete != (g_config.gemini.chat_mode == ChatMode.AUTO_DELETE):
        logger.debug(
            f"Stored chat was written under chat mode {conv.chat_mode or 'normal'!r} but "
            f"{g_config.gemini.chat_mode.value!r} is active; replaying the full history in a "
            "fresh conversation."
        )
        return False

    scope = client.chat_scope(_use_temporary_chat_mode())
    if conv.chat_scope is None and scope is None:
        return True

    if conv.chat_scope != scope:
        logger.debug(
            f"Stored chat scope {conv.chat_scope!r} no longer matches client {client.id} "
            f"({scope!r}); the window behind it is gone, so replaying the full history in a "
            "fresh conversation."
        )
        return False

    latest = client.latest_chat_cid
    if not latest:
        logger.debug(f"Client {client.id} has no chat on record; starting a fresh conversation.")
        return False

    cid = cid_of(conv.metadata)
    if cid and cid == latest:
        return True

    logger.debug(
        f"Stored chat {cid!r} is not the latest ({latest!r}) on client {client.id}; a newer "
        "conversation has closed it, so replaying the full history in a fresh conversation."
    )
    return False


async def _find_reusable_session(
    resolved_model: str, messages: list[AppMessage], require_account: bool
) -> tuple[ChatSession, list[AppMessage], ConversationInStore] | None:
    """Find an existing chat session matching the longest suitable history prefix."""
    if _use_temporary_chat_mode() or len(messages) < 2:
        return None
    match = await asyncio.to_thread(
        LMDBConversationStore().longest_prefix, resolved_model, messages
    )
    if not match:
        return None
    conv, search_end = match
    try:
        client = await GeminiClientPool().acquire(conv.client_id)
    except (ValueError, RuntimeError):
        return None
    if (require_account and client.is_guest()) or not _is_reusable_chat(conv, client):
        access.release(client.id)
        return None
    session = client.start_chat(metadata=conv.metadata, model=client.usable_model(resolved_model))
    return session, messages[search_end:], conv


def _use_temporary_chat_mode() -> bool:
    return g_config.gemini.chat_mode == ChatMode.TEMPORARY


def _max_chars_per_request() -> int:
    """Longest prompt sent as text in the active chat mode; anything longer goes as a file."""
    if _use_temporary_chat_mode():
        return TEMPORARY_MAX_CHARS_PER_REQUEST
    return MAX_CHARS_PER_REQUEST


def _requires_upload(messages: list[AppMessage]) -> bool:
    """Whether serving these messages needs a file upload, which a guest session cannot do.

    Attachments do; so does input long enough to be sent as `message.txt`. The length is measured
    before the prompt is assembled, so it slightly underestimates and only steers client choice -
    `_send` makes the real call.
    """
    total = 0
    for message in messages:
        if isinstance(message.content, str):
            total += len(message.content)
        elif isinstance(message.content, list):
            for item in message.content:
                if item.type != "text":
                    return True
                total += len(item.text or "")

    return total > _max_chars_per_request()


async def _restream(
    first: ModelOutput, rest: AsyncGenerator[ModelOutput]
) -> AsyncGenerator[ModelOutput]:
    """Re-emit an already-consumed first chunk, then delegate to the remainder."""
    yield first
    async for chunk in rest:
        yield chunk


async def _send(
    session: ChatSession, text: str, files: list[Any], stream: bool
) -> AsyncGenerator[ModelOutput] | ModelOutput:
    """Send to Gemini, as an attachment when the text is too long for a prompt, pulling the first
    streamed chunk so that start-of-stream errors surface here.

    `send_message_stream` is an async generator function: calling it runs none of its body, so
    without that the request would not reach Google until the caller iterates - by which point
    the HTTP response has already been committed and a failure can no longer be recovered.
    """
    limit = _max_chars_per_request()
    if len(text) > limit:
        if cast(GeminiClientWrapper, session.geminiclient).is_guest():
            # Routing prefers an authenticated client, so this is hit only when the request
            # still landed on a guest: none other was available, or the chat belongs to one.
            raise RuntimeError(
                f"Message length ({len(text)}) exceeds limit ({limit}) and would have to be "
                "sent as an attachment, which a guest cannot upload. Shorten the request."
            )
        logger.info(
            f"Message length ({len(text)}) exceeds limit ({limit}). Converting text to file attachment."
        )
        file_obj = io.BytesIO(text.encode("utf-8"))
        file_obj.name = "message.txt"
        files = [file_obj, *files]
        text = (
            "The user's input exceeds the character limit and is provided in the attached file `message.txt`.\n\n"
            "**System Instruction:**\n"
            "1. Read the content of `message.txt`.\n"
            "2. Treat that content as the **primary** user prompt for this turn.\n"
            "3. Execute the instructions or answer the questions found *inside* that file immediately.\n"
        )

    if len(files) > g_config.server.upload_max_files:
        raise HTTPException(413, "Too many attachments, including the long prompt")
    send = session.send_message_stream if stream else session.send_message
    generator = send(
        text,
        files=files,
        temporary=_use_temporary_chat_mode(),
        extended_thinking=g_config.gemini.extended_thinking,
    )
    if not isinstance(generator, AsyncGenerator):
        return await generator
    try:
        first = await anext(generator)
    except StopAsyncIteration:
        return generator  # already exhausted, so iterating it again simply yields nothing
    except BaseException:
        await generator.aclose()
        raise
    return _restream(first, generator)


async def _send_request(
    *,
    resolved_model: str,
    history: list[AppMessage],
    prepared: list[AppMessage],
    tools: Sequence[Any] | None,
    tool_choice: Literal["none", "auto", "required"]
    | ChatCompletionNamedToolChoice
    | ToolChoiceFunction
    | ToolChoiceTypes
    | None,
    instructions: list[str] | None,
    tmp_dir: Path,
    stream: bool,
) -> _Sent:
    """Continue the stored chat that `history` extends, or open a new one, and send the rest.

    `prepared` is `history` with the tool and output instructions added. It is what reuse is
    matched on and what is stored, system prompt included, so changing or removing a system
    prompt never continues a chat opened under another one.

    A continued chat that Google rejects is evicted and the full history replayed in a fresh one.
    Streaming is recovered as well: the first chunk is pulled here, which is where Google reports
    a rejected chat, so the retry happens before any response is committed to the client. The
    cost is that response headers wait for Google's first chunk.

    Raises `HTTPException`: 400 when there is nothing new to send or an attachment is refused, 503
    when no client could take the request or Google no longer accepts its cookies, 502 when Gemini
    fails.
    """
    pool = GeminiClientPool()
    if scope := access.current.get():
        scope.model = resolved_model
    # Check access even when session reuse would skip sending an earlier turn.
    for message in history:
        if isinstance(message.content, list):
            for item in message.content:
                if item.file_id is not None:
                    await asyncio.to_thread(uploads.lookup, item.file_id)
    system_prompt, without_system = _extract_leading_system_prompt(history)
    if not without_system:
        system_prompt = None  # a request that is only a system prompt keeps it as its message
    needs_upload = _requires_upload(prepared)
    found = await _find_reusable_session(resolved_model, prepared, needs_upload)

    if found:
        session, remain, stored_conv = found
        if not remain:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No new messages.")
        client = cast(GeminiClientWrapper, session.geminiclient)
        if gem_id := await _resolve_system_prompt_gem(client, system_prompt):
            session.gem = gem_id
        to_send = _prepare_messages_for_model(remain, tools, tool_choice, instructions, False)
        logger.debug(
            f"Reused session {reprlib.repr(session.metadata)} - sending {len(to_send)} prepared messages."
        )
    else:
        stored_conv = None
        try:
            client = await pool.acquire(require_account=needs_upload)
            gem_id = await _resolve_system_prompt_gem(client, system_prompt)
            # A system prompt carried by a gem is left out of the message itself.
            to_send = (
                _prepare_messages_for_model(without_system, tools, tool_choice, instructions)
                if gem_id
                else prepared
            )
            session = client.start_chat(model=client.usable_model(resolved_model), gem=gem_id)
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Error preparing conversation")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="No available upstream client",
            ) from e
    try:
        m_input, files = await process_conversation(to_send, tmp_dir)
    except HTTPException:
        raise
    except ValueError as e:  # an attachment that is refused, or whose data is not valid
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Error in preparing conversation: {type(e).__name__}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="No available upstream client"
        ) from e

    try:
        logger.debug(
            f"Client ID: {client.id}, Input length: {len(m_input)}, files count: {len(files)}"
        )
        try:
            output = await _send(session, m_input, files, stream)
        except ModelInvalidError:
            if stored_conv is None:
                raise
            try:
                if LMDBConversationStore().evict(stored_conv):
                    logger.info("Evicted stale conversation metadata after Google rejected it.")
            except Exception as evict_exc:
                logger.warning(f"Failed to evict stale conversation metadata: {evict_exc}")

            logger.warning(
                "Metadata-backed chat reuse failed; retrying with internal history replay in a fresh chat."
            )
            m_input, files = await process_conversation(prepared, tmp_dir)
            # Built before acquiring, so a replay that needs an upload is not handed to a guest.
            access.release(client.id)
            client = await pool.acquire(
                require_account=bool(files) or len(m_input) > _max_chars_per_request()
            )
            session = client.start_chat(model=client.usable_model(resolved_model))
            output = await _send(session, m_input, list(files), stream)
        # Google can stop accepting the cookies while the library retries without a heartbeat. A
        # finished answer is refused then; a stream has already gone out.
        if isinstance(output, ModelOutput) and client.signed_out():
            raise AuthError(f"Google no longer accepts the cookies of client {client.id}.")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Gemini API error: {type(e).__name__}")
        # Cookies rejected, possibly found so by another request's heartbeat: the service is
        # unavailable, not Gemini at fault.
        unavailable = isinstance(e, AuthError) or client.signed_out()
        code = status.HTTP_503_SERVICE_UNAVAILABLE if unavailable else status.HTTP_502_BAD_GATEWAY
        raise HTTPException(status_code=code, detail="Upstream request failed") from e
    return _Sent(output, session, resolved_model, prepared)


@router.get("/v1/models", response_model=ModelListResponse)
async def list_models():
    pool = GeminiClientPool()
    models = available_models(pool)
    return ModelListResponse(data=models)


@router.post("/v1/chat/completions")
async def create_chat_completion(
    request: ChatCompletionRequest,
    raw_request: Request,
    tmp_dir: Path = Depends(get_temp_dir),
):
    base_url = str(raw_request.base_url)
    try:
        model = _resolve_model_name(GeminiClientPool(), request.model)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if not request.messages:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Messages required.")

    _log_ignored_openai_options(request)
    function_names = {tool.function.name for tool in request.tools or []}
    if choice_error := _tool_choice_declaration_error(function_names, False, request.tool_choice):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=choice_error)

    try:
        structured_requirement = _build_structured_requirement(request.response_format)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    extra_instr = [structured_requirement.instruction] if structured_requirement else None

    try:
        app_messages = convert_to_app_messages(request.messages)
    except ValueError as exc:
        raise HTTPException(
            400, "Invalid content. Provide one file_id, file_data or file_url per file"
        ) from exc
    msgs = _prepare_messages_for_model(
        app_messages,
        request.tools,
        request.tool_choice,
        extra_instr,
    )

    completion_id = f"chatcmpl-{uuid.uuid4()}"
    created_time = int(datetime.now(tz=UTC).timestamp())
    sent = await _send_request(
        resolved_model=model,
        history=app_messages,
        prepared=msgs,
        tools=request.tools,
        tool_choice=request.tool_choice,
        instructions=extra_instr,
        tmp_dir=tmp_dir,
        stream=bool(request.stream),
    )

    resp_or_stream = sent.output
    if not isinstance(resp_or_stream, ModelOutput):  # which is what `stream` asked for
        return _create_real_streaming_response(
            sent,
            completion_id,
            created_time,
            request.model,
            base_url,
            structured_requirement,
            request.tools or (),
            request.tool_choice,
        )

    try:
        thoughts, visible_output, tool_calls = process_llm_output(
            resp_or_stream.thoughts,
            resp_or_stream.text,
            structured_requirement,
            request.tools or (),
            request.tool_choice,
        )
    except (StructuredOutputValidationError, ToolCallValidationError) as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    if choice_error := _tool_choice_failure(request.tool_choice, tool_calls):
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=choice_error)

    downloads = _Downloads(base_url)
    downloads.add(resp_or_stream)
    for markdown, _ in await downloads.all():
        visible_output += f"\n\n{markdown}"

    p_tok, c_tok, t_tok, r_tok = calculate_usage(
        sent.prepared, visible_output, tool_calls, thoughts
    )
    payload = ChatCompletionResponse(
        id=completion_id,
        created=created_time,
        model=request.model,
        choices=[
            ChatCompletionChoice(
                index=0,
                message=ChatCompletionResponseMessage(
                    content=visible_output or None,
                    tool_calls=[
                        ChatCompletionMessageToolCall(
                            id=call.id,
                            type="function",
                            function=FunctionCall(
                                name=call.function.name, arguments=call.function.arguments
                            ),
                        )
                        for call in tool_calls
                    ]
                    or None,
                    reasoning_content=thoughts or None,
                ),
                finish_reason="tool_calls" if tool_calls else "stop",
            )
        ],
        usage=CompletionUsage(
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            total_tokens=t_tok,
            completion_tokens_details={"reasoning_tokens": r_tok},
        ),
    )
    await sent.persist(visible_output, tool_calls)
    return payload


@router.post("/v1/responses")
async def create_response(
    request: ResponseCreateRequest,
    raw_request: Request,
    tmp_dir: Path = Depends(get_temp_dir),
):
    base_url = str(raw_request.base_url)
    _log_ignored_openai_options(request)
    for field in ("previous_response_id", "conversation"):
        if getattr(request, field) is not None:
            # Answering without the turns the client left out would look like a model that forgot.
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{field} is not supported; send the earlier turns, including each "
                "response's output items, in input instead.",
            )
    try:
        base_messages = _convert_responses_to_app_messages(request.input)
        structured_requirement = _build_structured_requirement(_responses_response_format(request))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    extra_instr = [structured_requirement.instruction] if structured_requirement else []

    standard_tools = [t for t in request.tools or [] if isinstance(t, FunctionTool)]
    image_tools = [t for t in request.tools or [] if isinstance(t, ImageGeneration)]

    if ignored_image_options := {
        name for image_tool in image_tools for name in image_tool.model_fields_set if name != "type"
    }:
        logger.debug(
            "Ignoring image-generation option(s) unsupported by the Gemini Web upstream: "
            f"{', '.join(sorted(ignored_image_options))}"
        )

    if choice_error := _tool_choice_declaration_error(
        {tool.name for tool in standard_tools},
        bool(image_tools),
        request.tool_choice,
    ):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=choice_error)

    img_instr = build_image_generation_instruction(
        image_tools,
        request.tool_choice if isinstance(request.tool_choice, ToolChoiceTypes) else None,
    )
    if img_instr:
        extra_instr.append(img_instr)
    conv_messages = base_messages
    if request.instructions:
        conv_messages = [AppMessage(role="system", content=request.instructions), *base_messages]
    model_tool_choice = (
        request.tool_choice if isinstance(request.tool_choice, (str, ToolChoiceFunction)) else None
    )

    messages = _prepare_messages_for_model(
        conv_messages,
        standard_tools or None,
        model_tool_choice,
        extra_instr or None,
    )
    try:
        model = _resolve_model_name(GeminiClientPool(), request.model)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    response_id = f"resp_{uuid.uuid4().hex}"
    created_time = int(datetime.now(tz=UTC).timestamp())
    sent = await _send_request(
        resolved_model=model,
        history=conv_messages,
        prepared=messages,
        tools=standard_tools or None,
        tool_choice=model_tool_choice,
        instructions=extra_instr or None,
        tmp_dir=tmp_dir,
        stream=bool(request.stream),
    )

    resp_or_stream = sent.output
    if not isinstance(resp_or_stream, ModelOutput):  # which is what `stream` asked for
        return _create_responses_real_streaming_response(
            sent,
            response_id,
            created_time,
            request,
            base_url,
            structured_requirement,
            bool(image_tools),
            standard_tools,
        )

    try:
        thoughts, assistant_text, tool_calls = process_llm_output(
            resp_or_stream.thoughts,
            resp_or_stream.text,
            structured_requirement,
            standard_tools,
            request.tool_choice,
        )
    except (StructuredOutputValidationError, ToolCallValidationError) as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    downloads = _Downloads(base_url)
    downloads.add(resp_or_stream)
    img_calls: list[ImageGenerationCall] = []
    for markdown, image in await downloads.all():
        if image:
            img_calls.append(_image_generation_call(image))
        assistant_text += f"\n\n{markdown}"
    if choice_error := _tool_choice_failure(
        request.tool_choice,
        tool_calls,
        has_images=bool(img_calls),
        has_image_tool=bool(image_tools),
    ):
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=choice_error)

    p_tok, c_tok, t_tok, r_tok = calculate_usage(
        sent.prepared, assistant_text, tool_calls, thoughts
    )
    usage = ResponseUsage(
        input_tokens=p_tok,
        output_tokens=c_tok,
        total_tokens=t_tok,
        output_tokens_details={"reasoning_tokens": r_tok},
    )
    payload = _create_responses_standard_payload(
        response_id,
        created_time,
        tool_calls,
        img_calls,
        assistant_text if assistant_text or not tool_calls else None,
        usage,
        request,
        structured_requirement,
        thoughts,
    )
    await sent.persist(assistant_text, tool_calls)
    return payload
