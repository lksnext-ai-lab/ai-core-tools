import base64
import hashlib
import io
import mimetypes
import re
import time
import uuid
import json
from fastapi import APIRouter, Depends, HTTPException, Request, Response, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from typing import List, Annotated
from urllib.parse import urlparse

from db.database import get_db
from models.app import App
from routers.controls.rate_limit import apply_agent_rate_limit
from services.agent_execution_service import AgentExecutionService
from services.agent_streaming_service import AgentStreamingService
from models.hitl_approval import ApprovalChannel
from tools.stream_guard import guard_agent_stream
from services.agent_service import AgentService
from services.file_management_service import FileManagementService
from utils.logger import get_logger
from utils import ssrf_guard
from utils.ssrf_guard import FetchError, FetchTooLargeError, FetchUnresolvableError, SsrfBlockedError, fetch_bytes

from .auth import get_openai_api_key_auth, validate_api_key_for_app, create_api_key_user_context
from .schemas_openai import (
    OpenAIChatCompletionRequest,
    OpenAIChatCompletionResponse,
    OpenAIModelListResponse,
    OpenAIModel,
    OpenAIChoice,
    OpenAIChoiceMessage,
    OpenAITokenUsage
)

logger = get_logger(__name__)
openai_router = APIRouter()

_FILE_LINK = re.compile(r"!?\[(?:📎 )?([^\]]*)\]\(file://([^)]*)\)")


def _compute_system_fingerprint(agent_id: int, service_id) -> str:
    """Return a deterministic fingerprint string based on agent + AI service IDs."""
    raw = f"{agent_id}:{service_id or ''}"
    digest = hashlib.sha256(raw.encode()).hexdigest()
    return f"mtn-{digest[:12]}"


def _response_format_instruction(response_format: dict | None) -> str | None:
    """Return a system-level instruction string implied by response_format, or None."""
    if not response_format:
        return None
    fmt_type = response_format.get("type", "text")
    if fmt_type == "text":
        return None
    if fmt_type == "json_object":
        return (
            "You must respond with valid, parseable JSON only. "
            "Do not include any text, markdown, or explanation outside the JSON object."
        )
    if fmt_type == "json_schema":
        schema = response_format.get("json_schema", {})
        schema_str = json.dumps(schema, ensure_ascii=False)
        return (
            f"You must respond with valid JSON that strictly conforms to the following schema:\n"
            f"{schema_str}\n"
            "Do not include any text, markdown, or explanation outside the JSON object."
        )
    return None

# Maximum bytes we will ever buffer from a remote image URL, regardless of
# what the app's max_file_size_mb is configured to.  This acts as an absolute
# hard ceiling so a misconfigured or unlimited app cannot be abused for a
# large-download amplification attack.
_MAX_IMAGE_DOWNLOAD_BYTES = 20 * 1024 * 1024  # 20 MB


def _sanitized_url_for_log(url: str) -> str:
    """Return only the scheme and host of *url*, for safe logging.

    Drops userinfo, port, path, query and fragment, any of which could carry
    sensitive data (e.g. a pre-signed query string) that must not be logged.
    """
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.hostname}" if parsed.hostname else "<invalid-url>"


