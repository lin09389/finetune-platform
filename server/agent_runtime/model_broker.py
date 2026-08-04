"""Python-authoritative model stream bridge for the Pi runtime.

The broker is the only component on the Pi transport that resolves a model.
Pi supplies provider-neutral messages and an opaque ``model_ref``; the
persisted Agent session supplies the provider/model and model-adapter metadata.
Every response frame is journaled in the same SQLite UnitOfWork before it is
placed on the worker's bounded outbound queue.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import threading
import uuid
import weakref
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from agent_session.execution_context import RuntimeExecutionContext
from agent_session.model_adapter import get_chat_model
from agent_session.repository import AgentSessionRepository

from .contracts import ModelCompletion, ModelDeltaKind, ModelError, ModelRequest, ModelStreamDelta
from .protocol import (
    ModelCompletionFrame,
    ModelDeltaFrame,
    ModelErrorFrame,
    ModelSampleFrame,
    RuntimeFrame,
)
from .repository import (
    AgentRuntimeRepository,
    AgentRuntimeRepositoryError,
    RuntimeIdentityConflict,
    payload_digest,
)

SendFrame = Callable[[str, RuntimeFrame], Awaitable[object] | object]
ModelResolver = Callable[[RuntimeExecutionContext], Any]
_LOCAL_PATH = re.compile(
    r"(?:[A-Za-z]:[\\/]|\\\\|/(?:Users|home|var|tmp|etc|private|opt|mnt|workspace)(?:[\\/]|$))",
    re.IGNORECASE,
)
_URL = re.compile(r"\bhttps?://\S+", re.IGNORECASE)
_QUERY_ASSIGNMENT = re.compile(r"\?[^\s]+=")
_REQUEST_LOCKS: weakref.WeakValueDictionary[tuple[str, str], asyncio.Lock] = (
    weakref.WeakValueDictionary()
)
_REQUEST_LOCKS_GUARD = threading.Lock()


class ModelBrokerError(RuntimeError):
    """Base class for stable, non-secret broker errors."""

    code = "MODEL_BROKER_ERROR"
    retryable = False


class ModelBrokerConflict(ModelBrokerError):
    code = "MODEL_REQUEST_CONFLICT"


class ModelRequestAborted(ModelBrokerError):
    code = "MODEL_REQUEST_ABORTED"


class ModelProviderTimeout(ModelBrokerError):
    code = "MODEL_PROVIDER_TIMEOUT"
    retryable = True


class ModelProviderFailure(ModelBrokerError):
    code = "MODEL_PROVIDER_ERROR"


@dataclass
class _ToolState:
    tool_call_id: str
    index: int
    name: str = "tool"
    argument_text: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    started: bool = False
    ended: bool = False


@dataclass
class _RequestState:
    session_id: str
    loop: asyncio.AbstractEventLoop
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    active: bool = True
    response_sequence: int = 0


def _now() -> datetime:
    return datetime.now(UTC)


def _safe_message(message: str, *, fallback: str) -> str:
    """Return a bounded diagnostic without credentials or host paths."""

    text = str(message or "")
    lowered = text.lower()
    if any(marker in lowered for marker in ("api_key", "authorization", "bearer ", "sk-", "secret")):
        return fallback
    # Do not expose local absolute paths in a provider exception.
    if (
        len(text) > 240
        or _LOCAL_PATH.search(text)
        or _URL.search(text)
        or _QUERY_ASSIGNMENT.search(text)
    ):
        return fallback
    return text[:240] or fallback


def _as_mapping(value: object) -> Mapping[str, Any] | None:
    if isinstance(value, Mapping):
        return value
    dumped = getattr(value, "model_dump", None)
    if callable(dumped):
        result = dumped(mode="python")
        return result if isinstance(result, Mapping) else None
    return None


def _as_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _jsonable(value: object) -> object:
    dumped = getattr(value, "model_dump", None)
    if callable(dumped):
        try:
            return dumped(mode="json")
        except Exception:
            return {}
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(item) for item in value]
    return value


def _normalize_usage(value: object) -> dict[str, int] | None:
    mapping = _as_mapping(value)
    if mapping is None:
        return None
    details = _as_mapping(mapping.get("input_token_details")) or {}
    output_details = _as_mapping(mapping.get("output_token_details")) or {}

    def number(*names: str, default: int = 0) -> int:
        for name in names:
            candidate = mapping.get(name)
            if candidate is None:
                candidate = details.get(name)
            if candidate is None:
                candidate = output_details.get(name)
            if candidate is None:
                continue
            try:
                return max(0, int(candidate))
            except (TypeError, ValueError):
                continue
        return default

    usage = {
        "prompt_tokens": number("prompt_tokens", "input_tokens", "inputTokens"),
        "completion_tokens": number("completion_tokens", "output_tokens", "outputTokens"),
        "total_tokens": number("total_tokens", "totalTokens"),
        "cache_read_tokens": number(
            "cache_read_tokens", "cache_read_input_tokens", "cacheRead", "cache_read"
        ),
        "cache_write_tokens": number(
            "cache_write_tokens", "cache_creation_input_tokens", "cacheWrite", "cache_write"
        ),
        "reasoning_tokens": number("reasoning_tokens", "reasoning"),
    }
    if usage["total_tokens"] == 0:
        usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
    return usage


def _message_input(messages: list[Mapping[str, Any]]) -> object:
    """Convert protocol messages through LangChain's existing message adapter."""

    normalized_messages: list[dict[str, Any]] = []
    for message in messages:
        normalized = dict(message)
        if normalized.get("role") == "toolResult":
            normalized["role"] = "tool"
            if "toolCallId" in normalized and "tool_call_id" not in normalized:
                normalized["tool_call_id"] = normalized.pop("toolCallId")
            if "toolName" in normalized and "name" not in normalized:
                normalized["name"] = normalized.pop("toolName")
        normalized_messages.append(normalized)
    try:
        from langchain_core.messages import convert_to_messages

        return convert_to_messages(normalized_messages)
    except Exception:
        # Tests and provider-compatible doubles can consume the protocol shape
        # directly.  The production model adapter still receives the same
        # persisted message content when LangChain's converter is available.
        return normalized_messages


