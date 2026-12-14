"""Shared delta filtering and OpenAI SSE serialization."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

import orjson
from fastapi.responses import StreamingResponse
from gemini_webapi import ModelOutput
from loguru import logger

from app.models import (
    CompletionUsage,
    FunctionTool,
    ResponseCreateRequest,
    ResponseOutputMessage,
    ResponseOutputText,
    ResponseReasoningItem,
    ResponseUsage,
    StructuredOutputRequirement,
    SummaryTextContent,
)
from app.server.media import _Downloads
from app.utils.helper import (
    STREAM_FLUSH_TAIL_RE,
    STREAM_MASTER_RE,
    STREAM_TAIL_RE,
    StructuredOutputValidationError,
    ToolCallValidationError,
    calculate_usage,
    dump_model,
    process_llm_output,
    strip_system_hints,
)

from .output import (
    _create_responses_standard_payload,
    _echoed_tools,
    _image_generation_call,
    _tool_choice_failure,
)

if TYPE_CHECKING:
    from .chat import _Sent


class StreamingOutputFilter:
    """
    Filter to suppress technical protocol markers, tool calls, and system hints from the stream.
    Uses a stack-based state machine to handle nested fragmented markers.
    """

    def __init__(self):
        self.buffer = ""
        self.stack = ["NORMAL"]
        self.current_role = ""

    @property
    def state(self):
        return self.stack[-1]

    def _is_outputting(self) -> bool:
        """True in plain text and inside a non-tool ChatML block; False inside a protocol block
        or an echoed hint, and in the whitespace right after one."""
        if self.state == "POST_BLOCK":
            return False
        return self.state == "NORMAL" or (self.state == "IN_BLOCK" and self.current_role != "tool")

    def process(self, chunk: str) -> str:
        self.buffer += chunk
        output = []

        while self.buffer:
            if self.state == "IN_TAG_HEADER":
                nl_idx = self.buffer.find("\n")
                if nl_idx == -1:
                    break

                self.current_role = self.buffer[:nl_idx].strip().lower()
                self.buffer = self.buffer[nl_idx + 1 :]
                self.stack[-1] = "IN_BLOCK"
                continue
            if self.state == "POST_BLOCK":
                stripped = self.buffer.lstrip()
                if not stripped:
                    break
                self.buffer = stripped
                self.stack[-1] = "NORMAL"

            match = STREAM_MASTER_RE.search(self.buffer)
            if not match:
                if tail_match := STREAM_TAIL_RE.search(self.buffer):
                    yield_len = len(self.buffer) - len(tail_match.group(0))
                    if yield_len > 0:
                        if self._is_outputting():
                            output.append(self.buffer[:yield_len])
                        self.buffer = self.buffer[yield_len:]
                else:
                    if self._is_outputting():
                        output.append(self.buffer)
                    self.buffer = ""
                break

            start, end = match.span()
            matched_group = match.lastgroup
            pre_text = self.buffer[:start]

            if self._is_outputting():
                output.append(pre_text)

            if matched_group and matched_group.endswith("_START"):
                m_type = matched_group.split("_")[0]
                if m_type == "TAG":
                    self.stack.append("IN_TAG_HEADER")
                else:
                    self.stack.append(f"IN_{m_type}")
            elif matched_group in ("PROTOCOL_EXIT", "TAG_EXIT", "HINT_EXIT"):
                if len(self.stack) > 1:
                    self.stack.pop()
                else:
                    self.stack = ["NORMAL"]

                if self.state == "NORMAL" and matched_group in (
                    "PROTOCOL_EXIT",
                    "HINT_EXIT",
                ):
                    self.stack[-1] = "POST_BLOCK"

                if self.state in ("NORMAL", "POST_BLOCK"):
                    self.current_role = ""

            self.buffer = self.buffer[end:]

        return "".join(output)

    def flush(self) -> str:
        """Release remaining buffer content and perform final cleanup at stream end."""
        if not self._is_outputting():
            return ""
        res = self.buffer
        if tail_match := STREAM_FLUSH_TAIL_RE.search(res):
            res = res[: -len(tail_match.group(0))]
        return strip_system_hints(res)


def _unsent_tail(final: str | None, sent: str) -> str:
    """What the final chunk carries beyond the deltas added up so far.

    The rest is sent on, so that what gets validated and stored is what the client received.
    "" when there is nothing more, or when the final text does not continue what was sent.
    """
    if final and len(final) > len(sent) and final.startswith(sent):
        return final[len(sent) :]
    return ""


@dataclass
class _Streamed:
    """The text and thoughts a stream has added up, hidden parts included."""

    text: str = ""
    thoughts: str = ""


async def _visible_deltas(
    generator: AsyncGenerator[ModelOutput],
    streamed: _Streamed,
    downloads: _Downloads,
    forward_text: bool,
) -> AsyncGenerator[tuple[bool, str]]:
    """The deltas a stream shows, as (is_thought, delta), adding up everything in `streamed` and
    starting the downloads each chunk mentions.

    Text goes through the stream filter, and is only added up when `forward_text` is False. The
    final chunk's own text and thoughts are then reconciled with the deltas, and what the filter
    held back is released.
    """
    suppressor = StreamingOutputFilter()
    last: ModelOutput | None = None
    async for chunk in generator:
        last = chunk
        downloads.add(chunk)
        if delta := chunk.thoughts_delta:
            streamed.thoughts += delta
            yield True, delta
        if delta := chunk.text_delta:
            streamed.text += delta
            if forward_text and (visible := suppressor.process(delta)):
                yield False, visible
    if last is not None:
        if tail := _unsent_tail(last.thoughts, streamed.thoughts):
            streamed.thoughts += tail
            yield True, tail
        if tail := _unsent_tail(last.text, streamed.text):
            streamed.text += tail
            if forward_text and (visible := suppressor.process(tail)):
                yield False, visible
    if forward_text and (held_back := suppressor.flush()):
        yield False, held_back


def _sse_error(
    message: str, error_type: str, param: str | None = None, code: str | None = None
) -> str:
    """Render a Chat Completions SSE error frame followed by the stream terminator.

    The status line is already committed by the time these fire, so the terminator is the only
    way left to tell a client the stream ended on purpose rather than being cut off.
    """
    payload = {"error": {"message": message, "type": error_type, "param": param, "code": code}}
    return f"data: {orjson.dumps(payload).decode('utf-8')}\n\ndata: [DONE]\n\n"


def _create_real_streaming_response(
    sent: _Sent,
    completion_id: str,
    created_time: int,
    model_name: str,
    base_url: str,
    structured_requirement: StructuredOutputRequirement | None = None,
    tools: Sequence[Any] = (),
    tool_choice: Any = None,
) -> StreamingResponse:
    """The SSE stream of a Chat Completions reply; the conversation is stored once it completes."""

    async def generate_stream():
        streamed = _Streamed()
        downloads = _Downloads(base_url)

        def make_chunk(delta: dict, finish_reason: str | None = None, **fields: Any) -> str:
            data = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created_time,
                "model": model_name,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
                **fields,
            }
            return f"data: {orjson.dumps(data).decode('utf-8')}\n\n"

        try:
            yield make_chunk({"role": "assistant", "content": ""})
            try:
                async for is_thought, delta in _visible_deltas(
                    cast(AsyncGenerator[ModelOutput], sent.output),
                    streamed,
                    downloads,
                    not structured_requirement,
                ):
                    yield make_chunk({"reasoning_content" if is_thought else "content": delta})
            except Exception as e:
                logger.error(f"Error during streaming: {type(e).__name__}")
                yield _sse_error("Streaming error occurred.", "server_error")
                return

            try:
                _, visible_output, detected_tool_calls = process_llm_output(
                    streamed.thoughts, streamed.text, structured_requirement, tools, tool_choice
                )
            except StructuredOutputValidationError as exc:
                yield _sse_error(
                    str(exc), "invalid_model_output", "response_format", "schema_validation_failed"
                )
                return
            except ToolCallValidationError as exc:
                yield _sse_error(str(exc), "invalid_model_output", "tools", "invalid_tool_call")
                return
            if choice_error := _tool_choice_failure(tool_choice, detected_tool_calls):
                yield _sse_error(
                    choice_error, "invalid_model_output", "tool_choice", "required_tool_missing"
                )
                return
            if structured_requirement and visible_output:
                yield make_chunk({"content": visible_output})

            storage_output = visible_output  # plus the links to generated files, sent next
            async for shown in downloads.as_completed():
                if shown is None:
                    yield ": ping\n\n"
                    continue
                storage_output += f"\n\n{shown[0]}"
                yield make_chunk({"content": f"\n\n{shown[0]}"})

            for idx, call in enumerate(detected_tool_calls):
                function = {"name": call.function.name, "arguments": call.function.arguments}
                yield make_chunk(
                    {
                        "tool_calls": [
                            {"index": idx, "id": call.id, "type": "function", "function": function}
                        ]
                    }
                )

            p_tok, c_tok, t_tok, r_tok = calculate_usage(
                sent.prepared, storage_output, detected_tool_calls, streamed.thoughts
            )
            usage = CompletionUsage(
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                total_tokens=t_tok,
                completion_tokens_details={"reasoning_tokens": r_tok},
            )
            await sent.persist(storage_output, detected_tool_calls)
            yield make_chunk(
                {}, "tool_calls" if detected_tool_calls else "stop", usage=dump_model(usage)
            )
            yield "data: [DONE]\n\n"
        finally:
            await downloads.cancel()

    return StreamingResponse(generate_stream(), media_type="text/event-stream")


def _create_responses_real_streaming_response(
    sent: _Sent,
    response_id: str,
    created_time: int,
    request: ResponseCreateRequest,
    base_url: str,
    structured_requirement: StructuredOutputRequirement | None = None,
    has_image_tool: bool = False,
    tools: Sequence[FunctionTool] = (),
) -> StreamingResponse:
    """The event stream of a Responses reply; the conversation is stored once it completes."""
    base_event = {
        "id": response_id,
        "object": "response",
        "created_at": created_time,
        "model": request.model,
    }

    async def generate_stream():
        seq = 0

        def make_event(etype: str, fields: dict) -> str:
            nonlocal seq
            data = {**base_event, "type": etype, **fields, "sequence_number": seq}
            seq += 1
            return f"event: {etype}\ndata: {orjson.dumps(data).decode()}\n\n"

        downloads = _Downloads(base_url)

        try:
            yield make_event(
                "response.created",
                {
                    "response": {
                        **base_event,
                        "status": "in_progress",
                        "metadata": request.metadata or {},
                        "input": None,
                        **_echoed_tools(request),
                        "output": [],
                        "usage": None,
                    },
                },
            )
            yield make_event(
                "response.in_progress",
                {
                    "response": {
                        **base_event,
                        "status": "in_progress",
                        "metadata": request.metadata or {},
                        "output": [],
                    },
                },
            )

            streamed = _Streamed()
            thought_item_id = f"rs_{uuid.uuid4().hex[:24]}"
            message_item_id = f"msg_{uuid.uuid4().hex[:24]}"

            thought_open, message_open = False, False
            next_output_index = 0
            thought_index = 0
            message_index = 0
            late_thoughts = ""  # arrived after the message began

            def open_thought() -> list[str]:
                """Events that start the reasoning item, unless one is open."""
                nonlocal thought_open, thought_index, next_output_index
                if thought_open:
                    return []
                thought_open = True
                thought_index = next_output_index
                next_output_index += 1
                return [
                    make_event(
                        "response.output_item.added",
                        {
                            "output_index": thought_index,
                            "item": dump_model(
                                ResponseReasoningItem(
                                    id=thought_item_id,
                                    status="in_progress",
                                    summary=[],
                                )
                            ),
                        },
                    ),
                    make_event(
                        "response.reasoning_summary_part.added",
                        {
                            "item_id": thought_item_id,
                            "output_index": thought_index,
                            "summary_index": 0,
                            "part": dump_model(SummaryTextContent(text="")),
                        },
                    ),
                ]

            def thought_delta(delta: str) -> str:
                return make_event(
                    "response.reasoning_summary_text.delta",
                    {
                        "item_id": thought_item_id,
                        "output_index": thought_index,
                        "summary_index": 0,
                        "delta": delta,
                    },
                )

            def close_thought(text: str) -> list[str]:
                """Events that finish the reasoning item, if one is open, with its whole text."""
                nonlocal thought_open
                if not thought_open:
                    return []
                thought_open = False
                return [
                    make_event(
                        "response.reasoning_summary_text.done",
                        {
                            "item_id": thought_item_id,
                            "output_index": thought_index,
                            "summary_index": 0,
                            "text": text,
                        },
                    ),
                    make_event(
                        "response.reasoning_summary_part.done",
                        {
                            "item_id": thought_item_id,
                            "output_index": thought_index,
                            "summary_index": 0,
                            "part": dump_model(SummaryTextContent(text=text)),
                        },
                    ),
                    make_event(
                        "response.output_item.done",
                        {
                            "output_index": thought_index,
                            "item": dump_model(
                                ResponseReasoningItem(
                                    id=thought_item_id,
                                    status="completed",
                                    summary=[SummaryTextContent(text=text)],
                                )
                            ),
                        },
                    ),
                ]

            def open_message() -> list[str]:
                """Events that start the assistant message, unless it is open."""
                nonlocal message_open, message_index, next_output_index
                if message_open:
                    return []
                message_open = True
                message_index = next_output_index
                next_output_index += 1
                return [
                    make_event(
                        "response.output_item.added",
                        {
                            "output_index": message_index,
                            "item": dump_model(
                                ResponseOutputMessage(
                                    id=message_item_id,
                                    status="in_progress",
                                    role="assistant",
                                    content=[],
                                )
                            ),
                        },
                    ),
                    make_event(
                        "response.content_part.added",
                        {
                            "item_id": message_item_id,
                            "output_index": message_index,
                            "content_index": 0,
                            "part": dump_model(ResponseOutputText(text="")),
                        },
                    ),
                ]

            def text_delta(delta: str) -> str:
                return make_event(
                    "response.output_text.delta",
                    {
                        "item_id": message_item_id,
                        "output_index": message_index,
                        "content_index": 0,
                        "delta": delta,
                        "logprobs": [],
                    },
                )

            try:
                async for is_thought, delta in _visible_deltas(
                    cast(AsyncGenerator[ModelOutput], sent.output),
                    streamed,
                    downloads,
                    not structured_requirement,
                ):
                    if is_thought and message_open:
                        # The reasoning item is finished; these follow the message in one of
                        # their own, so that each item ends before the next begins.
                        late_thoughts += delta
                        continue
                    # Whitespace before a tool call must not open a message; the final text is
                    # stripped anyway.
                    if not (is_thought or message_open) and not (delta := delta.lstrip()):
                        continue
                    for event in (
                        open_thought()
                        if is_thought
                        else [*close_thought(streamed.thoughts), *open_message()]
                    ):
                        yield event
                    yield thought_delta(delta) if is_thought else text_delta(delta)
            except Exception as e:
                logger.error(f"Error during streaming: {type(e).__name__}")
                yield make_event(
                    "error",
                    {
                        "error": {"message": "Streaming error occurred."},
                    },
                )
                return

            for event in close_thought(streamed.thoughts):
                yield event

            try:
                _, assistant_text, detected_tool_calls = process_llm_output(
                    streamed.thoughts,
                    streamed.text,
                    structured_requirement,
                    tools,
                    request.tool_choice,
                )
            except StructuredOutputValidationError as exc:
                yield make_event(
                    "error",
                    {
                        "error": {
                            "message": str(exc),
                            "type": "invalid_model_output",
                            "param": "text.format",
                            "code": "schema_validation_failed",
                        },
                    },
                )
                return
            except ToolCallValidationError as exc:
                yield make_event(
                    "error",
                    {
                        "error": {
                            "message": str(exc),
                            "type": "invalid_model_output",
                            "param": "tools",
                            "code": "invalid_tool_call",
                        },
                    },
                )
                return

            if structured_requirement and assistant_text:
                for event in open_message():
                    yield event
                yield text_delta(assistant_text)

            image_items = []
            async for shown in downloads.as_completed():
                if shown is None:
                    yield ": ping\n\n"
                    continue
                markdown, image = shown
                if image:
                    image_items.append(_image_generation_call(image))
                for event in open_message():
                    yield event
                yield text_delta(f"\n\n{markdown}")
                assistant_text += f"\n\n{markdown}"

            if choice_error := _tool_choice_failure(
                request.tool_choice,
                detected_tool_calls,
                has_images=bool(image_items),
                has_image_tool=has_image_tool,
            ):
                yield make_event(
                    "error",
                    {
                        "error": {
                            "message": choice_error,
                            "type": "invalid_model_output",
                            "param": "tool_choice",
                            "code": "required_tool_missing",
                        },
                    },
                )
                return
            if message_open or not detected_tool_calls:  # an empty reply is still a message
                for event in open_message():
                    yield event

            p_tok, c_tok, t_tok, r_tok = calculate_usage(
                sent.prepared, assistant_text, detected_tool_calls, streamed.thoughts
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
                detected_tool_calls,
                image_items,
                assistant_text if message_open else None,
                usage,
                request,
                structured_requirement,
                streamed.thoughts.removesuffix(late_thoughts),
                message_item_id,
                thought_item_id,
            )
            if message_open:
                message = payload.output[message_index]
                part = {
                    "item_id": message_item_id,
                    "output_index": message_index,
                    "content_index": 0,
                }
                yield make_event("response.output_text.done", {**part, "text": assistant_text})
                yield make_event(
                    "response.content_part.done",
                    {
                        **part,
                        "part": dump_model(ResponseOutputText(text=assistant_text)),
                    },
                )
                yield make_event(
                    "response.output_item.done",
                    {"output_index": message_index, "item": dump_model(message)},
                )
            if late_thoughts:
                thought_item_id = f"rs_{uuid.uuid4().hex[:24]}"
                for event in [
                    *open_thought(),
                    thought_delta(late_thoughts),
                    *close_thought(late_thoughts),
                ]:
                    yield event
                summary = [SummaryTextContent(text=late_thoughts)]
                payload.output.insert(
                    thought_index,
                    ResponseReasoningItem(id=thought_item_id, status="completed", summary=summary),
                )
            # The images and function calls, which follow the message, each opened and finished.
            for index, item in enumerate(payload.output[next_output_index:], next_output_index):
                for etype in ("response.output_item.added", "response.output_item.done"):
                    yield make_event(etype, {"output_index": index, "item": dump_model(item)})

            await sent.persist(assistant_text, detected_tool_calls)

            yield make_event(
                "response.completed",
                {
                    "response": dump_model(payload),
                },
            )

            yield "data: [DONE]\n\n"
        finally:
            await downloads.cancel()

    return StreamingResponse(generate_stream(), media_type="text/event-stream")
