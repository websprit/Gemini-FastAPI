"""Shared construction and validation of response items."""

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.models import (
    AppToolCall,
    FunctionTool,
    ImageGenerationCall,
    ResponseCreateRequest,
    ResponseCreateResponse,
    ResponseFormatTextJSONSchemaConfig,
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
    ResponseReasoningItem,
    ResponseTextConfig,
    ResponseUsage,
    StructuredOutputRequirement,
    SummaryTextContent,
    ToolChoiceTypes,
)
from app.server.media import ProcessedImageData
from app.utils.helper import (
    dump_model,
    extract_named_tool_choice,
)


def _echoed_tools(request: ResponseCreateRequest) -> dict[str, Any]:
    """The tools and tool choice of a request, as its response reports them back.

    An omitted `strict` is reported as `false`: only `strict: true` is enforced here.
    """
    choice = request.tool_choice
    return {
        "tools": [
            {**dump_model(tool), "strict": bool(tool.strict)}
            if isinstance(tool, FunctionTool)
            else dump_model(tool)
            for tool in request.tools or []
        ],
        "tool_choice": choice or "auto" if isinstance(choice, str | None) else dump_model(choice),
    }


def _create_responses_standard_payload(
    response_id: str,
    created_time: int,
    detected_tool_calls: list[AppToolCall] | None,
    image_call_items: list[ImageGenerationCall],
    message_text: str | None,
    usage: ResponseUsage,
    request: ResponseCreateRequest,
    structured_requirement: StructuredOutputRequirement | None = None,
    full_thoughts: str | None = None,
    message_id: str | None = None,
    reason_id: str | None = None,
) -> ResponseCreateResponse:
    """The completed response object: the JSON body, or a stream's `response.completed` event.

    Its items are the reasoning, the message (None for no message), the images and the function
    calls, in the order a stream adds them. A stream adds thoughts that arrive after its message
    began as a second reasoning item, right after the message.
    """
    message_id = message_id or f"msg_{uuid.uuid4().hex[:24]}"
    reason_id = reason_id or f"rs_{uuid.uuid4().hex[:24]}"
    now_ts = int(datetime.now(tz=UTC).timestamp())

    output_items: list[Any] = []
    if full_thoughts:
        output_items.append(
            ResponseReasoningItem(
                id=reason_id,
                status="completed",
                summary=[SummaryTextContent(text=full_thoughts)],
            )
        )

    if message_text is not None:
        output_items.append(
            ResponseOutputMessage(
                id=message_id,
                role="assistant",
                content=[ResponseOutputText(text=message_text)],
            )
        )
    output_items.extend(image_call_items)

    if detected_tool_calls:
        output_items.extend(
            [
                ResponseFunctionToolCall(
                    id=call.id,
                    call_id=call.id,
                    name=call.function.name,
                    arguments=call.function.arguments,
                )
                for call in detected_tool_calls
            ]
        )

    text_config = request.text.model_copy(deep=True) if request.text else ResponseTextConfig()
    if request.response_format and request.response_format.get("type") == "json_schema":
        legacy_config = request.response_format.get("json_schema") or {}
        text_config.format = ResponseFormatTextJSONSchemaConfig(
            name=legacy_config.get("name"),
            schema=legacy_config.get("schema"),
            description=legacy_config.get("description"),
        )

    # Report the enforcement applied, not the value the request carried: a client that reads
    # `strict: true` back may skip its own validation.
    if isinstance(text_config.format, ResponseFormatTextJSONSchemaConfig):
        text_config.format.strict = bool(structured_requirement and structured_requirement.strict)

    return ResponseCreateResponse(
        id=response_id,
        created_at=created_time,
        completed_at=now_ts,
        model=request.model,
        output=output_items,
        usage=usage,
        metadata=request.metadata or {},
        **_echoed_tools(request),
        text=text_config,
    )


def _tool_choice_failure(
    tool_choice: Any,
    tool_calls: list[AppToolCall],
    *,
    has_images: bool = False,
    has_image_tool: bool = False,
) -> str | None:
    """Describe how the model failed a forced tool_choice, or None if it honored it.

    Gemini Web has no constrained decoding, so a forced choice is only ever a prompt
    instruction; this is the check that the instruction actually took.

    An image only discharges `required` when an image-generation tool was declared, so that an
    image Gemini volunteers on its own cannot stand in for the function call that was forced.
    """
    if tool_choice == "required" and not tool_calls and not (has_images and has_image_tool):
        return "The model did not return a required tool result"
    if (target_name := extract_named_tool_choice(tool_choice)) and all(
        call.function.name != target_name for call in tool_calls
    ):
        return f"The model did not call the required function {target_name!r}"
    if isinstance(tool_choice, ToolChoiceTypes) and not has_images:
        return "The model did not return a required image generation result"
    return None


def _image_generation_call(data: ProcessedImageData) -> ImageGenerationCall:
    """A downloaded image as a Responses output item."""
    b64, width, height, name, _ = data
    return ImageGenerationCall(
        id=Path(name).stem,
        result=b64,
        output_format=Path(name).suffix.lstrip("."),
        size=f"{width}x{height}" if width and height else None,
    )