def _bind_model_tools(model: Any, tools: tuple[Mapping[str, Any], ...]) -> Any:
    if not tools:
        return model
    binder = getattr(model, "bind_tools", None)
    if not callable(binder):
        return model
    # This uses the same LangChain bind_tools path as the existing Build
    # runtime; it does not create a separate tool catalog or execute tools.
    return binder([dict(tool) for tool in tools])


def _chunk_usage(chunk: object) -> dict[str, int] | None:
    mapping = _as_mapping(chunk)
    value: object | None = None
    if mapping is not None:
        value = mapping.get("usage_metadata") or mapping.get("usage")
        if value is None:
            response = _as_mapping(mapping.get("response_metadata"))
            value = (response or {}).get("token_usage") or (response or {}).get("usage")
    else:
        value = getattr(chunk, "usage_metadata", None) or getattr(chunk, "usage", None)
        if value is None:
            response = getattr(chunk, "response_metadata", None)
            response_mapping = _as_mapping(response)
            value = (response_mapping or {}).get("token_usage") or (response_mapping or {}).get("usage")
    return _normalize_usage(value)


def _chunk_text(chunk: object) -> str:
    mapping = _as_mapping(chunk)
    value = mapping.get("content") if mapping is not None else getattr(chunk, "content", None)
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            item_mapping = _as_mapping(item)
            if item_mapping is not None and item_mapping.get("type") in {"text", "output_text"}:
                parts.append(_as_text(item_mapping.get("text")))
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts)
    return ""