def _validate_image_url(url: str) -> None:
    """Raise HTTPException(400) for a structurally invalid image URL.

    This is a fast, non-resolving pre-check only: scheme and hostname
    presence (``ssrf_guard.check_scheme_and_host`` never performs DNS
    resolution, so it's safe to call inline here, outside any deadline). It
    does **not** check whether the host resolves to a blocked address — that
    requires a resolver call, which must happen inside ``fetch_bytes``'s
    single timeout budget, not here. The actual download in
    ``chat_completions`` goes through ``utils.ssrf_guard.fetch_bytes``, which
    resolves, validates and pins every connection (including every redirect
    hop) at fetch time; its ``SsrfBlockedError``/``FetchUnresolvableError``
    are mapped to the equivalent 400 responses at the call site below.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(
            status_code=400,
            detail=f"Image URL scheme '{parsed.scheme}' is not allowed. Only http/https URLs are accepted.",
        )

    hostname = parsed.hostname
    if not hostname:
        raise HTTPException(status_code=400, detail="Image URL has no hostname.")

    result = ssrf_guard.check_scheme_and_host(url, allowed_schemes=("http", "https"))
    if result is not None:
        raise HTTPException(status_code=400, detail=result.message)

def get_app_by_identifier(db: Session, app_identifier: str) -> App:
    if app_identifier.isdigit():
        app = db.query(App).filter(App.app_id == int(app_identifier)).first()
    else:
        app = db.query(App).filter(App.slug == app_identifier).first()
    
    if not app:
        raise HTTPException(status_code=404, detail="App not found")
    if not app.enable_openai_api:
        raise HTTPException(status_code=403, detail="OpenAI API exposure is disabled for this App")
    return app

@openai_router.get(
    "/models", 
    response_model=OpenAIModelListResponse,
    tags=["OpenAI Compatible API"],
    summary="List available models",
    description="Lists the currently available memoryless agents that can be used with the OpenAI-compatible chat completions endpoint."
)
async def list_models(
    app_id: str,
    api_key: Annotated[str, Depends(get_openai_api_key_auth)],
    db: Annotated[Session, Depends(get_db)]
):
    app = get_app_by_identifier(db, app_id)
    validate_api_key_for_app(app.app_id, api_key, db)
    
    # We only return memoryless agents
    agent_service = AgentService()
    agents = agent_service.get_agents(db, app.app_id)
    
    models = []
    for agent in agents:
        if not agent.has_memory:
            models.append(OpenAIModel(
                id=str(agent.agent_id),
                created=int(agent.create_date.timestamp()) if hasattr(agent, 'create_date') and agent.create_date else int(time.time()),
                owned_by=app.name
            ))
            
    return OpenAIModelListResponse(data=models)

@openai_router.post(
    "/chat/completions",
    tags=["OpenAI Compatible API"],
    summary="Create chat completion",
    description="Creates a model response for the given chat conversation. Supports streaming with `stream=True`. Only works with memoryless agents.",
    responses={
        200: {
            "description": "Successful chat completion response. Returns standard JSON schema if stream is false, or an SSE event stream if stream is true.",
            "model": OpenAIChatCompletionResponse,
            "content": {
                "text/event-stream": {"schema": {"type": "string"}}
            }
        },
        409: {"description": "A service used by this agent was retired"},
    }
)
async def chat_completions(
    app_id: str,
    request: OpenAIChatCompletionRequest,
    api_key: Annotated[str, Depends(get_openai_api_key_auth)],
    db: Annotated[Session, Depends(get_db)],
    response: Response,
):
    app = get_app_by_identifier(db, app_id)
    validate_api_key_for_app(app.app_id, api_key, db)

    # Explicitly reject unsupported OpenAI knobs that would otherwise be silently ignored.
    unsupported_params: List[str] = []
    if getattr(request, "temperature", None) is not None:
        unsupported_params.append("temperature")
    if getattr(request, "max_tokens", None) is not None:
        unsupported_params.append("max_tokens")
    if unsupported_params:
        raise HTTPException(
            status_code=400,
            detail=(
                "Unsupported parameter(s) for this endpoint: "
                + ", ".join(unsupported_params)
                + ". This OpenAI-compatible endpoint currently uses the agent's "
                "configured settings for these values."
            ),
        )
    
    try:
        agent_id = int(request.model)
    except ValueError:
        raise HTTPException(status_code=400, detail="Model must be the agent ID")
        
    agent_service = AgentService()
    agent = agent_service.get_agent(db, agent_id)
    
    if not agent or agent.app_id != app.app_id:
        raise HTTPException(status_code=404, detail="Agent not found")
        
    if agent.has_memory:
        raise HTTPException(
            status_code=400, 
            detail="Agent has memory enabled. OpenAI API only supports memoryless agents."
        )

    system_fingerprint = _compute_system_fingerprint(
        agent_id, getattr(agent, "service_id", None)
    )

    # If the agent enforces structured JSON output via an output parser, reflect this
    # in the API response so callers know the content is a JSON string.
    inferred_response_format: dict | None = None
    if getattr(agent, "output_parser_id", None):
        inferred_response_format = {"type": "json_object"}

    user_context = create_api_key_user_context(app.app_id, api_key)
    
    if not request.messages:
        raise HTTPException(status_code=400, detail="Messages array cannot be empty")

    apply_agent_rate_limit(app, agent_id, response.headers)
        
    # Process multipart messages and accumulate file references
    formatted_message = ""
    file_references = []
    file_service = FileManagementService()

    # First, filter out system messages
    non_system_messages = [msg for msg in request.messages if msg.role != "system"]
    
    history_texts = []
    latest_message_text = ""
    latest_role = "user"
    
    for i, msg in enumerate(non_system_messages):
        is_last = (i == len(non_system_messages) - 1)
        if is_last:
            latest_role = msg.role
            
        msg_text = ""
        if isinstance(msg.content, str):
            msg_text = msg.content
        elif isinstance(msg.content, list):
            part_texts = []
            max_image_size_mb: int = getattr(app, 'max_file_size_mb', 0) or 0
            for part in msg.content:
                if part.type == "text":
                    part_texts.append(part.text)
                elif part.type == "image_url":
                    url = part.image_url.url
                    img_data = None
                    ext = ".jpg"

                    if url.startswith("data:image/"):
                        try:
                            header, base64_data = url.split(",", 1)
                            mime_type = header.split(";")[0].replace("data:", "")
                            ext = mimetypes.guess_extension(mime_type) or ".jpg"
                            img_data = base64.b64decode(base64_data)
                        except Exception as e:
                            logger.error(f"Failed to parse base64 image: {e}")
                            continue
                    elif url.startswith("http"):
                        byte_cap = (
                            max_image_size_mb * 1024 * 1024
                            if max_image_size_mb > 0
                            else _MAX_IMAGE_DOWNLOAD_BYTES
                        )
                        try:
                            _validate_image_url(url)
                            fetched = await fetch_bytes(url, max_bytes=byte_cap, timeout_s=10.0)
                            content_type = fetched.media_type or "image/jpeg"
                            ext = mimetypes.guess_extension(content_type) or ".jpg"
                            img_data = fetched.content
                        except HTTPException:
                            raise
                        except FetchUnresolvableError as e:
                            logger.error(f"Could not resolve image URL host {_sanitized_url_for_log(url)}: {e}")
                            raise HTTPException(
                                status_code=400,
                                detail=f"Image URL hostname could not be resolved: {e}",
                            )
                        except SsrfBlockedError as e:
                            logger.error(f"Refused to download image URL {_sanitized_url_for_log(url)}: {e}")
                            raise HTTPException(
                                status_code=400,
                                detail="Image URL resolves to a private or reserved IP address and is not allowed.",
                            )
                        except FetchTooLargeError:
                            raise HTTPException(
                                status_code=413,
                                detail=(
                                    f"Remote image exceeds the maximum allowed size "
                                    f"({byte_cap // (1024 * 1024)}MB)."
                                ),
                            )
                        except FetchError as e:
                            logger.error(f"Failed to download image URL {_sanitized_url_for_log(url)}: {e}")
                            continue

                    if img_data:
                        if max_image_size_mb > 0:
                            img_size_mb = len(img_data) / (1024 * 1024)
                            if img_size_mb > max_image_size_mb:
                                raise HTTPException(
                                    status_code=413,
                                    detail=(
                                        f"Image size ({img_size_mb:.2f}MB) exceeds the maximum "
                                        f"allowed ({max_image_size_mb}MB) for this app."
                                    ),
                                )
                        try:
                            # The bytes are already in memory; wrap them without a temp file.
                            temp_f = io.BytesIO(img_data)
                            upload_file = UploadFile(file=temp_f, filename=f"image_{uuid.uuid4().hex[:8]}{ext}")
                            file_ref = await file_service.upload_file(
                                file=upload_file,
                                agent_id=agent_id,
                                user_context=user_context
                            )
                            file_references.append(file_ref)
                        except Exception as e:
                            logger.error(f"Failed to process image payload: {e}")

                elif part.type == "input_audio":
                    audio_format = part.input_audio.format  # "wav" or "mp3"
                    try:
                        audio_bytes = base64.b64decode(part.input_audio.data)
                        # The bytes are already in memory; wrap them without a temp file.
                        temp_f = io.BytesIO(audio_bytes)
                        upload_file = UploadFile(
                            file=temp_f,
                            filename=f"audio_{uuid.uuid4().hex[:8]}.{audio_format}",
                        )
                        file_ref = await file_service.upload_file(
                            file=upload_file,
                            agent_id=agent_id,
                            user_context=user_context,
                        )
                        file_references.append(file_ref)
                    except Exception as e:
                        logger.error(f"Failed to process audio payload: {e}")

                elif part.type == "file":
                    file_obj = part.file
                    if file_obj.file_id:
                        # Reference an already-uploaded file by its ID
                        existing_ref = await file_service.get_file_reference(file_obj.file_id)
                        if existing_ref:
                            file_references.append(existing_ref)
                        else:
                            logger.warning(f"file_id '{file_obj.file_id}' not found in file service")
                    elif file_obj.file_data:
                        filename = file_obj.filename or f"file_{uuid.uuid4().hex[:8]}.bin"
                        try:
                            raw_bytes = base64.b64decode(file_obj.file_data)
                            # The bytes are already in memory; wrap them without a temp file.
                            temp_f = io.BytesIO(raw_bytes)
                            upload_file = UploadFile(file=temp_f, filename=filename)
                            file_ref = await file_service.upload_file(
                                file=upload_file,
                                agent_id=agent_id,
                                user_context=user_context,
                            )
                            file_references.append(file_ref)
                        except Exception as e:
                            logger.error(f"Failed to process file payload: {e}")

            msg_text = " ".join(part_texts)
            
        if is_last:
            latest_message_text = msg_text
        else:
            history_texts.append(f"{msg.role}: {msg_text}")
            
    # Every file here came with this request: this service instance knows no others.
    for file_ref in file_references:
        file_ref.uploaded_this_turn = True

    # Now construct the structured formatting
    formatted_message = ""
    if history_texts:
        formatted_message += "--- Conversation History ---\n"
        formatted_message += "\n\n".join(history_texts)
        formatted_message += "\n--- End of History ---\n\n"
        
    formatted_message += f"[Latest Input]\n{latest_role}: {latest_message_text}"

    # FR-8: response_format injection
    rf_instruction = _response_format_instruction(request.response_format)
    if rf_instruction:
        formatted_message = f"[System Instruction]\n{rf_instruction}\n\n" + formatted_message

    if request.stream:
        streaming_service = AgentStreamingService(db)
        generator = guard_agent_stream(streaming_service.stream_agent_chat(
            agent_id=agent_id,
            message=formatted_message,
            file_references=file_references,
            search_params=None,
            user_context=user_context,
            conversation_id=None,
            db=db,
            channel=ApprovalChannel.OPENAI_COMPAT,
        ))
        
        async def openai_sse_generator():
            completion_id = f"chatcmpl-{uuid.uuid4()}"
            yield f"data: {json.dumps({'id': completion_id, 'object': 'chat.completion.chunk', 'created': int(time.time()), 'model': str(agent_id), 'system_fingerprint': system_fingerprint, 'choices': [{'index': 0, 'delta': {'role': 'assistant'}, 'finish_reason': None}]})}\n\n"

            async for event in generator:
                try:
                    if event.startswith("data: "):
                        data_str = event[6:].strip()
                        event_data = json.loads(data_str)
                        if event_data.get("type") == "token":
                            chunk = {
                                "id": completion_id,
                                "object": "chat.completion.chunk",
                                "created": int(time.time()),
                                "model": str(agent_id),
                                "system_fingerprint": system_fingerprint,
                                "choices": [{"index": 0, "delta": {"content": event_data.get("data", {}).get("content", "")}, "finish_reason": None}]
                            }
                            yield f"data: {json.dumps(chunk)}\n\n"
                        elif event_data.get("type") == "error":
                            chunk = {
                                "id": completion_id,
                                "object": "chat.completion.chunk",
                                "created": int(time.time()),
                                "model": str(agent_id),
                                "system_fingerprint": system_fingerprint,
                                "choices": [{"index": 0, "delta": {"content": f"\\n\\n[Error: {event_data.get('data', {}).get('message', 'unknown error')}]"}, "finish_reason": "stop"}]
                            }
                            yield f"data: {json.dumps(chunk)}\n\n"
                        elif event_data.get("type") == "done":
                            chunk = {
                                "id": completion_id,
                                "object": "chat.completion.chunk",
                                "created": int(time.time()),
                                "model": str(agent_id),
                                "system_fingerprint": system_fingerprint,
                                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]
                            }
                            yield f"data: {json.dumps(chunk)}\n\n"
                except Exception as e:
                    logger.warning(
                        "Skipping unparseable SSE event: %s — raw event: %.200r",
                        e,
                        event,
                    )

            yield "data: [DONE]\n\n"

        async def _stream_with_cleanup():
            try:
                async for chunk in openai_sse_generator():
                    yield chunk
            finally:
                # Release request session; get_db teardown is too late for streaming.
                db.close()
                await file_service.cleanup_ephemeral_refs(file_references)

        return StreamingResponse(
            _stream_with_cleanup(),
            media_type="text/event-stream",
            headers=response.headers,
        )
        
    else:
        execution_service = AgentExecutionService()
        try:
            result = await execution_service.execute_agent_chat_with_file_refs(
                agent_id=agent_id,
                message=formatted_message,
                file_references=file_references,
                search_params=None,
                user_context=user_context,
                conversation_id=None,
                db=db,
                channel=ApprovalChannel.OPENAI_COMPAT,
            )
        finally:
            await file_service.cleanup_ephemeral_refs(file_references)

        response_text = result.get("response", "")
        if isinstance(response_text, dict):
            # Structured output from output_parser: must be valid JSON, not Python repr
            response_text = json.dumps(response_text, ensure_ascii=False)
        elif isinstance(response_text, list):
            # Complex response, extract text
            text_parts = []
            for item in response_text:
                if isinstance(item, dict) and item.get("type") == "text":
                    text_parts.append(item.get("text", ""))
            response_text = " ".join(text_parts)
        elif not isinstance(response_text, str):
            response_text = str(response_text)
        # Files the turn produced are linked by internal ids, which mean nothing to these clients: keep the name.
        made = {f["file_id"] for f in result.get("files_data") or []}
        response_text = _FILE_LINK.sub(lambda link: link[1] if link[2] in made else link[0], response_text)
            
        usage_data = result.get("metadata", {}).get("usage", {})
        prompt_tokens = usage_data.get("prompt_tokens", 0) if isinstance(usage_data, dict) else 0
        completion_tokens = usage_data.get("completion_tokens", 0) if isinstance(usage_data, dict) else 0
        
        return OpenAIChatCompletionResponse(
            id=f"chatcmpl-{uuid.uuid4()}",
            created=int(time.time()),
            model=str(agent_id),
            system_fingerprint=system_fingerprint,
            response_format=inferred_response_format,
            choices=[
                OpenAIChoice(
                    index=0,
                    message=OpenAIChoiceMessage(
                        role="assistant",
                        content=response_text
                    ),
                    finish_reason="stop"
                )
            ],
            usage=OpenAITokenUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens
            )
        )