def _chunk_tool_calls(chunk: object) -> list[Mapping[str, Any]]:
    mapping = _as_mapping(chunk)
    value = mapping.get("tool_call_chunks") if mapping is not None else getattr(chunk, "tool_call_chunks", None)
    if value is None:
        value = mapping.get("tool_calls") if mapping is not None else getattr(chunk, "tool_calls", None)
    if value is None:
        content = mapping.get("content") if mapping is not None else getattr(chunk, "content", None)
        if isinstance(content, list):
            value = [
                {**dict(item), "index": index}
                for index, item in enumerate(content)
                if isinstance(item, Mapping) and item.get("type") in {"tool_use", "tool_call"}
            ]
    if not isinstance(value, list | tuple):
        return []
    result: list[Mapping[str, Any]] = []
    for item in value:
        item_mapping = _as_mapping(item)
        if item_mapping is not None:
            result.append(item_mapping)
    return result


def _tool_fragment(item: Mapping[str, Any]) -> tuple[str, str, int]:
    raw_index = item.get("index", item.get("contentIndex", 0))
    try:
        index = max(0, int(raw_index))
    except (TypeError, ValueError):
        index = 0
    function = _as_mapping(item.get("function")) or {}
    tool_id = _as_text(item.get("id") or item.get("tool_call_id") or function.get("id") or "")
    args = item.get(
        "args",
        item.get(
            "arguments",
            item.get("arguments_text", item.get("input", function.get("arguments", ""))),
        ),
    )
    if isinstance(args, Mapping):
        args = json.dumps(_jsonable(args), ensure_ascii=False, separators=(",", ":"))
    return tool_id, _as_text(args), index


def _merge_arguments(state: _ToolState, fragment: str) -> None:
    if not fragment:
        return
    state.argument_text += fragment
    candidates = [fragment]
    if fragment.startswith(","):
        candidates.append("{" + fragment[1:])
    parsed: object | None = None
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
            break
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
    if isinstance(parsed, Mapping):
        state.arguments.update({str(key): _jsonable(value) for key, value in parsed.items()})
        return
    try:
        parsed_all = json.loads(state.argument_text)
    except (TypeError, ValueError, json.JSONDecodeError):
        return
    if isinstance(parsed_all, Mapping):
        state.arguments = {str(key): _jsonable(value) for key, value in parsed_all.items()}


class ModelBroker:
    """Bridge one authenticated Pi model request to the existing model adapter."""

    def __init__(
        self,
        *,
        repository: AgentRuntimeRepository,
        worker_registry: Any | None = None,
        send_frame: SendFrame | None = None,
        session_repository: AgentSessionRepository | None = None,
        model_resolver: ModelResolver | None = None,
        timeout_seconds: float = 120.0,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self.repository = repository
        self.worker_registry = worker_registry
        self.send_frame = send_frame
        self.session_repository = session_repository or AgentSessionRepository(repository.db_path)
        self.model_resolver = model_resolver or get_chat_model
        self.timeout_seconds = float(timeout_seconds)
        self._active: dict[str, _RequestState] = {}
        self._active_guard = threading.RLock()

    async def _lock_for(self, request_id: str) -> asyncio.Lock:
        key = (self.repository.db_path, str(request_id))
        with _REQUEST_LOCKS_GUARD:
            return _REQUEST_LOCKS.setdefault(key, asyncio.Lock())

    def cancel(self, request_id: str) -> bool:
        with self._active_guard:
            state = self._active.get(str(request_id))
        if state is None or not state.active:
            return False
        return self._signal_cancel(state)

    def cancel_session(self, session_id: str) -> int:
        """Cancel every active request owned by one Agent session.

        Pi turn cancellation is initiated by the session control plane, which
        does not receive the worker-generated model request id.  Keep that id
        private while still terminating provider work, including when the
        cancellation originates from a background-thread event loop.
        """

        cancelled = 0
        with self._active_guard:
            states = tuple(state for state in self._active.values() if state.active)
        for state in states:
            if state.session_id == str(session_id) and self._signal_cancel(state):
                cancelled += 1
        return cancelled

    @staticmethod
    def _signal_cancel(state: _RequestState) -> bool:
        try:
            state.loop.call_soon_threadsafe(state.cancel_event.set)
        except RuntimeError:
            return False
        return True

    async def handle_model_sample(
        self,
        frame: ModelSampleFrame,
        *,
        runtime_instance_id: str,
    ) -> None:
        request = frame.payload.request
        if frame.correlation_id != request.request_id:
            raise ModelBrokerConflict("model request identity conflict")
        lock = await self._lock_for(request.request_id)
        async with lock:
            existing = await asyncio.to_thread(
                self.repository.get_model_request, request.request_id
            )
            request_payload = request.model_dump(mode="json")
            if existing is not None:
                if (
                    existing.get("session_id") != request.session_id
                    or existing.get("operation_id") != request.operation_id
                    or existing.get("payload_digest") != payload_digest(request_payload)
                ):
                    raise ModelBrokerConflict("model request identity conflict")
                if existing.get("status") != "requested":
                    await self._replay_committed_responses(request, runtime_instance_id)
                    return
                # A second broker/worker must never replay an in-flight request
                # whose owner is unknown after a reconnect. Mark that stale
                # provider stream interrupted and give the new worker a safe
                # terminal result instead of silently waiting forever.
                with self._active_guard:
                    active_state = self._active.get(request.request_id)
                if active_state is None:
                    await self._emit_error(
                        request,
                        runtime_instance_id,
                        code=ModelRequestAborted.code,
                        message="previous model stream was interrupted",
                        status="interrupted",
                    )
                    return

            try:
                await asyncio.to_thread(
                    self.repository.append_model_request,
                    session_id=request.session_id,
                    frame_id=frame.frame_id,
                    operation_id=request.operation_id,
                    request=request_payload,
                    sequence=None,
                )
            except RuntimeIdentityConflict as exc:
                raise ModelBrokerConflict("model request identity conflict") from exc
            except AgentRuntimeRepositoryError as exc:
                raise ModelBrokerError("model request could not be persisted") from exc

            state = _RequestState(
                session_id=request.session_id,
                loop=asyncio.get_running_loop(),
            )
            with self._active_guard:
                self._active[request.request_id] = state
            try:
                await self._run_request(request, runtime_instance_id, state)
            finally:
                with self._active_guard:
                    state.active = False
                    self._active.pop(request.request_id, None)

    async def _run_request(
        self,
        request: ModelRequest,
        runtime_instance_id: str,
        state: _RequestState,
    ) -> None:
        session = await asyncio.to_thread(
            self.session_repository.get_session, request.session_id
        )
        if not session:
            await self._emit_error(
                request,
                runtime_instance_id,
                code="MODEL_SESSION_NOT_FOUND",
                message="the persisted Agent session was not found",
                status="failed",
            )
            return
        provider = str(session.get("provider") or "").strip()
        model_name = str(session.get("model") or "").strip()
        if not provider or not model_name:
            await self._emit_error(
                request,
                runtime_instance_id,
                code="MODEL_NOT_CONFIGURED",
                message="the persisted Agent session has no configured model",
                status="failed",
            )
            return

        # This context deliberately never reads request.model_ref.  Provider,
        # model, and adapter metadata are sourced from the persisted session,
        # which is the same authority used by the existing Build runtime.
        metadata = dict(session.get("metadata") or {})
        context = RuntimeExecutionContext(
            session_id=request.session_id,
            goal=self._goal_from_request(request),
            project_path=session.get("project_path"),
            provider=provider,
            model=model_name,
            metadata=metadata,
        )
        try:
            model = self.model_resolver(context)
            if inspect.isawaitable(model):
                model = await model
            model = _bind_model_tools(model, request.tools)
        except Exception as exc:
            await self._emit_error(
                request,
                runtime_instance_id,
                code="MODEL_RESOLUTION_ERROR",
                message="the server-authoritative model could not be resolved",
                status="failed",
            )
            del exc
            return

        messages = [dict(message) for message in request.messages]
        provider_task = asyncio.create_task(self._consume_model(model, messages, request, runtime_instance_id, state))
        cancel_task = asyncio.create_task(state.cancel_event.wait())
        try:
            done, _pending = await asyncio.wait(
                {provider_task, cancel_task},
                timeout=self.timeout_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel_task in done and state.cancel_event.is_set():
                provider_task.cancel()
                await self._quietly_cancel(provider_task)
                raise ModelRequestAborted("model request was cancelled")
            if provider_task not in done:
                provider_task.cancel()
                await self._quietly_cancel(provider_task)
                raise ModelProviderTimeout("model provider timed out")
            await provider_task
        except ModelRequestAborted:
            await self._emit_error(
                request,
                runtime_instance_id,
                code=ModelRequestAborted.code,
                message="model request was cancelled",
                status="interrupted",
            )
        except ModelProviderTimeout:
            await self._emit_error(
                request,
                runtime_instance_id,
                code=ModelProviderTimeout.code,
                message="model provider timed out",
                status="failed",
            )
        except TimeoutError:
            await self._emit_error(
                request,
                runtime_instance_id,
                code=ModelProviderTimeout.code,
                message="model provider timed out",
                status="failed",
            )
        except asyncio.CancelledError:
            state.cancel_event.set()
            await self._quietly_cancel(provider_task)
            await self._emit_error(
                request,
                runtime_instance_id,
                code=ModelRequestAborted.code,
                message="model request was cancelled",
                status="interrupted",
            )
        except Exception:
            await self._emit_error(
                request,
                runtime_instance_id,
                code=ModelProviderFailure.code,
                message="model provider failed",
                status="failed",
            )
        finally:
            cancel_task.cancel()
            await self._quietly_cancel(cancel_task)

    @staticmethod
    async def _quietly_cancel(task: asyncio.Task[Any]) -> None:
        if task.done():
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    @staticmethod
    def _goal_from_request(request: ModelRequest) -> str:
        for message in request.messages:
            if str(message.get("role") or "") == "user":
                content = message.get("content")
                if isinstance(content, str) and content:
                    return content[:10_000]
        return "Pi model request"

    async def _consume_model(
        self,
        model: Any,
        messages: list[Mapping[str, Any]],
        request: ModelRequest,
        runtime_instance_id: str,
        state: _RequestState,
    ) -> None:
        stream = model.astream(_message_input(messages))
        if inspect.isawaitable(stream):
            stream = await stream
        text_parts: list[str] = []
        tools: OrderedDict[str, _ToolState] = OrderedDict()
        usage: dict[str, int] | None = None
        stop_reason = "stop"
        async for chunk in stream:
            if state.cancel_event.is_set():
                raise ModelRequestAborted("model request was cancelled")
            chunk_usage = _chunk_usage(chunk)
            if chunk_usage is not None:
                usage = chunk_usage
            text = _chunk_text(chunk)
            if text:
                text_parts.append(text)
                await self._emit_delta(
                    request,
                    runtime_instance_id,
                    state=state,
                    kind=ModelDeltaKind.TEXT,
                    text=text,
                )
            for raw_tool in _chunk_tool_calls(chunk):
                tool_id, args, index = _tool_fragment(raw_tool)
                if not tool_id:
                    existing_by_index = next((item for item in tools.values() if item.index == index), None)
                    tool_id = existing_by_index.tool_call_id if existing_by_index else f"tool-call-{index}"
                state_for_tool = tools.get(tool_id)
                if state_for_tool is None:
                    function = _as_mapping(raw_tool.get("function")) or {}
                    state_for_tool = _ToolState(
                        tool_call_id=tool_id,
                        index=index,
                        name=_as_text(
                            raw_tool.get("name")
                            or raw_tool.get("canonical_tool_name")
                            or function.get("name")
                            or "tool"
                        ),
                    )
                    tools[tool_id] = state_for_tool
                if not state_for_tool.started:
                    state_for_tool.started = True
                    _merge_arguments(state_for_tool, args)
                    await self._emit_delta(
                        request,
                        runtime_instance_id,
                        state=state,
                        kind=ModelDeltaKind.TOOL_CALL_START,
                        tool_call_id=state_for_tool.tool_call_id,
                        canonical_tool_name=state_for_tool.name,
                        arguments_text=args or None,
                    )
                elif args:
                    _merge_arguments(state_for_tool, args)
                    await self._emit_delta(
                        request,
                        runtime_instance_id,
                        state=state,
                        kind=ModelDeltaKind.TOOL_CALL_DELTA,
                        tool_call_id=state_for_tool.tool_call_id,
                        canonical_tool_name=state_for_tool.name,
                        arguments_text=args,
                    )
            candidate_reason = self._chunk_stop_reason(chunk)
            if candidate_reason:
                stop_reason = candidate_reason

        for state_for_tool in sorted(tools.values(), key=lambda item: item.index):
            if not state_for_tool.ended:
                state_for_tool.ended = True
                await self._emit_delta(
                    request,
                    runtime_instance_id,
                    state=state,
                    kind=ModelDeltaKind.TOOL_CALL_END,
                    tool_call_id=state_for_tool.tool_call_id,
                    canonical_tool_name=state_for_tool.name,
                )
        if usage is not None:
            await self._emit_delta(
                request,
                runtime_instance_id,
                state=state,
                kind=ModelDeltaKind.USAGE,
                usage=usage,
            )
        assistant_content: object
        tool_content = [
            {
                "type": "toolCall",
                "id": state_for_tool.tool_call_id,
                "name": state_for_tool.name,
                "arguments": state_for_tool.arguments,
            }
            for state_for_tool in sorted(tools.values(), key=lambda item: item.index)
        ]
        if tool_content and text_parts:
            assistant_content = [{"type": "text", "text": "".join(text_parts)}, *tool_content]
        elif tool_content:
            assistant_content = tool_content
        else:
            assistant_content = "".join(text_parts)
        completion = ModelCompletion(
            request_id=request.request_id,
            operation_id=request.operation_id,
            session_id=request.session_id,
            stop_reason=stop_reason,
            assistant_message={"role": "assistant", "content": assistant_content},
            usage=usage,
            completed_at=_now(),
        )
        await self._emit_completion(request, runtime_instance_id, completion)

    @staticmethod
    def _chunk_stop_reason(chunk: object) -> str | None:
        mapping = _as_mapping(chunk)
        if mapping is not None:
            value = mapping.get("finish_reason") or mapping.get("stop_reason")
            if value is None:
                response = _as_mapping(mapping.get("response_metadata")) or {}
                value = response.get("finish_reason") or response.get("stop_reason")
        else:
            value = getattr(chunk, "finish_reason", None) or getattr(chunk, "stop_reason", None)
            if value is None:
                response = _as_mapping(getattr(chunk, "response_metadata", None)) or {}
                value = response.get("finish_reason") or response.get("stop_reason")
        value = _as_text(value).strip()
        return value or None

    async def _emit_delta(
        self,
        request: ModelRequest,
        runtime_instance_id: str,
        *,
        state: _RequestState,
        kind: ModelDeltaKind,
        text: str | None = None,
        tool_call_id: str | None = None,
        canonical_tool_name: str | None = None,
        arguments_text: str | None = None,
        usage: Mapping[str, Any] | None = None,
    ) -> None:
        delta = ModelStreamDelta(
            request_id=request.request_id,
            operation_id=request.operation_id,
            session_id=request.session_id,
            sequence=state.response_sequence,
            kind=kind,
            text=text,
            tool_call_id=tool_call_id,
            canonical_tool_name=canonical_tool_name,
            arguments_text=arguments_text,
            usage=dict(usage) if usage is not None else None,
            occurred_at=_now(),
        )
        state.response_sequence += 1
        frame = await self._persist_response_frame(
            request,
            event_type="model.delta",
            payload={"delta": delta.model_dump(mode="json")},
            builder=lambda sequence, frame_id: ModelDeltaFrame(
                frame_id=frame_id,
                correlation_id=request.request_id,
                session_id=request.session_id,
                operation_id=request.operation_id,
                sequence=sequence,
                sent_at=_now(),
                payload={"delta": delta.model_copy(update={"sequence": sequence})},
            ),
            status=None,
        )
        await self._send(runtime_instance_id, frame)

    async def _emit_completion(
        self,
        request: ModelRequest,
        runtime_instance_id: str,
        completion: ModelCompletion,
    ) -> None:
        frame = await self._persist_response_frame(
            request,
            event_type="model.completion",
            payload={"completion": completion.model_dump(mode="json")},
            builder=lambda sequence, frame_id: ModelCompletionFrame(
                frame_id=frame_id,
                correlation_id=request.request_id,
                session_id=request.session_id,
                operation_id=request.operation_id,
                sequence=sequence,
                sent_at=_now(),
                payload={"completion": completion},
            ),
            status="completed",
        )
        await self._send(runtime_instance_id, frame)

    async def _emit_error(
        self,
        request: ModelRequest,
        runtime_instance_id: str,
        *,
        code: str,
        message: str,
        status: str,
    ) -> None:
        error = ModelError(
            request_id=request.request_id,
            operation_id=request.operation_id,
            session_id=request.session_id,
            code=code,
            message=_safe_message(message, fallback="model request failed"),
            retryable=code == ModelProviderTimeout.code,
            occurred_at=_now(),
        )
        frame = await self._persist_response_frame(
            request,
            event_type="model.error",
            payload={"error": error.model_dump(mode="json")},
            builder=lambda sequence, frame_id: ModelErrorFrame(
                frame_id=frame_id,
                correlation_id=request.request_id,
                session_id=request.session_id,
                operation_id=request.operation_id,
                sequence=sequence,
                sent_at=_now(),
                payload={"error": error},
            ),
            status=status,
        )
        await self._send(runtime_instance_id, frame)

    async def _persist_response_frame(
        self,
        request: ModelRequest,
        *,
        event_type: str,
        payload: Mapping[str, Any],
        builder: Callable[[int, str], RuntimeFrame],
        status: str | None,
    ) -> RuntimeFrame:
        frame_id = f"model-{uuid.uuid4().hex}"
        try:
            result = await asyncio.to_thread(
                self.repository.append_model_event,
                session_id=request.session_id,
                frame_id=frame_id,
                operation_id=request.operation_id,
                request_id=request.request_id,
                event_type=event_type,
                payload=payload,
                status=status,
            )
        except AgentRuntimeRepositoryError as exc:
            # A response without a committed fact must never cross the worker
            # boundary.  The caller receives a stable broker failure instead.
            raise ModelBrokerError("model response could not be persisted") from exc
        sequence = int(result.journal["sequence"])
        return builder(sequence, frame_id)

    async def _replay_committed_responses(
        self,
        request: ModelRequest,
        runtime_instance_id: str,
    ) -> None:
        """Replay durable response facts after a post-commit transport loss."""

        events = await asyncio.to_thread(
            self.repository.list_model_events,
            request.session_id,
            request.request_id,
        )
        for event in events:
            event_type = str(event.get("event_type") or "")
            payload = event.get("payload")
            if not isinstance(payload, dict):
                raise ModelBrokerError("model response journal is invalid")
            sequence = int(event["sequence"])
            replay_payload = dict(payload)
            if event_type == "model.delta":
                nested = replay_payload.get("delta")
                if isinstance(nested, dict):
                    replay_payload["delta"] = {**nested, "sequence": sequence}
                frame_type: Any = ModelDeltaFrame
            elif event_type == "model.completion":
                frame_type = ModelCompletionFrame
            elif event_type == "model.error":
                frame_type = ModelErrorFrame
            else:
                continue
            frame = frame_type.model_validate(
                {
                    "frame_id": event["frame_id"],
                    "correlation_id": request.request_id,
                    "session_id": request.session_id,
                    "operation_id": request.operation_id,
                    "sequence": sequence,
                    "sent_at": event["occurred_at"],
                    "payload": replay_payload,
                }
            )
            await self._send(runtime_instance_id, frame)

    async def _send(self, runtime_instance_id: str, frame: RuntimeFrame) -> None:
        if self.worker_registry is not None:
            self.worker_registry.enqueue_outbound(runtime_instance_id, frame)
            return
        if self.send_frame is None:
            raise ModelBrokerError("model response has no live worker transport")
        result = self.send_frame(runtime_instance_id, frame)
        if inspect.isawaitable(result):
            await result


__all__ = [
    "ModelBroker",
    "ModelBrokerConflict",
    "ModelBrokerError",
    "ModelProviderFailure",
    "ModelProviderTimeout",
    "ModelRequestAborted",
]
